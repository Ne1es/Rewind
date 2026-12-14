"""Controlled-capture regressions; no Android runtime or actual account data."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from plugin.src.android_capture import AndroidBoundary, Metadata, Payload, _MarkerRejected
from plugin.src.capture_adapter import CaptureAdapter
from plugin.src.qa_diagnostics import Diagnostics
from test_android_capture import FakeBoundary


class Bundle:
    def __init__(self, values, reads):
        self.values = values
        self.reads = reads

    def getString(self, key):
        return self.values.get(key)

    def getParcelableArray(self, key):
        return self.values.get(key)

    def containsKey(self, key):
        return key in self.values

    def getLong(self, key, default):
        return self.values.get(key, default)

    def getCharSequence(self, key):
        self.reads.append(key)
        return self.values.get(key)


class ControlledPayloadTests(unittest.TestCase):
    def setUp(self):
        self.boundary = AndroidBoundary.__new__(AndroidBoundary)
        self.meta = Metadata(101, 202, 303, 1000, False)
        self.reads = []

    def notification(self, body):
        item = Bundle({"time": 1000, "text": body, "sender": "synthetic sender"}, self.reads)
        return SimpleNamespace(extras=Bundle({
            "android.template": "android.app.Notification$MessagingStyle",
            "android.title": "synthetic title", "android.messages": [item],
        }, self.reads))

    def test_nonmarker_never_materializes_title_or_sender(self):
        for body in ("ordinary synthetic text", "prefix REWIND_QA_001", "rewind_qa_001"):
            with self.subTest(body=body):
                self.reads.clear()
                with self.assertRaises(_MarkerRejected) as rejection:
                    self.boundary.payload(self.notification(body), self.meta)
                self.assertEqual(rejection.exception.args, ())
                self.assertEqual(self.reads, ["text"])

    def test_marker_and_size_checked_before_title_or_sender(self):
        self.assertIsNone(self.boundary.payload(self.notification("REWIND_QA_" + "x" * 32768), self.meta))
        self.assertEqual(self.reads, ["text"])
        self.reads.clear()
        self.assertEqual(self.boundary.payload(self.notification("REWIND_QA_001"), self.meta),
                         Payload("synthetic title", "synthetic sender", "REWIND_QA_001", 1000))
        self.assertEqual(self.reads, ["text", "android.title", "sender"])


class ControlledBindingTests(unittest.TestCase):
    def setUp(self):
        self.boundary = FakeBoundary()
        self.diag = Diagnostics({}, 1)
        self.submit = Mock(return_value=True)
        self.adapter = CaptureAdapter(None, self.submit, lambda *args: tuple(args),
                                      lambda ticket, *args: ticket == tuple(args), self.diag.count)
        self.addCleanup(self.adapter.stop)

    def report(self):
        return json.loads(self.diag.report())

    def test_unbound_default_never_installs_or_reads(self):
        self.assertEqual(self.adapter.start(boundary=self.boundary), "blocked_capture_binding")
        self.assertFalse(self.boundary.hooks)
        self.assertEqual(self.boundary.payload_reads, [])
        self.assertEqual(self.report()["build"], "Rewind 1.0.0 manual QA r6")
        self.submit.assert_not_called()

    def test_preflight_exception_is_distinguished_without_details(self):
        self.boundary.compatible = Mock(side_effect=RuntimeError("PRIVATE_SENTINEL"))
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "blocked_capture_binding")
        report = self.report()
        self.assertEqual(report["counters"]["binding_preflight_exception"], 1)
        self.assertEqual(report["counters"]["binding_exception"], 1)
        self.assertFalse(self.boundary.hooks)
        self.assertNotIn("PRIVATE_SENTINEL", self.diag.report())
        self.submit.assert_not_called()

    def test_marker_rejection_is_not_verifier_exception_or_submission(self):
        self.boundary.payload = Mock(side_effect=_MarkerRejected())
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "experimental_capture_binding")
        self.boundary.event()
        # Stop waiting at a bounded timeout rather than hanging on a worker.
        import threading
        drain = threading.Thread(target=self.adapter._binding._pending.join, daemon=True)
        drain.start()
        drain.join(2)
        self.assertFalse(drain.is_alive())
        counts = self.report()["counters"]
        self.assertEqual(counts["publication_confirmed"], 1)
        self.assertEqual(counts["rejected_marker"], 1)
        self.assertEqual(counts["candidate_rejected"], 1)
        self.assertEqual(counts["candidate_submitted"], 0)
        self.assertEqual(counts["verifier_exception"], 0)
        self.submit.assert_not_called()

    def drain(self):
        import threading
        drain=threading.Thread(target=self.adapter._binding._pending.join,daemon=True)
        drain.start()
        drain.join(2)
        self.assertFalse(drain.is_alive())

    def test_scope_exit_exception_counts_rejection_without_payload(self):
        self.assertEqual(self.adapter.start(runtime_evidence=True,boundary=self.boundary),
                         "experimental_capture_binding")
        def inject():
            self.boundary.candidate=Mock(side_effect=RuntimeError("PRIVATE_EXIT"))
        self.boundary.event(after_post=inject)
        self.drain()
        counts=self.report()["counters"]
        self.assertEqual(counts["candidate_rejected"],1)
        self.assertEqual(counts["hook_exception"],1)
        self.assertEqual(counts["scope_exit_exception"],1)
        self.assertFalse(self.boundary.payload_reads)
        self.submit.assert_not_called()
        self.assertNotIn("PRIVATE_EXIT",self.diag.report())

    def test_aggregate_capture_stages_and_active_observations(self):
        from plugin.src.android_capture import ActivePost
        self.assertEqual(self.adapter.start(runtime_evidence=True,boundary=self.boundary),
                         "experimental_capture_binding")
        self.boundary.active_script=[None,ActivePost("synthetic-key",self.boundary.time,self.boundary.notification),
            ActivePost("synthetic-key",self.boundary.time+1,SimpleNamespace(token=object(),summary=False,side_channel=False))]
        self.boundary.event()
        self.drain()
        counts=self.report()["counters"]
        for hook in ("scope","formatter","holder","post"):
            self.assertEqual(counts["hook_"+hook+"_before"],1)
            self.assertEqual(counts["hook_"+hook+"_after"],1)
        for key in ("binding_started","verification_queued","verification_started","active_not_found",
                    "active_time_mismatch","active_identity_mismatch","active_match","publication_confirmed","candidate_submitted"):
            self.assertEqual(counts[key],1,key)
        self.submit.assert_called_once()
        self.adapter.stop()
        self.assertEqual(self.report()["counters"]["binding_stopped"],1)
        self.assertNotIn("synthetic-key",self.diag.report())


if __name__ == "__main__":
    unittest.main()
