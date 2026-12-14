import json
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from plugin.src.qa_diagnostics import Diagnostics, compatible_environment, copy_report


ENV=dict(client="13.2.2",client_code=73039,sdk="1.4.6.5",android="15",api=35,
         abi="arm64-v8a",package_match=True,signer_match=True,process_64bit=True,machine_arm64=True)


class DiagnosticsTests(unittest.TestCase):
    def test_only_allowlisted_fields_and_values(self):
        secret="REWIND_QA_PRIVATE_123456"
        diag=Diagnostics(dict(ENV,client=secret,android=secret,abi=secret,extra=secret),2)
        diag.count(secret)
        diag.count("saved")
        diag.state("storage",secret)
        diag.state(secret,"ready")
        diag.measure(secret,1)
        diag.measure("query_ms",float("nan"))
        diag.measure("query_ms",float("inf"))
        diag.measure("query_ms",-1)
        diag.measure("query_ms",secret)
        report=diag.report()
        self.assertNotIn(secret,report)
        parsed=json.loads(report)
        self.assertEqual(parsed["runtime"]["client"],"unknown")
        self.assertEqual(parsed["states"]["storage"],"starting")
        self.assertEqual(parsed["performance_last_128"]["query_ms"],{"samples":0})
        self.assertEqual(parsed["counters"]["saved"],1)
        self.assertFalse(parsed["environment_matches"])

    def test_bounded_recent_samples_and_exact_environment_gate(self):
        self.assertTrue(compatible_environment(ENV))
        for change in (dict(api=29),dict(abi="x86_64"),dict(process_64bit=False),
                       dict(machine_arm64=False),dict(sdk="unknown"),dict(signer_match=False),
                       dict(client_code=73040),dict(package_match=False)):
            self.assertFalse(compatible_environment(dict(ENV,**change)))
        diag=Diagnostics(ENV,1)
        for n in range(200):
            diag.measure("query_ms",n)
        metric=json.loads(diag.report())["performance_last_128"]["query_ms"]
        self.assertEqual(metric,{"samples":128,"median_ms":135.5,"p95_ms":193,"max_ms":199})

    def test_clipboard_fallback_does_not_import_journal_dependencies(self):
        modules={name:None for name in ("plugin.src.android_security","plugin.src.android_integration","plugin.src.rewind_core","plugin.src.rewind_backup","plugin.src.rewind_controller")}
        def fake(name,**attrs):
            module=ModuleType(name)
            module.__dict__.update(attrs)
            modules[name]=module
        clip,extras,context=Mock(),Mock(),Mock()
        factory=Mock(return_value=clip)
        fake("org.telegram.messenger",ApplicationLoader=SimpleNamespace(applicationContext=context))
        fake("android.content",Context=SimpleNamespace(CLIPBOARD_SERVICE="clipboard"),ClipData=SimpleNamespace(newPlainText=factory))
        fake("android.os",PersistableBundle=Mock(return_value=extras))
        content=Diagnostics(ENV,0).report()
        with patch.dict(sys.modules,modules):
            copy_report(content)
        factory.assert_called_once_with("Rewind QA",content)
        extras.putBoolean.assert_called_once_with("android.content.extra.IS_SENSITIVE",True)
        clip.getDescription.return_value.setExtras.assert_called_once_with(extras)
        context.getSystemService.assert_called_once_with("clipboard")
        context.getSystemService.return_value.setPrimaryClip.assert_called_once_with(clip)

    def test_ui_events_and_failures_are_bounded_and_allowlisted(self):
        diag=Diagnostics(ENV,0)
        secret="PRIVATE_TEST_SENTINEL"
        unknown=type(secret,(RuntimeError,),{})
        diag.ui_stage(secret,"failed",unknown(secret))
        diag.ui_stage("shell",secret,unknown(secret))
        for _ in range(80):
            diag.ui_stage("shell","started")
            diag.ui_stage("tabs","failed",unknown(secret))
        diag.ui_stage("tabs","skipped",ValueError(secret))
        diag.ui_failure("callback",TypeError(secret))
        diag.ui_insets("applied",24,4097)
        diag.ui_insets(secret,1,1)
        report=json.loads(diag.report())
        ui=report["ui"]
        self.assertNotIn(secret,diag.report())
        self.assertEqual(len(ui["events"]),32)
        self.assertEqual(len(ui["failures"]),16)
        self.assertEqual(ui["stages"]["tabs"],"skipped")
        self.assertEqual(ui["failures"][-3]["exception"],"unknown")
        self.assertEqual(ui["failures"][-1],dict(stage="callback",terminal=True,exception="TypeError",source="unknown",function="unknown",line=None))
        self.assertEqual(ui["insets"],dict(status="applied",top=24,bottom=None))
        self.assertEqual(report["counters"]["ui_error"],1)

    def test_controller_catch_records_only_known_source_frame(self):
        from plugin.src.rewind_controller import JournalController
        diag=Diagnostics(ENV,0)
        controller=JournalController.__new__(JournalController)
        controller._qa_diagnostics=diag
        controller._refresh_accounts=Mock()
        controller._valid=Mock(return_value=True)
        controller._dispatch=lambda callback:callback()
        def external_callback(_):
            raise TypeError("PRIVATE_EXTERNAL_DATA")
        controller._deliver(external_callback,None,{})
        report=json.loads(diag.report())
        error=report["ui"]["failures"][-1]
        self.assertEqual((error["source"],error["function"],error["exception"]),("rewind_controller","guarded","TypeError"))
        self.assertIsInstance(error["line"],int)
        self.assertGreater(error["line"],0)
        self.assertNotIn("PRIVATE_EXTERNAL_DATA",diag.report())
        self.assertNotIn("external_callback",diag.report())
        self.assertEqual(report["counters"]["ui_error"],1)
