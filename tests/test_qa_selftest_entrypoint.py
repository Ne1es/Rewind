"""Manager self-test action and lifetime; no live Android data."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


class SelfTestEntrypointTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        from plugin.src.qa_diagnostics import Diagnostics, compatible_environment
        from test_qa_diagnostics import ENV
        self.copy = Mock()
        self.notice = Mock()
        self.pending = []
        self.work = []
        self.controller = Mock()
        self.controller.qa_report.side_effect = lambda: self.plugin._diagnostics.report()
        self.adapter = Mock()
        self.adapter.start.return_value = "blocked_capture_binding"
        def fake(name, **attrs):
            module = ModuleType(name)
            module.__dict__.update(attrs)
            return module
        modules = {
            "base_plugin": fake("base_plugin", BasePlugin=type("BasePlugin", (), {}),
                MenuItemData=Mock(), MenuItemType=SimpleNamespace(DRAWER_MENU=1), AppEvent=Mock()),
            "ui.settings": fake("ui.settings", Text=Mock()),
            "android_utils": fake("android_utils", run_on_ui_thread=self.pending.append),
            "plugin.src.android_security": fake("plugin.src.android_security", open_storage=Mock()),
            "plugin.src.android_integration": fake("plugin.src.android_integration",
                accounts=Mock(), locale=Mock(), read_uri=Mock(), write_uri=Mock()),
            "plugin.src.rewind_backup": fake("plugin.src.rewind_backup", AndroidBackupCrypto=Mock()),
            "plugin.src.rewind_controller": fake("plugin.src.rewind_controller", JournalController=Mock(return_value=self.controller)),
            "plugin.src.capture_adapter": fake("plugin.src.capture_adapter", CaptureAdapter=Mock(return_value=self.adapter)),
            "plugin.src.rewind_build": fake("plugin.src.rewind_build", QA_BUILD=True,
                MANUAL_QA=True, QA_ALLOWED_PAIRS=(), PLUGIN_NAME="Rewind QA"),
            "plugin.src.qa_diagnostics": fake("plugin.src.qa_diagnostics", Diagnostics=Diagnostics,
                compatible_environment=compatible_environment, runtime_environment=lambda:ENV,
                copy_report=self.copy, show_notice=self.notice),
        }
        self.synthetic = {"schema": 1, "evidence": "synthetic_route_policy_repository_not_native_capture",
                          "live_capture": False, "result": "pass", "checks": {"memory_only": "pass"}}
        self.run = Mock(return_value=self.synthetic)
        modules["plugin.src.qa_selftest"] = fake("plugin.src.qa_selftest", run_selftest=self.run)
        patch.dict(sys.modules, modules).start()
        spec = importlib.util.spec_from_file_location("plugin.src.qa_main_test",
            Path(__file__).resolve().parents[1] / "plugin/src/main.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.plugin = self.module.RewindPlugin()
        self.plugin.add_menu_item = Mock(return_value="menu")
        self.plugin.remove_menu_item = Mock()
        self.plugin.on_plugin_load()
        def thread(*, target, **kwargs):
            return SimpleNamespace(start=lambda: self.work.append(target))
        patch.object(self.module.threading, "Thread", side_effect=thread).start()

    def test_explicit_only_one_job_combined_report(self):
        self.assertEqual(len(self.plugin.create_settings()), 3)
        self.run.assert_not_called()
        self.copy.assert_not_called()
        self.adapter.start.assert_called_once_with(runtime_evidence=False)
        self.plugin.run_qa_selftest()
        self.plugin.run_qa_selftest()
        self.assertEqual(len(self.work), 1)
        self.work.pop()()
        self.run.assert_called_once_with()
        self.copy.assert_not_called()
        self.pending.pop()()
        report = json.loads(self.copy.call_args.args[0])
        self.assertEqual(report["synthetic_selftest"], self.synthetic)
        self.assertEqual(report["configured_pair_count"], 0)
        self.assertFalse(report["release"])
        self.controller.qa_report.assert_not_called()
        self.assertEqual(report["diagnostic_snapshot"], "cached_session_no_account_refresh")
        self.assertEqual(report["states"]["recording"], "off")
        self.plugin.run_qa_selftest()
        self.assertEqual(len(self.work), 1)

    def test_old_queued_result_cannot_copy_after_unload_reload(self):
        self.plugin.run_qa_selftest()
        self.work.pop()()
        self.plugin.on_plugin_unload()
        self.plugin.on_plugin_load()
        self.pending.pop()()
        self.copy.assert_not_called()
        self.plugin.run_qa_selftest()
        self.work.pop()()
        self.pending.pop()()
        self.copy.assert_called_once()

    def test_worker_failure_is_fixed_and_sanitized(self):
        self.run.side_effect = RuntimeError("PRIVATE_WORKER_EXCEPTION")
        self.plugin.run_qa_selftest()
        self.work.pop()()
        self.pending.pop()()
        content = self.copy.call_args.args[0]
        self.assertNotIn("PRIVATE_WORKER_EXCEPTION", content)
        self.assertEqual(json.loads(content)["synthetic_selftest"]["result"], "fail")

    def test_not_available_for_bound_or_after_unload(self):
        with patch.object(self.module, "QA_ALLOWED_PAIRS", (("1", "2"),)):
            self.assertEqual(len(self.plugin.create_settings()), 2)
            self.plugin.run_qa_selftest()
        self.plugin._dispatch = None
        self.plugin.on_plugin_unload()
        self.plugin.run_qa_selftest()
        self.assertEqual(self.work, [])
        self.copy.assert_not_called()

    def test_missing_dispatch_copies_explicit_not_run(self):
        self.plugin._dispatch = None
        self.plugin.run_qa_selftest()
        report = json.loads(self.copy.call_args.args[0])
        self.assertEqual(report["synthetic_selftest"]["result"], "not_run")
        self.assertEqual(report["states"]["recording"], "off")
        self.run.assert_not_called()
        self.controller.qa_report.assert_not_called()

    def test_dispatch_failure_releases_job(self):
        self.plugin._dispatch = Mock(side_effect=RuntimeError("dispatch failed"))
        self.plugin.run_qa_selftest()
        self.work.pop()()
        self.assertIsNone(self.plugin._selftest_token)
        self.copy.assert_not_called()
        self.plugin._dispatch = self.pending.append
        self.plugin.run_qa_selftest()
        self.assertEqual(len(self.work), 1)
