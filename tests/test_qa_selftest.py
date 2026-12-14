"""Synthetic self-test: real repository, substitute only the JCA boundary."""
import json
import unittest
from unittest.mock import patch
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class Backend:
    def encrypt(self, key, nonce, data, aad):
        return AESGCM(key).encrypt(nonce, data, aad)

    def decrypt(self, key, nonce, data, aad):
        return AESGCM(key).decrypt(nonce, data, aad)


class SelfTestTests(unittest.TestCase):
    def test_isolated_real_repository_and_fixed_statuses(self):
        from plugin.src import qa_selftest
        from plugin.src.rewind_core import Repository
        paths = []
        def create(path, crypto):
            paths.append(path)
            return Repository(path, crypto)
        with patch.object(qa_selftest, "AndroidBackupCrypto", Backend), patch.object(qa_selftest, "Repository", side_effect=create):
            report = qa_selftest.run_selftest()
        self.assertEqual(paths, [":memory:"])
        self.assertEqual(report["evidence"], "synthetic_route_policy_repository_not_native_capture")
        self.assertEqual(report["result"], "pass")
        self.assertEqual(set(report["checks"]), set(qa_selftest.CHECKS))
        self.assertTrue(all(v == "pass" for v in report["checks"].values()))
        self.assertFalse(report["live_capture"])
        self.assertNotIn("REWIND_QA_SELFTEST", json.dumps(report))

    def test_failed_crypto_does_not_claim_success_or_disclose_exception(self):
        from plugin.src import qa_selftest
        class BadBackend(Backend):
            def encrypt(self, *args):
                raise RuntimeError("PRIVATE_EXCEPTION_SENTINEL")
        with patch.object(qa_selftest, "AndroidBackupCrypto", BadBackend):
            report = qa_selftest.run_selftest()
        self.assertEqual(report["result"], "fail")
        self.assertEqual(report["checks"]["crypto_roundtrip"], "fail")
        self.assertEqual(report["checks"]["allowed_policy"], "not_run")
        self.assertNotIn("PRIVATE_EXCEPTION_SENTINEL", json.dumps(report))

    def test_cancellation_regression_detected(self):
        from plugin.src import qa_selftest
        from plugin.src.rewind_core import Repository
        original = Repository.add
        def broken(repo, snapshot, policy, cancelled=None):
            return original(repo, snapshot, policy, cancelled=None)
        with patch.object(qa_selftest, "AndroidBackupCrypto", Backend), patch.object(Repository, "add", broken):
            report = qa_selftest.run_selftest()
        self.assertEqual(report["result"], "fail")
        self.assertEqual(report["checks"]["cancel_rollback"], "fail")

    def test_cleanup_failure_not_hidden(self):
        from plugin.src import qa_selftest
        from plugin.src.rewind_core import Repository
        original = Repository.close
        def broken(repo):
            original(repo)
            raise RuntimeError("PRIVATE_CLOSE_SENTINEL")
        with patch.object(qa_selftest, "AndroidBackupCrypto", Backend), patch.object(Repository, "close", broken):
            report = qa_selftest.run_selftest()
        self.assertEqual(report["result"], "fail")
        self.assertEqual(report["checks"]["cleanup"], "fail")
        self.assertNotIn("PRIVATE_CLOSE_SENTINEL", json.dumps(report))

    def test_route_classifier_mutation_detected_without_live_access(self):
        from plugin.src import qa_selftest
        with patch.object(qa_selftest, "AndroidBackupCrypto", Backend), patch.object(
            qa_selftest._FixtureBoundary, "classify", return_value="allowed_route"
        ):
            report = qa_selftest.run_selftest()
        self.assertEqual(report["result"], "fail")
        self.assertEqual(report["checks"]["route_foreign_dialog"], "fail")
        self.assertEqual(report["checks"]["route_stop"], "not_run")

    def test_policy_mutation_detected(self):
        from plugin.src import qa_selftest
        with patch.object(qa_selftest, "AndroidBackupCrypto", Backend), patch.object(
            qa_selftest.Policy, "allows", return_value=True
        ):
            report = qa_selftest.run_selftest()
        self.assertEqual(report["result"], "fail")
        self.assertEqual(report["checks"]["foreign_account"], "fail")

    def test_tamper_acceptance_mutation_detected(self):
        from plugin.src import qa_selftest
        from cryptography.exceptions import InvalidTag
        class BadBackend(Backend):
            def decrypt(self, *args):
                try:
                    return super().decrypt(*args)
                except InvalidTag:
                    return b"REWIND_QA_SELFTEST"
        with patch.object(qa_selftest, "AndroidBackupCrypto", BadBackend):
            report = qa_selftest.run_selftest()
        self.assertEqual(report["result"], "fail")
        self.assertEqual(report["checks"]["crypto_tamper"], "fail")
