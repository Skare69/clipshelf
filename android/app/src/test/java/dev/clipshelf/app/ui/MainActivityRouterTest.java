package dev.clipshelf.app.ui;

import static android.content.Intent.FLAG_ACTIVITY_CLEAR_TOP;
import static android.content.Intent.FLAG_ACTIVITY_SINGLE_TOP;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import android.app.Application;
import android.content.Context;
import android.content.Intent;

import androidx.work.testing.WorkManagerTestInitHelper;

import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.Robolectric;
import org.robolectric.RobolectricTestRunner;
import org.robolectric.RuntimeEnvironment;
import org.robolectric.Shadows;
import org.robolectric.annotation.Config;

import java.security.Provider;
import java.security.Security;

import dev.clipshelf.app.Creds;
import dev.clipshelf.app.PendingLogoutRetryTest;
import dev.clipshelf.app.R;

/**
 * The router finishes itself, so with launchMode="singleTask" a relaunch
 * (launcher icon, share-sheet "Open") has no live MainActivity to clear to and
 * stacks a fresh one on top of the old task. The intents it starts must carry
 * CLEAR_TOP|SINGLE_TOP, so the target reuses the running Library/Setup instead
 * of stacking a second one (regression: relaunch from Settings stacked a second
 * Library and Back stopped exiting).
 */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
public class MainActivityRouterTest {

    private static final int ROUTE_FLAGS = FLAG_ACTIVITY_CLEAR_TOP | FLAG_ACTIVITY_SINGLE_TOP;

    private Context ctx;

    @Before
    public void setUp() {
        // Robolectric has no AndroidKeyStore: reuse the fixed-key stand-in so
        // Creds.save/session round-trip through the real AES-GCM path.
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
        ctx = RuntimeEnvironment.getApplication();
        // The signed-in branch enqueues WorkManager work; the test initializer
        // absorbs it without touching the network.
        WorkManagerTestInitHelper.initializeTestWorkManager(ctx);
    }

    /**
     * Raw-prefs helper for the router's signed-out side: it writes the profile
     * without a usable token, i.e. the signed-out-but-profile-present state
     * (sign-in pending, or a Keystore token that was lost). The signed-in test
     * signs in through Creds.save instead.
     */
    private void writeSignedIn(boolean signedIn) {
        if (!signedIn) {
            return;
        }
        // Profile is written via the real prefs keys; no token is written here.
        ctx.getSharedPreferences("clipshelf", Context.MODE_PRIVATE)
                .edit()
                .putString("endpoint", "https://e.example")
                .putString("instance_id", "inst-1")
                .putString("user_id", "user-1")
                .putString("email", "a@b.c")
                .commit();
    }

    private Intent assertRoutedTo(Class<?> target) {
        MainActivity router = Robolectric.buildActivity(MainActivity.class).setup().get();
        Intent routed = Shadows.shadowOf((Application) ctx).getNextStartedActivity();
        assertNotNull("router started no activity", routed);
        assertEquals(target.getName(), routed.getComponent().getClassName());
        assertEquals(ROUTE_FLAGS, routed.getFlags() & ROUTE_FLAGS);
        assertTrue("router must finish at once", router.isFinishing());
        return routed;
    }

    /** Signed in: the router reuses the existing Library instead of stacking one. */
    @Test
    public void signedInRoutesToLibraryWithClearTopSingleTop() {
        Creds.save(ctx, new Creds.Profile("https://e.example", "inst-1", "user-1", "a@b.c",
                null, null), "tok");
        assertRoutedTo(LibraryActivity.class);
    }

    /** Signed out: the same reuse contract holds for the setup screen, and a
     *  first launch opens it silently — no session-expired notice. */
    @Test
    public void signedOutRoutesToSetupWithClearTopSingleTop() {
        writeSignedIn(false);
        assertNull("first launch must open setup silently",
                assertRoutedTo(SetupActivity.class).getStringExtra(SetupActivity.EXTRA_NOTICE));
    }

    /** Keystore reset / restore on new hardware: the profile survives but the
     *  token is unusable. The router must send the user to setup, not to a
     *  Library that would finish at once (regression: the app opened and
     *  closed, sign-in unreachable). */
    @Test
    public void profileWithoutUsableTokenRoutesToSetup() {
        writeSignedIn(true);
        assertEquals(ctx.getString(R.string.session_expired),
                assertRoutedTo(SetupActivity.class).getStringExtra(SetupActivity.EXTRA_NOTICE));
    }

    /** A token that no longer decrypts (Creds.session's decrypt-failure catch):
     *  route to setup; the catch removes only the token, so the profile stays
     *  and sign-in can restore the session. */
    @Test
    public void garbageTokenRoutesToSetupAndKeepsProfile() {
        writeSignedIn(true);
        ctx.getSharedPreferences("clipshelf", Context.MODE_PRIVATE)
                .edit()
                .putString("session_token", "not-a-valid-token")
                .commit();
        assertEquals(ctx.getString(R.string.session_expired),
                assertRoutedTo(SetupActivity.class).getStringExtra(SetupActivity.EXTRA_NOTICE));
        // The catch dropped the unusable token only; the profile survived.
        assertNotNull(ctx.getSharedPreferences("clipshelf", Context.MODE_PRIVATE)
                .getString("endpoint", null));
    }
}
