import os
import unittest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from plugin.src.rewind_backup import encode, decode, BackupError, MAX_PLAINTEXT
from plugin.src.rewind_core import Snapshot
from dataclasses import asdict


class HostBackend:
    def encrypt(self,key,nonce,plaintext,aad):
        return AESGCM(key).encrypt(nonce,plaintext,aad)
    def decrypt(self,key,nonce,ciphertext,aad):
        return AESGCM(key).decrypt(nonce,ciphertext,aad)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.backend = HostBackend()
        self.rows = [dict(asdict(Snapshot('a','d','m','e','personal','message','Синтетика','Test','UNIQUE_SYNTHETIC_12345',1000,'1')), id='test', favorite=True, viewed=False)]
        self.password = 'test-passphrase'

    def test_roundtrip_randomized(self):
        first = encode(self.rows,self.password,self.backend)
        second = encode(self.rows,self.password,self.backend)
        self.assertNotEqual(first,second)
        self.assertNotIn(b'UNIQUE_SYNTHETIC_12345',first)
        self.assertEqual(decode(first,self.password,self.backend),self.rows)

    def test_wrong_password_tamper_truncation(self):
        blob = encode(self.rows,self.password,self.backend)
        for value,password in [(blob,'wrong-password'),(blob[:-1]+bytes([blob[-1]^1]),self.password),(blob[:-1],self.password),(b'x'+blob[1:],self.password)]:
            with self.subTest(length=len(value)):
                with self.assertRaises(BackupError):
                    decode(value,password,self.backend)

    def test_invalid_input_rejected(self):
        for rows in ([{'text':'incomplete'}],[dict(self.rows[0],favorite='yes')]):
            with self.assertRaises(BackupError):
                encode(rows,self.password,self.backend)
        with self.assertRaises(BackupError):
            encode(self.rows,'short',self.backend)
        with self.assertRaises(BackupError):
            decode(b'\x00'*(MAX_PLAINTEXT+128),self.password,self.backend)

    def test_empty(self):
        self.assertEqual(decode(encode([],self.password,self.backend),self.password,self.backend),[])

    def test_authenticated_build_domains_and_legacy_refusal(self):
        from plugin.src.rewind_backup import LEGACY_MAGIC
        for qa in (False,True):
            blob=encode(self.rows,self.password,self.backend,qa=qa)
            self.assertEqual(decode(blob,self.password,self.backend,qa=qa),self.rows)
            with self.assertRaisesRegex(BackupError,"backup_build_mismatch"):
                decode(blob,self.password,self.backend,qa=not qa)
            legacy=LEGACY_MAGIC+b"\x01"+blob[9:]
            with self.assertRaisesRegex(BackupError,"legacy_backup_ambiguous"):
                decode(legacy,self.password,self.backend,qa=qa)
        # Altering the authenticated magic cannot transform a QA file.
        from plugin.src.rewind_backup import MAGIC
        qa_blob=encode(self.rows,self.password,self.backend,qa=True)
        with self.assertRaisesRegex(BackupError,"authentication_failed"):
            decode(MAGIC+qa_blob[8:],self.password,self.backend)
