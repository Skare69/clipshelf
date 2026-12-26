package dev.clipshelf.app.ui;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.fail;
import static org.robolectric.Shadows.shadowOf;

import android.content.Context;
import android.content.Intent;
import android.os.Looper;

import androidx.work.ListenableWorker;
import androidx.work.testing.TestListenableWorkerBuilder;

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

import java.io.IOException;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.Provider;
import java.security.Security;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

import dev.clipshelf.app.Creds;
import dev.clipshelf.app.PendingLogoutRetryTest;
import dev.clipshelf.app.outbox.OutboxStore;
import dev.clipshelf.app.work.DeliverWorker;

/**
 * The stored default destination follows the server's current default: a
 * default changed on the web reaches the phone through the /api/me calls the
 * screens already make (and the background drain), so a share saved later
 * lands in the collection the user chose — never in the stale shared one.
 * Rows queued before the change keep the destination stored at share time,
 * as the Settings text promises.
 */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
@ConscryptMode(ConscryptMode.Mode.OFF)
public class ShareDefaultCollectionSyncTest {

    private static final String INSTANCE = "inst-1";
    private static final String USER = "user-1";
    private static final String EMAIL = "a@b.c";
    private static final String TOKEN = "tok";
    /** Enrolled default: a shared collection. Queued rows keep targeting it. */
    private static final String COL_A = "col-a";
    /** The web's new default: Personal. Fresh shares must target it. */
    private static final String COL_B = "col-b";

    private static final String ENTRIES_JSON =
            "{\"entries\": [{\"id\": \"e1\", \"kind\": \"link\","
            + " \"url\": \"http://a.example/one\", \"title\": \"One\"}], \"count\": 1}";

    private Context ctx;
    private Origin origin;

    @Before
    public void setUp() throws Exception {
        // Robolectric has no AndroidKeyStore; the fixed-key stand-in lets
        // Creds.save/session round-trip the token through the real AES-GCM path.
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
        // The web already answers the new default; the stored profile still
        // holds the shared collection the phone enrolled with.
        origin = new Origin();
        Creds.save(ctx, profile(), TOKEN);
    }

    @After
    public void tearDown() {
        origin.close();
        Security.removeProvider("FakeAndroidKeyStore");
    }

    /** /api/me answers the fresh default; the next share must target it. */
    @Test
    public void shareAfterWebChangeUsesTheFreshDefault() throws Exception {
        Robolectric.setupActivity(LibraryActivity.class);
        await(origin, "/api/me");
        await(origin, "/api/entries"); // proves the me callback ran

        Robolectric.buildActivity(ShareReceiverActivity.class,
                shareIntent("look https://e.io/1")).setup().get();

        OutboxStore.Row row = new OutboxStore(ctx).listNewest(1).get(0);
        assertEquals("the share must follow the server's current default",
                COL_B, row.requestedCollectionId);
    }

    /** A row queued before the phone learned the change keeps its destination. */
    @Test
    public void rowQueuedBeforeTheChangeKeepsItsCollection() throws Exception {
        OutboxStore db = new OutboxStore(ctx);
        Robolectric.buildActivity(ShareReceiverActivity.class,
                shareIntent("first https://e.io/1")).setup().get();

        Robolectric.setupActivity(LibraryActivity.class);
        await(origin, "/api/me");
        await(origin, "/api/entries");
        Robolectric.buildActivity(ShareReceiverActivity.class,
                shareIntent("second https://e.io/2")).setup().get();

        List<OutboxStore.Row> rows = db.listNewest(2);
        assertEquals(COL_B, rows.get(0).requestedCollectionId);
        assertEquals("the queued row keeps the destination chosen at share time",
                COL_A, rows.get(1).requestedCollectionId);
    }

    /** The background drain also refreshes the stored default before delivering. */
    @Test
    public void deliverWorkerSyncsTheDefaultAndQueuedRowsKeepTheirDestination() throws Exception {
        OutboxStore db = new OutboxStore(ctx);
        db.insert(INSTANCE, USER, EMAIL, origin.url, "https://e.io/1", COL_A);

        // 2.12.0 keeps the constructors package-private: from() is the public entry.
        DeliverWorker worker = TestListenableWorkerBuilder.from(ctx, DeliverWorker.class).build();
        ListenableWorker.Result result = worker.doWork();

        assertEquals(ListenableWorker.Result.success(), result);
        assertEquals("the drain must store the server's current default",
                COL_B, Creds.profile(ctx).defaultCollectionId);
        assertEquals("delivery keeps the queued row's stored destination",
                COL_A, origin.lastCaptureCollectionId());
    }

    // ---- harness ----

    private Creds.Profile profile() {
        return new Creds.Profile(origin.url, INSTANCE, USER, EMAIL, COL_A, "Team");
    }

    private static String meJson(String defaultId) {
        return "{\"instance_id\": \"" + INSTANCE + "\","
                + " \"user\": {\"id\": \"" + USER + "\", \"email\": \"" + EMAIL + "\"},"
                + " \"default_collection_id\": \"" + defaultId + "\","
                + " \"collections\": ["
                + " {\"id\": \"" + COL_A + "\", \"name\": \"Team\", \"kind\": \"shared\","
                + "  \"owner_id\": \"" + USER + "\", \"can_manage\": true},"
                + " {\"id\": \"" + COL_B + "\", \"name\": \"Personal\", \"kind\": \"personal\","
                + "  \"owner_id\": \"" + USER + "\", \"can_manage\": true}]}";
    }

    private static Intent shareIntent(String text) {
        Intent intent = new Intent(Intent.ACTION_SEND);
        intent.setType("text/plain");
        intent.putExtra(Intent.EXTRA_TEXT, text);
        return intent;
    }

    /** Loopback origin: /api/me serves the fresh default, captures echo a receipt. */
    private static final class Origin {
        private final HttpServer server;
        final String url;
        private final List<String[]> hits = Collections.synchronizedList(new ArrayList<>());

        Origin() throws IOException {
            server = HttpServer.create(
                    new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 0);
            url = "http://127.0.0.1:" + server.getAddress().getPort();
            server.createContext("/", ex -> {
                byte[] requestBytes = ex.getRequestBody().readAllBytes();
                String method = ex.getRequestMethod();
                String path = ex.getRequestURI().getPath();
                hits.add(new String[]{method + " " + path,
                        new String(requestBytes, StandardCharsets.UTF_8)});
                String body;
                if ("/api/me".equals(path)) {
                    body = meJson(COL_B);
                } else if ("POST".equals(method) && "/api/captures".equals(path)) {
                    try {
                        org.json.JSONObject req = new org.json.JSONObject(
                                new String(requestBytes, StandardCharsets.UTF_8));
                        body = "{\"receipt\": {\"id\": \"srv-1\","
                                + " \"client_request_id\": \"" + req.optString("client_request_id") + "\","
                                + " \"instance_id\": \"" + req.optString("instance_id") + "\","
                                + " \"user_id\": \"" + req.optString("user_id") + "\"}}";
                    } catch (org.json.JSONException e) {
                        body = "{}";
                    }
                } else {
                    body = ENTRIES_JSON;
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

        boolean saw(String path) {
            synchronized (hits) {
                for (String[] hit : hits) {
                    if (hit[0].endsWith(" " + path)) {
                        return true;
                    }
                }
            }
            return false;
        }

        String paths() {
            synchronized (hits) {
                List<String> out = new ArrayList<>();
                for (String[] hit : hits) {
                    out.add(hit[0]);
                }
                return out.toString();
            }
        }

        /** collection_id of the last POST /api/captures body, null when none. */
        String lastCaptureCollectionId() {
            synchronized (hits) {
                for (int i = hits.size() - 1; i >= 0; i--) {
                    String[] hit = hits.get(i);
                    if (hit[0].startsWith("POST /api/captures")) {
                        try {
                            return new org.json.JSONObject(hit[1]).optString("collection_id", null);
                        } catch (org.json.JSONException e) {
                            return null;
                        }
                    }
                }
            }
            return null;
        }

        void close() {
            server.stop(0);
        }
    }

    /** Runs the main looper until the origin has served path (5s bound). */
    private static void await(Origin origin, String path) throws Exception {
        long deadline = System.currentTimeMillis() + 5_000;
        while (!origin.saw(path)) {
            if (System.currentTimeMillis() > deadline) {
                fail(path + " never reached the origin; saw " + origin.paths());
            }
            shadowOf(Looper.getMainLooper()).idle();
            Thread.sleep(20);
        }
        shadowOf(Looper.getMainLooper()).idle();
    }
}
