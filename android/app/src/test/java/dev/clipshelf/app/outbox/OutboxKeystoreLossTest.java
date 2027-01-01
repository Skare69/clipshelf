package dev.clipshelf.app.outbox;

import android.content.Context;
import android.os.Looper;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;

import androidx.work.WorkInfo;
import androidx.work.WorkManager;
import androidx.work.testing.WorkManagerTestInitHelper;

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import org.junit.AfterClass;
import org.junit.Before;
import org.junit.BeforeClass;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.Robolectric;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.RuntimeEnvironment;
import org.robolectric.annotation.Config;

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
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

import dev.clipshelf.app.Creds;
import dev.clipshelf.app.PendingLogoutRetryTest;
import dev.clipshelf.app.R;
import dev.clipshelf.app.ui.SetupActivity;
import dev.clipshelf.app.work.WorkScheduler;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;
import static org.robolectric.Shadows.shadowOf;

/**
 * Acceptance: a queued share survives a lost Keystore token and delivers after
 * the user signs in again — through the real screens and the real worker.
 * Step 1: delivery's 401 pauses the row while the user is locked out. Step 2:
 * the Keystore key is lost (device restore, new hardware); Creds.session()
 * returns null and the row is still there — text and pause intact. Step 3:
 * the user signs in again on the real SetupActivity against a canned origin
 * (the surviving profile pre-fills server and email).
 * Step 4: the prompt drain that sign-in enqueued runs the real DeliverWorker
 * — it resumes the auth-paused rows of this identity and sends the share; the
 * row lands DELIVERED with a stored receipt. The test never calls
 * resetAuthPaused or
 * deliverOne itself: if sign-in broke, or the worker stopped resuming or
 * sending, the row cannot reach DELIVERED.
 */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
public class OutboxKeystoreLossTest {

    private static final String I = "inst-1";
    private static final String U = "user-1";
    private static final String TEXT = "https://e.io/kept-through-keystore-loss";

    private static FakeOrigin origin;
    private static String endpoint;

    private Context ctx;
    private OutboxStore db;

    @BeforeClass
    public static void startOrigin() throws Exception {
        origin = new FakeOrigin();
        endpoint = origin.url;
    }

    @AfterClass
    public static void stopOrigin() {
        origin.close();
    }

    @Before
    public void setUp() {
        ctx = RuntimeEnvironment.getApplication();
        // SetupActivity's login flow registers the durable drain and prompts a
        // one-shot drain; the test WorkManager absorbs both without network.
        WorkManagerTestInitHelper.initializeTestWorkManager(ctx);
        // Robolectric has no AndroidKeyStore: the fixed-key stand-in lets the
        // Creds.save round trip run the real AES-GCM path.
        Security.addProvider(new Provider("FakeAndroidKeyStore", 1.0, "test-only AndroidKeyStore") {
            {
                putService(new Service(this, "KeyStore", "AndroidKeyStore",
                        PendingLogoutRetryTest.FixedKeyStore.class.getName(), null, null) {
                    @Override
                    public Object newInstance(Object param) {
                        return new PendingLogoutRetryTest.FixedKeyStore();
                    }
                });
            }
        });
        db = new OutboxStore(ctx);
    }

    /** The full loss-and-recovery walk, one step per acceptance clause. */
    @Test
    public void queuedSharesSurviveKeystoreLossAndDeliverAfterSignIn() throws Exception {
        // 1. Delivery's 401 paused the row while the user was locked out.
        String id = db.insert(I, U, "a@b.c", endpoint, TEXT, null);
        db.pauseAuthFor(I, U, "delivery 401");
        assertEquals(OutboxStore.STATE_PAUSED, db.listNewest(1).get(0).state);

        // 2. Keystore loss: Creds.save stores the encrypted token, then the
        //    stored token is removed, as Creds.session's decrypt-failure catch
        //    does. The session drops to null; the row and the profile stay put.
        Creds.Profile profile = new Creds.Profile(endpoint, I, U, "a@b.c", null, null);
        Creds.save(ctx, profile, "tok");
        ctx.getSharedPreferences("clipshelf", Context.MODE_PRIVATE)
                .edit().remove("session_token").commit();
        assertNull(Creds.session(ctx));
        OutboxStore.Row kept = db.listNewest(1).get(0);
        assertEquals(id, kept.id);
        assertEquals(TEXT, kept.text);
        assertEquals(OutboxStore.STATE_PAUSED, kept.state);

        // 3. Sign-in again on the real SetupActivity. The surviving profile
        //    pre-fills server and email; the user types only the password.
        SetupActivity setup = Robolectric.buildActivity(SetupActivity.class).setup().get();
        assertEquals("the profile must pre-fill the server field", endpoint,
                ((TextView) setup.findViewById(R.id.setup_server)).getText().toString());
        ((EditText) setup.findViewById(R.id.setup_password)).setText("pw");
        ((Button) setup.findViewById(R.id.setup_go)).performClick();
        awaitSignIn();

        // 4. Run the prompt drain that sign-in enqueued, under the test
        //    WorkManager: the real DeliverWorker gets the saved session, sees
        //    a healthy /api/me, resumes the auth-paused rows and sends.
        origin.captureReceipt(id, I, U);
        WorkManager wm = WorkManager.getInstance(ctx);
        List<WorkInfo> oneshot = wm.getWorkInfosForUniqueWork(WorkScheduler.ONESHOT)
                .get(10, TimeUnit.SECONDS); // awaitSignIn guarantees non-empty
        WorkManagerTestInitHelper.getTestDriver(ctx).setAllConstraintsMet(oneshot.get(0).getId());
        awaitDelivered(id);

        OutboxStore.Row delivered = db.listNewest(1).get(0);
        assertEquals(id, delivered.id);
        assertEquals(OutboxStore.STATE_DELIVERED, delivered.state);
        assertNotNull("the server receipt must be stored", delivered.receiptJson);
        assertTrue("the worker must POST the share to the origin", origin.saw("/api/captures"));
    }

    /** Idles the main looper until the share reaches DELIVERED (10s bound). */
    private void awaitDelivered(String id) throws Exception {
        long deadline = System.currentTimeMillis() + 10_000;
        OutboxStore.Row row = db.listNewest(1).get(0);
        while (!id.equals(row.id) || row.state != OutboxStore.STATE_DELIVERED) {
            if (System.currentTimeMillis() > deadline) {
                fail("the share never delivered; state=" + row.state
                        + " lastError=" + row.lastError);
            }
            shadowOf(Looper.getMainLooper()).idle();
            Thread.sleep(20);
            row = db.listNewest(1).get(0);
        }
    }

    /** Idles the main looper until the origin served the login POST and
     *  /api/me, the saved session decrypts, and sign-in's prompt drain is
     *  enqueued (10s bound). The session decrypts one accelerate step before
     *  the drainNow enqueue, so the wait must cover the enqueue too, or the
     *  walk races it under load. */
    private void awaitSignIn() throws Exception {
        long deadline = System.currentTimeMillis() + 10_000;
        WorkManager wm = WorkManager.getInstance(ctx);
        List<WorkInfo> oneshot = null;
        while (!origin.saw("/_allauth/app/v1/auth/login") || !origin.saw("/api/me")
                || Creds.session(ctx) == null
                || oneshot == null || oneshot.isEmpty()) {
            if (System.currentTimeMillis() > deadline) {
                fail("sign-in never completed; loginSeen=" + origin.saw("/_allauth/app/v1/auth/login")
                        + " meSeen=" + origin.saw("/api/me")
                        + " session=" + Creds.session(ctx)
                        + " oneshot=" + oneshot);
            }
            try {
                oneshot = wm.getWorkInfosForUniqueWork(WorkScheduler.ONESHOT)
                        .get(1, TimeUnit.SECONDS);
            } catch (TimeoutException e) {
                oneshot = null; // WorkManager slow to answer; keep polling
            }
            shadowOf(Looper.getMainLooper()).idle();
            Thread.sleep(20);
        }
        shadowOf(Looper.getMainLooper()).idle();
    }

    /**
     * Canned loopback origin for the allauth login POST, /api/me and
     * /api/captures; unknown paths get 404. Debug builds allow plain http to
     * loopback (Api.checkScheme); the unit-test JVM calls it with real
     * sockets. The receipt echoes the share the worker sent — deliverOne
     * delivers only on a matching client_request_id.
     */
    private static final class FakeOrigin {
        private final HttpServer server;
        private final String url;
        private final List<String> paths = Collections.synchronizedList(new ArrayList<>());
        private volatile String meJson;
        private volatile String receiptJson = "{}";

        FakeOrigin() throws IOException {
            server = HttpServer.create(
                    new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 0);
            url = "http://127.0.0.1:" + server.getAddress().getPort();
            server.createContext("/", this::handle);
            server.start();
            meIdentity(I, U);
        }

        String getUrl() {
            return url;
        }

        void meIdentity(String instanceId, String userId) {
            meJson = "{\"instance_id\":\"" + instanceId + "\",\"user\":{\"id\":\"" + userId
                    + "\",\"email\":\"a@b.c\"},\"default_collection_id\":\"c1\",\"collections\":[]}";
        }

        void captureReceipt(String clientRequestId, String instanceId, String userId) {
            receiptJson = "{\"receipt\":{\"id\":\"srv-1\",\"client_request_id\":\"" + clientRequestId
                    + "\",\"instance_id\":\"" + instanceId + "\",\"user_id\":\"" + userId + "\"}}";
        }

        boolean saw(String path) {
            synchronized (paths) {
                return paths.contains(path);
            }
        }

        void close() {
            server.stop(0);
        }

        private void handle(HttpExchange ex) throws IOException {
            ex.getRequestBody().readAllBytes(); // drain the POST body before answering
            String path = ex.getRequestURI().getPath();
            paths.add(path);
            String json;
            int status;
            if ("/_allauth/app/v1/auth/login".equals(path)) {
                status = 200;
                json = "{\"meta\":{\"session_token\":\"tok\"}}";
            } else if ("/api/me".equals(path)) {
                status = 200;
                json = meJson;
            } else if ("/api/captures".equals(path)) {
                status = 200;
                json = receiptJson;
            } else {
                status = 404;
                json = "{}";
            }
            byte[] body = json.getBytes(StandardCharsets.UTF_8);
            ex.getResponseHeaders().set("Content-Type", "application/json");
            ex.sendResponseHeaders(status, body.length);
            try (OutputStream out = ex.getResponseBody()) {
                out.write(body);
            }
        }
    }
}
