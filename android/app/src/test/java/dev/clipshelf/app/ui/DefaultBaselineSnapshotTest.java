package dev.clipshelf.app.ui;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;
import static org.robolectric.Shadows.shadowOf;

import android.content.Context;
import android.os.Looper;
import android.view.View;
import android.widget.Spinner;

import com.sun.net.httpserver.HttpServer;

import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.Robolectric;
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
import java.util.concurrent.atomic.AtomicInteger;

import dev.clipshelf.app.Creds;
import dev.clipshelf.app.PendingLogoutRetryTest;
import dev.clipshelf.app.R;

/**
 * The sync baseline must be pinned where the request is issued, not from a
 * screen field. A long-lived screen holds the profile snapshot from when it
 * opened (CollectionsActivity), and the endpoint adoption rebuilds the
 * Settings fields while an older /api/me refresh still waits. A stale or
 * rebuilt baseline either drops a fresh answer or lets an old one win.
 */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
@ConscryptMode(ConscryptMode.Mode.OFF)
public class DefaultBaselineSnapshotTest {

    private static final String INSTANCE = "inst-1";
    private static final String USER = "user-1";
    private static final String EMAIL = "a@b.c";
    private static final String TOKEN = "tok";
    private static final String COL_A = "col-a";
    private static final String COL_B = "col-b";
    private static final String COL_C = "col-c";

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
     * Open the screen with default A, set B on the phone, then the web
     * answers C: the reload after collection creation must adopt C. A
     * baseline taken from the screen-open snapshot (A) would compare
     * against the stored B and discard C.
     */
    @Test
    public void collectionsReloadAfterALocalSetAdoptsTheWebDefault() throws Exception {
        Creds.save(ctx, profile(COL_A, "Team"), TOKEN);
        origin.body = meJson(COL_A);
        CollectionsActivity activity = Robolectric.setupActivity(CollectionsActivity.class);
        until(() -> origin.completed("/api/me") >= 1
                && activity.findViewById(R.id.collections_status).getVisibility() == View.GONE);

        // The user sets B on the phone (a server-confirmed set, stored locally).
        Creds.updateDefaultCollection(ctx, COL_B, "Personal");

        // The web now answers C; the reload after collection creation runs.
        origin.body = meJson(COL_C);
        activity.reload();
        until(() -> origin.completed("/api/me") >= 2
                && activity.findViewById(R.id.collections_status).getVisibility() == View.GONE);

        assertEquals("the reload must adopt the web's fresh default",
                COL_C, Creds.profile(ctx).defaultCollectionId);
    }

    /**
     * The endpoint adoption persists default B and rebuilds the screen's
     * session/profile fields (as its callback does) while the screen-open
     * /api/me refresh still waits: the late answer must not replace B
     * with A.
     */
    @Test
    public void settingsRefreshKeepsTheAdoptedDefault() throws Exception {
        Creds.save(ctx, profile(COL_A, "Team"), TOKEN);
        CountDownLatch inFlight = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        origin.hold(inFlight, release, meJson(COL_A)); // the old answer: A
        SettingsActivity activity = Robolectric.setupActivity(SettingsActivity.class);
        assertTrue("the refresh never reached the origin",
                inFlight.await(10, TimeUnit.SECONDS));

        // The adoption persisted default B and rebuilt the fields.
        Creds.save(ctx, profile(COL_B, "Personal"), TOKEN);
        activity.session = Creds.session(ctx);
        activity.profile = Creds.profile(ctx);

        release.countDown();
        Spinner spinner = activity.findViewById(R.id.settings_default_collection);
        until(() -> origin.completed("/api/me") >= 1 && spinner.getAdapter() != null);

        assertEquals("the adopted default must survive the late refresh",
                COL_B, Creds.profile(ctx).defaultCollectionId);
    }

    // ---- harness ----

    private Creds.Profile profile(String defaultId, String defaultName) {
        return new Creds.Profile(origin.url, INSTANCE, USER, EMAIL, defaultId, defaultName);
    }

    private static String meJson(String defaultId) {
        return "{\"instance_id\": \"" + INSTANCE + "\","
                + " \"user\": {\"id\": \"" + USER + "\", \"email\": \"" + EMAIL + "\"},"
                + " \"default_collection_id\": \"" + defaultId + "\","
                + " \"collections\": ["
                + " {\"id\": \"" + COL_A + "\", \"name\": \"Team\", \"kind\": \"shared\","
                + "  \"owner_id\": \"" + USER + "\", \"can_manage\": true},"
                + " {\"id\": \"" + COL_B + "\", \"name\": \"Personal\", \"kind\": \"personal\","
                + "  \"owner_id\": \"" + USER + "\", \"can_manage\": true},"
                + " {\"id\": \"" + COL_C + "\", \"name\": \"Fresh\", \"kind\": \"shared\","
                + "  \"owner_id\": \"" + USER + "\", \"can_manage\": true}]}";
    }

    /** Idles the main looper until the condition holds (5s bound). */
    private static void until(java.util.function.BooleanSupplier condition) throws Exception {
        long deadline = System.currentTimeMillis() + 5_000;
        while (!condition.getAsBoolean()) {
            if (System.currentTimeMillis() > deadline) {
                fail("condition never became true");
            }
            shadowOf(Looper.getMainLooper()).idle();
            Thread.sleep(20);
        }
        shadowOf(Looper.getMainLooper()).idle();
    }

    /** /api/me origin; hold() parks the answer until release fires. */
    private static final class Origin {
        private final HttpServer server;
        final String url;
        volatile String body = "{}";
        private volatile CountDownLatch inFlight;
        private volatile CountDownLatch release;
        private final AtomicInteger served = new AtomicInteger();

        Origin() throws Exception {
            server = HttpServer.create(
                    new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 0);
            url = "http://127.0.0.1:" + server.getAddress().getPort();
            server.createContext("/", ex -> {
                String path = ex.getRequestURI().getPath();
                CountDownLatch hold = inFlight;
                if (hold != null && "/api/me".equals(path)) {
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
                if ("/api/me".equals(path)) {
                    served.incrementAndGet();
                }
            });
            server.start();
        }

        /** Fully served /api/me responses (request entry through body write). */
        int completed(String path) {
            return "/api/me".equals(path) ? served.get() : 0;
        }

        void hold(CountDownLatch inFlight, CountDownLatch release, String body) {
            this.body = body;
            this.inFlight = inFlight;
            this.release = release;
        }

        /** Frees a still-parked handler so tearDown never leaks a pool thread. */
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
