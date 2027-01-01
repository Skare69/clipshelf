package dev.clipshelf.app.ui;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import android.app.Application;
import android.content.Context;
import android.content.Intent;
import android.widget.TextView;

import org.junit.After;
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

import dev.clipshelf.app.PendingLogoutRetryTest;
import dev.clipshelf.app.R;

/**
 * Representative guard for a null session on entry (Keystore reset, restore on
 * new hardware): the screen must route to setup with the session_expired
 * notice while it finishes, not open and close on a dialog nobody sees.
 * Library is the screen the router opens first; Settings, Collections,
 * CollectionDetail, Entry and Asset share the same one-line guard through
 * Ui.sessionExpiredToSetup.
 */
@RunWith(RobolectricTestRunner.class)
@Config(sdk = 34)
public class LibrarySessionGuardTest {

    private Context ctx;
    private org.robolectric.android.controller.ActivityController<LibraryActivity> controller;

    @Before
    public void setUp() {
        // Robolectric has no AndroidKeyStore: the fixed-key stand-in is
        // harmless here (no token to decrypt) and mirrors the ui-package tests.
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
        // Profile present, token absent: Creds.session() returns null, the
        // broken state every onCreate guard routes to setup.
        ctx.getSharedPreferences("clipshelf", Context.MODE_PRIVATE)
                .edit()
                .putString("endpoint", "https://e.example")
                .putString("instance_id", "inst-1")
                .putString("user_id", "user-1")
                .putString("email", "a@b.c")
                .commit();
    }

    @Test
    public void nullSessionOnEntryRoutesToSetupWithNoticeAndFinishes() {
        controller = Robolectric.buildActivity(LibraryActivity.class).setup();

        Intent routed = Shadows.shadowOf((Application) ctx).getNextStartedActivity();
        assertEquals(SetupActivity.class.getName(), routed.getComponent().getClassName());
        assertEquals(ctx.getString(R.string.session_expired),
                routed.getStringExtra(SetupActivity.EXTRA_NOTICE));
        assertTrue("guard must finish the dead screen at once", controller.get().isFinishing());

        // The notice must be visible on setup, not only present on the
        // intent: open SetupActivity exactly as the guard's start delivers it.
        SetupActivity setup = Robolectric.buildActivity(SetupActivity.class, routed).setup().get();
        TextView status = setup.findViewById(R.id.setup_status);
        assertEquals(ctx.getString(R.string.session_expired), status.getText().toString());
    }

    @After
    public void tearDown() {
        if (controller != null) {
            controller.destroy();
        }
    }
}
