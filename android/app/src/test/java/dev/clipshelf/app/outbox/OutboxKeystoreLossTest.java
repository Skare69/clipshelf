package dev.clipshelf.app.outbox;

import android.content.Context;

import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.RuntimeEnvironment;
import org.robolectric.annotation.Config;

import java.security.Provider;
import java.security.Security;
import java.util.List;

import dev.clipshelf.app.Creds;
import dev.clipshelf.app.PendingLogoutRetryTest;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;

/**
 * Acceptance: a queued share survives a lost Keystore token and delivers after
 * the user signs in again. Step 1: delivery's 401 pauses the row while the
 * user is locked out (auth pauses keep rows, they never drop them). Step 2:
 * the Keystore key is lost (device restore, new hardware), Creds.session()
 * returns null, and the row is still there — text and pause intact. Step 3:
 * sign-in again, exactly as SetupActivity does post-login, and the healthy
 * session resumes the auth-paused rows of this identity. Step 4: the row is
 * queued again, so the durable drain delivers it.
 */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
public class OutboxKeystoreLossTest {

    private static final String I = "inst-1";
    private static final String U = "user-1";

    private Context ctx;
    private OutboxStore db;

    @Before
    public void setUp() {
        ctx = RuntimeEnvironment.getApplication();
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
    public void queuedSharesSurviveKeystoreLossAndDeliverAfterSignIn() {
        String text = "https://e.io/kept-through-keystore-loss";
        String id = db.insert(I, U, "a@b.c", "https://e.example", text, null);

        // 1. Delivery's 401 paused the row while the user was locked out.
        db.pauseAuthFor(I, U, "delivery 401");
        assertEquals(OutboxStore.STATE_PAUSED, db.listNewest(1).get(0).state);

        // 2. Keystore loss: Creds.save stores the encrypted token, then the
        //    stored token is removed, as Creds.session's decrypt-failure catch
        //    does. The session drops to null; the row stays put.
        Creds.Profile profile = new Creds.Profile("https://e.example", I, U, "a@b.c",
                null, null);
        Creds.save(ctx, profile, "tok");
        ctx.getSharedPreferences("clipshelf", Context.MODE_PRIVATE)
                .edit().remove("session_token").commit();
        assertNull(Creds.session(ctx));
        OutboxStore.Row kept = db.listNewest(1).get(0);
        assertEquals(id, kept.id);
        assertEquals(text, kept.text);
        assertEquals(OutboxStore.STATE_PAUSED, kept.state);

        // 3. Re-sign-in, exactly as SetupActivity does post-login.
        Creds.save(ctx, profile, "tok");
        new OutboxStore(ctx).resetAuthPaused(I, U);

        // 4. Resumed: the durable drain delivers the row.
        List<OutboxStore.Row> queued = db.listQueuedFor(I, U, 10);
        assertEquals(1, queued.size());
        assertEquals(id, queued.get(0).id);
        assertEquals(OutboxStore.STATE_QUEUED, queued.get(0).state);
    }
}
