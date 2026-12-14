"""Ordinary diagnostic reports contain only local, allowlisted facts."""
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from plugin.src import android_integration as integration


class ProductDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.sdk=ModuleType("_sdk_version")
        self.sdk.__version__="1.5.0"
        self.context=Mock()
        self.context.getPackageName.return_value="com.exteragram.messenger"
        self.info=SimpleNamespace(versionName="13.3.1")
        self.context.getPackageManager.return_value.getPackageInfo.return_value=self.info
        self.state={"capture_status":"blocked_capture_binding","capture_available":False,
                    "policy":{"recording":False,"accounts":["PRIVATE_ACCOUNT"]},
                    "count":2,"size_bytes":4096,"last_saved_ms":None,
                    "diagnostics":{"saved":1,"errors":0,"PRIVATE_COUNTER":"PRIVATE_TEXT"},
                    "active":"PRIVATE_ACCOUNT","text":"PRIVATE_TEXT"}

    def report(self):
        with patch.dict(sys.modules,{"_sdk_version":self.sdk}),patch.object(
                integration,"app_context",return_value=self.context):
            return integration.product_diagnostics(self.state)

    def test_runtime_versions_are_distinct_from_targets_and_recording_is_explicit(self):
        report=self.report()
        self.assertEqual(report["client"],"13.3.1")
        self.assertEqual(report["sdk"],"1.5.0")
        self.assertEqual(report["target_client"],"13.2.2")
        self.assertEqual(report["target_sdk"],"1.4.6.5")
        self.assertEqual(report["version"],"1.0.0")
        self.assertIs(report["recording"],False)
        self.assertEqual(report["capture"],"blocked_capture_binding")
        self.assertEqual(report["records"],2)
        self.assertEqual(report["bytes"],4096)
        self.assertIsNone(report["last_saved_ms"])
        self.assertEqual(report["counters"]["saved"],1)
        self.assertEqual(report["counters"]["errors"],0)
        self.assertNotIn("PRIVATE",repr(report))
        self.context.getPackageManager.return_value.getPackageInfo.assert_called_once_with(
            "com.exteragram.messenger",0)

    def test_unavailable_runtime_is_not_reported_as_target(self):
        self.context.getPackageManager.side_effect=RuntimeError("PRIVATE_EXCEPTION")
        del self.sdk.__version__
        report=self.report()
        self.assertEqual((report["client"],report["sdk"]),("unknown","unknown"))
        self.assertNotIn("PRIVATE",repr(report))
        self.assertEqual(report["target_client"],"13.2.2")

    def test_malformed_fields_are_rejected_without_serializing_values(self):
        self.info.versionName="13.3.1 PRIVATE_TEXT"
        self.sdk.__version__="PRIVATE_SDK"
        self.state.update(capture_status="PRIVATE_CAPTURE",count=True,size_bytes=-1,
                          last_saved_ms="PRIVATE_TIME",policy={"recording":1},
                          diagnostics={"saved":-1,"errors":True,"queue_full":2**80})
        report=self.report()
        self.assertEqual((report["client"],report["sdk"]),("unknown","unknown"))
        self.assertEqual(report["capture"],"unknown")
        self.assertEqual(report["recording"],"unknown")
        self.assertIsNone(report["records"])
        self.assertIsNone(report["bytes"])
        self.assertIsNone(report["last_saved_ms"])
        self.assertNotIn("PRIVATE",repr(report))
        self.assertEqual(report["counters"],{})

    def test_recording_is_false_when_availability_is_blocked(self):
        self.state["policy"]["recording"]=True
        self.assertIs(self.report()["recording"],False)
        self.state["capture_available"]=True
        self.state["capture_status"]="verified"
        self.assertIs(self.report()["recording"],True)
