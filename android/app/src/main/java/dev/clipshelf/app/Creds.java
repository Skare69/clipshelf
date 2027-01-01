package dev.clipshelf.app;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

import dev.clipshelf.app.net.Api;
import dev.clipshelf.app.outbox.OutboxPolicy;

/**
 * Profile = endpoint + server instance + account identity (+ default
 * destination). The allauth session token is the only secret kept on the
 * phone; it is AES-GCM encrypted with an Android Keystore key and stored
 * separately from the outbox database. The password is never persisted.
 */
public final class Creds {

    public static final class Profile {
        public final String endpoint, instanceId, userId, email;
        public final String defaultCollectionId, defaultCollectionName;

        public Profile(String endpoint, String instanceId, String userId, String email,
                String defaultCollectionId, String defaultCollectionName) {
            this.endpoint = endpoint;
            this.instanceId = instanceId;
            this.userId = userId;
            this.email = email;
            this.defaultCollectionId = defaultCollectionId;
            this.defaultCollectionName = defaultCollectionName;
        }
    }

    public static final class Session {
        public final Profile profile;
        public final String token;

        public Session(Profile profile, String token) {
            this.profile = profile;
            this.token = token;
        }
    }

    private static final String PREFS = "clipshelf";
    private static final String KEY_ALIAS = "clipshelf.session";
    private static final String K_ENDPOINT = "endpoint";
    private static final String K_INSTANCE = "instance_id";
    private static final String K_USER = "user_id";
    private static final String K_EMAIL = "email";
    private static final String K_DEFAULT_COL = "default_collection_id";
    private static final String K_DEFAULT_COL_NAME = "default_collection_name";
    private static final String K_DEFAULT_COL_EPOCH = "default_collection_epoch";
    private static final String K_TOKEN = "session_token";

    private Creds() {
    }

    public static Profile profile(Context ctx) {
        SharedPreferences p = prefs(ctx);
        String endpoint = p.getString(K_ENDPOINT, null);
        if (endpoint == null) {
            return null;
        }
        return new Profile(endpoint,
                p.getString(K_INSTANCE, ""), p.getString(K_USER, ""),
                p.getString(K_EMAIL, ""),
                p.getString(K_DEFAULT_COL, null), p.getString(K_DEFAULT_COL_NAME, ""));
    }

    /** Active session, or null when signed out or the Keystore key was lost/invalidated. */
    public static Session session(Context ctx) {
        Profile profile = profile(ctx);
        if (profile == null) {
            return null;
        }
        String stored = prefs(ctx).getString(K_TOKEN, null);
        if (stored == null) {
            return null;
        }
        try {
            return new Session(profile, decrypt(stored));
        } catch (Exception e) {
            // Key invalidated (e.g. restore on new hardware): drop the unusable
            // token, keep the profile and the outbox untouched; user signs in again.
            prefs(ctx).edit().remove(K_TOKEN).apply();
            return null;
        }
    }

    /**
     * One lock for the writers of the profile keys. A /api/me answer can
     * arrive after a sign-out, after a sign-in to another account, or after a
     * local default change. The check and the write in syncDefaultCollection
     * run under this lock with save, updateDefaultCollection and clear, so
     * the later local change wins and the late answer never writes a foreign
     * value over the stored profile.
     */
    private static final Object LOCK = new Object();

    public static void save(Context ctx, Profile profile, String token) {
        synchronized (LOCK) {
            long epoch = nextDefaultEpoch(ctx);
            prefs(ctx).edit()
                    .putString(K_ENDPOINT, profile.endpoint)
                    .putString(K_INSTANCE, profile.instanceId)
                    .putString(K_USER, profile.userId)
                    .putString(K_EMAIL, profile.email)
                    .putString(K_DEFAULT_COL, profile.defaultCollectionId)
                    .putString(K_DEFAULT_COL_NAME, profile.defaultCollectionName)
                    .putLong(K_DEFAULT_COL_EPOCH, epoch)
                    .putString(K_TOKEN, encrypt(token))
                    .apply();
        }
    }

    /** Hostname/origin changes adopt a fresh session via Api.adoptCandidate. */

    public static void updateDefaultCollection(Context ctx, String id, String name) {
        synchronized (LOCK) {
            long epoch = nextDefaultEpoch(ctx);
            prefs(ctx).edit().putString(K_DEFAULT_COL, id)
                    .putString(K_DEFAULT_COL_NAME, name)
                    .putLong(K_DEFAULT_COL_EPOCH, epoch).apply();
        }
    }

    /**
     * How many times the stored default destination has been written by a
     * session change or a user choice: save and updateDefaultCollection
     * each bump it. The sync only reads it, and clear keeps it, so the
     * count never starts over. A caller pins the value before it issues a
     * request, so syncDefaultCollection can drop an answer that waited out
     * such a write.
     */
    public static long defaultCollectionEpoch(Context ctx) {
        return prefs(ctx).getLong(K_DEFAULT_COL_EPOCH, 0);
    }

    /** Next epoch value; the caller puts it into its single edit under the lock. */
    private static long nextDefaultEpoch(Context ctx) {
        return prefs(ctx).getLong(K_DEFAULT_COL_EPOCH, 0) + 1;
    }

    /**
     * Re-stores the default destination from a fresh /api/me payload, but
     * only when the payload still belongs to the profile now stored on the
     * phone and the stored default has not moved since the request started.
     * defaultEpochBeforeRequest is Creds.defaultCollectionEpoch(ctx) read
     * immediately before the request was issued. A session change (save) or
     * a user choice (updateDefaultCollection) moves the stored epoch after
     * the pin, so such a value wins over the late answer, whatever the
     * values are. The sync's own write does not move the epoch, so sibling
     * refreshes keep last-write-wins: a newer refresh answer is not dropped
     * because an older one landed first. The check and the write share the
     * lock with the writers. Queued outbox rows keep the destination stored
     * at share time.
     */
    public static void syncDefaultCollection(Context ctx, Api.Me me,
            long defaultEpochBeforeRequest) {
        synchronized (LOCK) {
            Profile stored = profile(ctx);
            if (stored == null) {
                return; // signed out while the request waited: nothing to refresh
            }
            if (!OutboxPolicy.identityMatches(me.instanceId, me.userId,
                    stored.instanceId, stored.userId)) {
                return; // the answer belongs to another account or server: never write it
            }
            if (defaultCollectionEpoch(ctx) != defaultEpochBeforeRequest) {
                return; // the stored default moved after the request started: keep it
            }
            prefs(ctx).edit()
                    .putString(K_DEFAULT_COL, me.defaultCollectionId)
                    .putString(K_DEFAULT_COL_NAME, me.defaultCollectionName())
                    .apply();
        }
    }

    /**
     * Sign out: clears profile + token. Outbox rows are deliberately
     * preserved, and the default epoch survives too, so the counter never
     * starts over for a later sign-in.
     */
    public static void clear(Context ctx) {
        synchronized (LOCK) {
            long epoch = prefs(ctx).getLong(K_DEFAULT_COL_EPOCH, 0);
            prefs(ctx).edit().clear().putLong(K_DEFAULT_COL_EPOCH, epoch).apply();
        }
    }

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    // ---- Keystore AES-GCM (shared with PendingLogout; never plaintext at rest) ----

    private static SecretKey key() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        java.security.Key existing = ks.getKey(KEY_ALIAS, null);
        if (existing instanceof SecretKey) {
            return (SecretKey) existing;
        }
        KeyGenerator gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        gen.init(new KeyGenParameterSpec.Builder(KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build());
        return gen.generateKey();
    }

    static String encrypt(String plain) {
        try {
            Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
            c.init(Cipher.ENCRYPT_MODE, key());
            byte[] iv = c.getIV();
            byte[] ct = c.doFinal(plain.getBytes(java.nio.charset.StandardCharsets.UTF_8));
            byte[] out = new byte[iv.length + ct.length];
            System.arraycopy(iv, 0, out, 0, iv.length);
            System.arraycopy(ct, 0, out, iv.length, ct.length);
            return Base64.encodeToString(out, Base64.NO_WRAP);
        } catch (Exception e) {
            throw new IllegalStateException("Session token encryption failed", e);
        }
    }

    static String decrypt(String stored) throws Exception {
        byte[] all = Base64.decode(stored, Base64.NO_WRAP);
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, all, 0, 12));
        byte[] pt = c.doFinal(all, 12, all.length - 12);
        return new String(pt, java.nio.charset.StandardCharsets.UTF_8);
    }
}
