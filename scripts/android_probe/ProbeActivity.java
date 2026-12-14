package org.rewind.qa.platform;

import android.app.Activity;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.os.Bundle;
import android.os.SystemClock;
import android.service.notification.StatusBarNotification;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Log;
import android.widget.TextView;
import java.io.File;
import java.nio.file.Files;
import java.security.KeyStore;
import java.util.Arrays;
import javax.crypto.AEADBadTagException;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.Mac;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** Own-package synthetic platform checks; no Telegram, plugin or personal data. */
public final class ProbeActivity extends Activity {
    private static final String TAG = "RewindPlatformProbe";
    private static final String CHANNEL = "probe_enabled", BLOCKED = "probe_blocked";
    private static final int ID = 4811;
    private static final byte[] PLAIN = {11, 22, 33, 44};
    private static final byte[] AAD = {55, 66, 77};
    private NotificationManager nm;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        TextView status = new TextView(this);
        status.setText("Synthetic Rewind platform probe");
        setContentView(status);
        nm = getSystemService(NotificationManager.class);
        boolean denied = getIntent().getBooleanExtra("denied", false);
        boolean reopen = getIntent().getBooleanExtra("reopen", false);
        new Thread(() -> {
            try {
                if (denied) {
                    permissionDenied();
                } else if (reopen) {
                    reopen();
                } else {
                    notifications();
                    crypto();
                }
                Log.i(TAG, "RESULT PASS");
                runOnUiThread(() -> status.setText("Platform probe: PASS"));
            } catch (Throwable e) {
                Log.e(TAG, "RESULT FAIL " + e.getClass().getSimpleName() + ": " + e.getMessage());
                runOnUiThread(() -> status.setText("Platform probe: FAIL"));
            } finally {
                nm.cancelAll();
            }
        }, "RewindPlatformProbe").start();
    }

    private static void check(boolean ok, String criterion) {
        if (!ok) throw new AssertionError(criterion);
        Log.i(TAG, "PASS " + criterion);
    }
    private Notification notification(String channel, String text) {
        return new Notification.Builder(this, channel)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle("Synthetic").setContentText(text)
            .setCategory(Notification.CATEGORY_MESSAGE).build();
    }
    private StatusBarNotification active(int id) {
        for (StatusBarNotification sbn : nm.getActiveNotifications()) {
            if (getPackageName().equals(sbn.getPackageName()) && sbn.getId() == id
                && sbn.getTag() == null) return sbn;
        }
        return null;
    }
    private StatusBarNotification matching(int id, String text, long newerThan) {
        StatusBarNotification sbn = active(id);
        if (sbn == null || sbn.getPostTime() <= newerThan) return null;
        CharSequence value = sbn.getNotification().extras.getCharSequence(Notification.EXTRA_TEXT);
        return text.contentEquals(value == null ? "" : value) ? sbn : null;
    }
    private StatusBarNotification awaitMatch(int id, String text, long newerThan) {
        long deadline = SystemClock.elapsedRealtime() + 2000;
        do {
            StatusBarNotification value = matching(id, text, newerThan);
            if (value != null) return value;
            SystemClock.sleep(20);
        } while (SystemClock.elapsedRealtime() < deadline);
        return null;
    }
    private void notifications() {
        nm.cancelAll();
        nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Synthetic enabled",
            NotificationManager.IMPORTANCE_DEFAULT));
        nm.createNotificationChannel(new NotificationChannel(BLOCKED, "Synthetic blocked",
            NotificationManager.IMPORTANCE_NONE));
        check(nm.areNotificationsEnabled(), "notification_permission_enabled");
        long start = SystemClock.elapsedRealtimeNanos();
        nm.notify(ID, notification(CHANNEL, "alpha"));
        StatusBarNotification first = matching(ID, "alpha", 0);
        Log.i(TAG, "OBS immediate_first=" + (first != null) + " elapsed_us=" +
            (SystemClock.elapsedRealtimeNanos() - start) / 1000);
        if (first == null) first = awaitMatch(ID, "alpha", 0);
        check(first != null, "own_active_post");
        long post = first.getPostTime();
        String key = first.getKey();
        SystemClock.sleep(30);
        nm.notify(ID, notification(CHANNEL, "beta"));
        StatusBarNotification second = matching(ID, "beta", post);
        Log.i(TAG, "OBS immediate_update=" + (second != null));
        if (second == null) second = awaitMatch(ID, "beta", post);
        check(second != null && key.equals(second.getKey()), "updated_same_key_new_post");
        nm.cancel(ID);
        long deadline = SystemClock.elapsedRealtime() + 2000;
        while (active(ID) != null && SystemClock.elapsedRealtime() < deadline)
            SystemClock.sleep(20);
        check(active(ID) == null, "cancel_removes_active_post");
        check(nm.getNotificationChannel(BLOCKED).getImportance() == NotificationManager.IMPORTANCE_NONE,
            "blocked_channel_importance");
        nm.notify(ID + 1, notification(BLOCKED, "blocked"));
        SystemClock.sleep(300);
        check(active(ID + 1) == null, "successful_notify_not_posted_blocked_channel");
    }
    private void permissionDenied() {
        nm.cancelAll();
        check(!nm.areNotificationsEnabled(), "permission_disabled");
        nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Synthetic enabled",
            NotificationManager.IMPORTANCE_DEFAULT));
        nm.notify(ID, notification(CHANNEL, "denied"));
        SystemClock.sleep(300);
        check(active(ID) == null, "successful_notify_not_posted_permission_denied");
    }
    private KeyStore store() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        return ks;
    }
    private SecretKey aes(KeyStore ks) throws Exception {
        if (!ks.containsAlias("probe.aes")) {
            KeyGenerator kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
            kg.init(new KeyGenParameterSpec.Builder("probe.aes",
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setKeySize(256).setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(true).build());
            kg.generateKey();
        }
        return (SecretKey) ks.getKey("probe.aes", null);
    }
    private byte[] encrypt(SecretKey key) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key);
        cipher.updateAAD(AAD);
        byte[] nonce = cipher.getIV(), ct = cipher.doFinal(PLAIN);
        check(nonce.length == 12 && ct.length == PLAIN.length + 16, "gcm_nonce_tag_sizes");
        byte[] blob = Arrays.copyOf(nonce, nonce.length + ct.length);
        System.arraycopy(ct, 0, blob, nonce.length, ct.length);
        return blob;
    }
    private byte[] decrypt(SecretKey key, byte[] blob) throws Exception {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(128, Arrays.copyOf(blob, 12)));
        cipher.updateAAD(AAD);
        return cipher.doFinal(Arrays.copyOfRange(blob, 12, blob.length));
    }
    private File blobFile() { return new File(getNoBackupFilesDir(), "synthetic.gcm"); }
    private void crypto() throws Exception {
        KeyStore ks = store();
        SecretKey key = aes(ks);
        check(key.getEncoded() == null, "keystore_key_nonexportable");
        byte[] first = encrypt(key), second = encrypt(key);
        check(!Arrays.equals(Arrays.copyOf(first, 12), Arrays.copyOf(second, 12)), "randomized_iv");
        check(Arrays.equals(decrypt(key, first), PLAIN), "gcm_roundtrip");
        Files.write(blobFile().toPath(), first);
        first[first.length - 1] ^= 1;
        boolean rejected = false;
        try { decrypt(key, first); } catch (AEADBadTagException expected) { rejected = true; }
        check(rejected, "gcm_tamper_rejected");
        if (!ks.containsAlias("probe.hmac")) {
            KeyGenerator kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_HMAC_SHA256, "AndroidKeyStore");
            kg.init(new KeyGenParameterSpec.Builder("probe.hmac",
                KeyProperties.PURPOSE_SIGN | KeyProperties.PURPOSE_VERIFY)
                .setKeySize(256).setDigests(KeyProperties.DIGEST_SHA256).build());
            kg.generateKey();
        }
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(ks.getKey("probe.hmac", null));
        byte[] a = mac.doFinal(PLAIN), b = mac.doFinal(PLAIN);
        check(a.length == 32 && Arrays.equals(a, b), "keystore_hmac_stable");
    }
    private void reopen() throws Exception {
        KeyStore ks = store();
        check(ks.containsAlias("probe.aes") && ks.containsAlias("probe.hmac"), "keystore_aliases_after_restart");
        check(Arrays.equals(decrypt((SecretKey)ks.getKey("probe.aes", null),
            Files.readAllBytes(blobFile().toPath())), PLAIN), "encrypted_blob_after_restart");
    }
}
