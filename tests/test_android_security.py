"""Host test for actual POSIX writer lease; Android Keystore is mocked."""
import fcntl
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from plugin.src import android_security
from plugin.src.rewind_core import StorageBusy


class LeaseTests(unittest.TestCase):
    def test_contended_writer_never_touches_crypto(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp)
            directory=base/android_security.STORAGE_DIRECTORY
            directory.mkdir()
            fd=os.open(directory/"writer.lock",os.O_CREAT|os.O_RDWR,0o600)
            context=Mock()
            context.getNoBackupFilesDir.return_value.getAbsolutePath.return_value=str(base)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with patch.object(android_security,"app_context",return_value=context), patch.object(android_security,"AndroidCrypto") as crypto:
                    with self.assertRaises(StorageBusy):
                        android_security.open_storage()
                    crypto.assert_not_called()
                    self.assertFalse((directory/"history.sqlite").exists())
            finally:
                os.close(fd)
