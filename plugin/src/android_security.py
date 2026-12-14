"""Android Keystore bridge. No host fallback or export of device keys."""
from pathlib import Path
from .rewind_build import KEY_NAMESPACE, STORAGE_DIRECTORY
from .rewind_core import StorageBusy

AES_ALIAS = KEY_NAMESPACE + ".aes"
HMAC_ALIAS = KEY_NAMESPACE + ".hmac"
NONCE_SIZE = 12


class SecurityUnavailable(RuntimeError):
    pass


def _java_bytes(data):
    from java import jarray, jbyte
    return jarray(jbyte)(data)


def _bytes(array):
    return bytes(array)


class AndroidCrypto:
    def __init__(self, *, existing):
        from java.security import KeyStore
        from javax.crypto import KeyGenerator
        from android.security.keystore import KeyGenParameterSpec, KeyProperties
        from java import jarray, jclass

        store = KeyStore.getInstance("AndroidKeyStore")
        store.load(None, None)
        if existing and not all(store.containsAlias(a) for a in (AES_ALIAS,HMAC_ALIAS)):
            raise SecurityUnavailable("missing_existing_key")
        string_array = jarray(jclass("java.lang.String"))
        if not store.containsAlias(AES_ALIAS):
            builder = KeyGenParameterSpec.Builder(AES_ALIAS,
                      KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
            builder.setKeySize(256)
            builder.setBlockModes(string_array([KeyProperties.BLOCK_MODE_GCM]))
            builder.setEncryptionPaddings(string_array([KeyProperties.ENCRYPTION_PADDING_NONE]))
            builder.setRandomizedEncryptionRequired(True)
            # Background storage and UI authentication are distinct. No auth-bound
            # key is used here, because background recording must remain possible.
            generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES,"AndroidKeyStore")
            generator.init(builder.build())
            generator.generateKey()
        if not store.containsAlias(HMAC_ALIAS):
            builder = KeyGenParameterSpec.Builder(HMAC_ALIAS,
                      KeyProperties.PURPOSE_SIGN | KeyProperties.PURPOSE_VERIFY)
            builder.setKeySize(256)
            builder.setDigests(string_array([KeyProperties.DIGEST_SHA256]))
            generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_HMAC_SHA256,"AndroidKeyStore")
            generator.init(builder.build())
            generator.generateKey()
        self._aes = store.getKey(AES_ALIAS,None)
        self._hmac = store.getKey(HMAC_ALIAS,None)
        if self._aes is None or self._hmac is None:
            raise SecurityUnavailable("unavailable_key")
        check = b"rewind:keystore:probe"
        if self.open(self.seal(check,check),check) != check or self.token(check) != self.token(check):
            raise SecurityUnavailable("key_self_test")

    def seal(self, data, aad):
        from javax.crypto import Cipher
        cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE,self._aes)
        cipher.updateAAD(_java_bytes(aad))
        nonce = _bytes(cipher.getIV())
        if len(nonce) != NONCE_SIZE:
            raise SecurityUnavailable("nonce_size")
        ciphertext = _bytes(cipher.doFinal(_java_bytes(data)))
        if len(ciphertext) != len(data)+16:
            raise SecurityUnavailable("tag_size")
        return nonce+ciphertext

    def open(self, blob, aad):
        from javax.crypto import Cipher
        from javax.crypto.spec import GCMParameterSpec
        if len(blob) < NONCE_SIZE+16:
            raise SecurityUnavailable("invalid_blob")
        cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE,self._aes,GCMParameterSpec(128,_java_bytes(blob[:NONCE_SIZE])))
        cipher.updateAAD(_java_bytes(aad))
        return _bytes(cipher.doFinal(_java_bytes(blob[NONCE_SIZE:])))

    def token(self, data):
        from javax.crypto import Mac
        mac = Mac.getInstance("HmacSHA256")
        mac.init(self._hmac)
        return _bytes(mac.doFinal(_java_bytes(data)))

    def close(self):
        import os
        fd = getattr(self, "_lease_fd", None)
        if fd is not None:
            self._lease_fd = None
            os.close(fd)
        self._aes = self._hmac = None


def app_context():
    from org.telegram.messenger import ApplicationLoader
    context = ApplicationLoader.applicationContext
    if context is None:
        raise SecurityUnavailable("context_unavailable")
    return context


def open_storage():
    import errno
    import fcntl
    import os
    base = Path(str(app_context().getNoBackupFilesDir().getAbsolutePath()))
    path = base / STORAGE_DIRECTORY
    if path.is_symlink():
        raise SecurityUnavailable("storage_path")
    path.mkdir(mode=0o700,parents=False,exist_ok=True)
    db = path/"history.sqlite"
    if any((path/name).is_symlink() for name in ("history.sqlite","history.sqlite-wal","history.sqlite-shm","history.sqlite-journal")):
        raise SecurityUnavailable("storage_path")
    fd = os.open(path/"writer.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN,errno.EACCES):
                raise StorageBusy("writer_busy") from None
            raise
        existing = any((path/name).exists() for name in ("history.sqlite","history.sqlite-wal","history.sqlite-shm","history.sqlite-journal"))
        crypto = AndroidCrypto(existing=existing)
        crypto._lease_fd = fd
        return db, crypto
    except BaseException:
        os.close(fd)
        raise


def credential_intent():
    from android.content import Context
    keyguard = app_context().getSystemService(Context.KEYGUARD_SERVICE)
    if keyguard is None or not keyguard.isDeviceSecure():
        raise SecurityUnavailable("device_credential_unavailable")
    intent = keyguard.createConfirmDeviceCredentialIntent("Rewind",None)
    if intent is None:
        raise SecurityUnavailable("device_credential_unavailable")
    return intent
