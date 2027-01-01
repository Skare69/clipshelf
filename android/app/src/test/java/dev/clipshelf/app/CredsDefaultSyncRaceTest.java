package dev.clipshelf.app;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import android.content.Context;

import com.sun.net.httpserver.HttpServer;

import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.RuntimeEnvironment;
import org.robolectric.annotation.Config;
import org.robolectric.annotation.ConscryptMode;

import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.Provider;
import java.security.Security;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

import dev.clipshelf.app.net.Api;

/**
 * A /api/me answer can arrive long after the request started: the background
 * drain waits up to the read timeout, and the user can sign out, sign in
 * with another account, or set a default while it waits. The sync must read
 * the profile now stored on the phone, never write a foreign answer over it,
 * and never put an older default back over a newer local change.
 */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
@ConscryptMode(ConscryptMode.Mode.OFF)
public class CredsDefaultSyncRaceTest {

    private static final String INSTANCE = "inst-1";
    private static final String USER_A = "user-a";
    private static final String USER_B = "user-b";
    private static final String EMAIL = "a@b.c";
    private static final String TOKEN = "tok";
    /** Account A's default: a shared collection. */
    private static final String COL_A = "col-a";
    /** Account B's default: Personal. */
    private static final String COL_B = "col-b";
    /** The default the user sets on the phone while /api/me waits. */
    private static final String COL_X = "col-x";

    private Context ctx;
    private Origin origin;

    @Before
    public void setUp() throws Exception {
        // Robolectric has no AndroidKeyStore; the fixed-key stand-in lets
        // Creds.save round-trip the token through the real AES-GCM path.
        Provider p = new Provider("FakeAndroidKeyStore", 1.0, "test-only AndroidKeyStore") {
            {
                putService(new Service(this, "KeyStore", "AndroidKeyStore",
                        PendingLogoutRetryTest.FixedKeyStore.class.getName(), null, null) {
                    @Override
                    public Object newInstance(Object param) {
                        return new PendingLogoutRetryTest.FixedKeyStore();
                    }
                });
            }
        };
        Security.addProvider(p);
        ctx = RuntimeEnvironment.getApplication();
        origin = new Origin();
    }

    @After
    public void tearDown() {
        if (origin != null) {
            origin.unhold();
            origin.close();
        }
        Security.removeProvider("FakeAndroidKeyStore");
    }

    /**
     * The answer still belongs to account A, but B signed in while it waited:
     * the sync must compare against the stored profile and leave B alone.
     */
    @Test
    public void lateAnswerForAccountADoesNotTouchAccountB() throws Exception {
        Creds.Profile beforeRequest = profile(USER_A, COL_A, "Team");
        Creds.save(ctx, beforeRequest, TOKEN);
        origin.body = meJson(USER_A, COL_A);
        Api.Me me = Api.me(origin.url, TOKEN);

        // Sign-out and sign-in with account B while the answer is in flight.
        Creds.clear(ctx);
        Creds.save(ctx, profile(USER_B, COL_B, "Personal"), TOKEN);

        Creds.syncDefaultCollection(ctx, me, beforeRequest);

        Creds.Profile stored = Creds.profile(ctx);
        assertEquals(USER_B, stored.userId);
        assertEquals("the late answer of account A must not write account B's default",
                COL_B, stored.defaultCollectionId);
        assertEquals("Personal", stored.defaultCollectionName);
    }

    /** A sign-out during the request leaves no profile and no default behind. */
    @Test
    public void signOutDuringTheRequestWritesNothing() throws Exception {
        Creds.Profile beforeRequest = profile(USER_A, COL_A, "Team");
        Creds.save(ctx, beforeRequest, TOKEN);
        origin.body = meJson(USER_A, COL_A);
        Api.Me me = Api.me(origin.url, TOKEN);

        Creds.clear(ctx);
        Creds.syncDefaultCollection(ctx, me, beforeRequest);

        assertNull(Creds.profile(ctx));
    }

    /** A default the user sets while /api/me waits must stay after the answer. */
    @Test
    public void defaultSetDuringTheWaitingRequestStays() throws Exception {
        Creds.Profile beforeRequest = profile(USER_A, COL_A, "Team");
        Creds.save(ctx, beforeRequest, TOKEN);

        CountDownLatch inFlight = new CountDownLatch(1); // the request reached the origin
        CountDownLatch release = new CountDownLatch(1);  // let the answer go
        origin.hold(inFlight, release, meJson(USER_A, COL_A));

        Thread call = new Thread(() -> {
            try {
                Api.Me me = Api.me(origin.url, TOKEN);
                Creds.syncDefaultCollection(ctx, me, beforeRequest);
            } catch (Exception e) {
                throw new RuntimeException(e);
            }
        });
        call.start();

        assertTrue("the request never reached the origin",
                inFlight.await(10, TimeUnit.SECONDS));
        // "Set as default" on the phone while /api/me waits.
        Creds.updateDefaultCollection(ctx, COL_X, "Local");
        release.countDown();
        call.join(10_000);
        assertFalse("the sync never returned", call.isAlive());

        Creds.Profile stored = Creds.profile(ctx);
        assertEquals("the user's local change must stay", COL_X, stored.defaultCollectionId);
        assertEquals("Local", stored.defaultCollectionName);
    }

    // ---- harness ----

    private Creds.Profile profile(String userId, String defaultId, String defaultName) {
        return new Creds.Profile(origin.url, INSTANCE, userId, EMAIL, defaultId, defaultName);
    }

    private static String meJson(String userId, String defaultId) {
        return "{\"instance_id\": \"" + INSTANCE + "\","
                + " \"user\": {\"id\": \"" + userId + "\", \"email\": \"" + EMAIL + "\"},"
                + " \"default_collection_id\": \"" + defaultId + "\","
                + " \"collections\": ["
                + " {\"id\": \"" + COL_A + "\", \"name\": \"Team\", \"kind\": \"shared\","
                + "  \"owner_id\": \"" + userId + "\", \"can_manage\": true},"
                + " {\"id\": \"" + COL_X + "\", \"name\": \"Local\", \"kind\": \"personal\","
                + "  \"owner_id\": \"" + userId + "\", \"can_manage\": true}]}";
    }

    /** /api/me origin; hold() parks the answer until release fires. */
    private static final class Origin {
        private final HttpServer server;
        final String url;
        volatile String body = "{}";
        private volatile CountDownLatch inFlight;
        private volatile CountDownLatch release;

        Origin() throws Exception {
            server = HttpServer.create(
                    new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 0);
            url = "http://127.0.0.1:" + server.getAddress().getPort();
            server.createContext("/", ex -> {
                CountDownLatch hold = inFlight;
                if (hold != null) {
                    hold.countDown();
                    try {
                        release.await();
                    } catch (InterruptedException e) {
                        throw new RuntimeException(e);
                    }
                }
                byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
                ex.getResponseHeaders().set("Content-Type", "application/json");
                ex.sendResponseHeaders(200, bytes.length);
                try (OutputStream out = ex.getResponseBody()) {
                    out.write(bytes);
                }
            });
            server.start();
        }

        void hold(CountDownLatch inFlight, CountDownLatch release, String body) {
            this.body = body;
            this.inFlight = inFlight;
            this.release = release;
        }

        /** Frees a still-parked handler so tearDown never leaks the call thread. */
        void unhold() {
            CountDownLatch r = release;
            if (r != null) {
                r.countDown();
            }
        }

        void close() {
            server.stop(0);
        }
    }
}
