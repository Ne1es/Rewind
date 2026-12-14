"""Exercise SDK entry-point orchestration with fake Android/SDK modules."""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


class EntrypointTests(unittest.TestCase):
    def test_start_and_unload_for_normal_unbound_and_bound_qa(self):
        for qa,pairs in ((False,()),(True,()),(True,(("123","456"),))):
            with self.subTest(qa=qa,pairs=pairs):
                modules={}
                def fake(name,**attrs):
                    m=ModuleType(name)
                    m.__dict__.update(attrs)
                    modules[name]=m
                ctrl,adapter=Mock(),Mock()
                adapter.start.return_value="experimental_capture_binding" if qa and pairs else "blocked_capture_binding"
                fake("base_plugin",BasePlugin=type("BasePlugin",(),{}),MenuItemData=Mock(),MenuItemType=SimpleNamespace(DRAWER_MENU=1),AppEvent=Mock())
                fake("android_utils",run_on_ui_thread=Mock())
                fake("client_utils",get_last_fragment=Mock())
                fake("ui.settings",Text=Mock())
                fake("plugin.src.android_security",app_context=Mock(),open_storage=Mock())
                fake("plugin.src.android_integration",accounts=Mock(),locale=Mock(),read_uri=Mock(),write_uri=Mock())
                fake("plugin.src.rewind_backup",AndroidBackupCrypto=Mock())
                fake("plugin.src.rewind_controller",JournalController=Mock(return_value=ctrl))
                fake("plugin.src.capture_adapter",CaptureAdapter=Mock(return_value=adapter))
                fake("plugin.src.active_notifications",ActiveNotificationCapture=Mock(return_value=adapter))
                fake("plugin.src.rewind_build",QA_BUILD=qa,MANUAL_QA=False,QA_ALLOWED_PAIRS=pairs,PLUGIN_NAME="Rewind QA" if qa else "Rewind")
                spec=importlib.util.spec_from_file_location("plugin.src.rewind_main_test",Path(__file__).resolve().parents[1]/"plugin/src/main.py")
                module=importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules,modules):
                    spec.loader.exec_module(module)
                    plugin=module.RewindPlugin()
                    plugin.add_menu_item=Mock(return_value="menu")
                    plugin.remove_menu_item=Mock()
                    events=Mock()
                    events.attach_mock(ctrl,"controller")
                    events.attach_mock(adapter,"adapter")
                    plugin.on_plugin_load()
                    if not qa:
                        modules["plugin.src.active_notifications"].ActiveNotificationCapture.assert_called_once_with(
                            plugin,ctrl.submit,ctrl.capture_ticket,ctrl.capture_ticket_valid,
                            ctrl.capture_diagnostic,ctrl.active_capture_allowed)
                        modules["plugin.src.capture_adapter"].CaptureAdapter.assert_not_called()
                        ctrl.defer_product_capture.assert_called_once_with(adapter)
                        adapter.start.assert_not_called()
                        ctrl.set_capture_status.assert_not_called()
                    else:
                        modules["plugin.src.capture_adapter"].CaptureAdapter.assert_called_once_with(plugin,ctrl.submit,ctrl.capture_ticket,ctrl.capture_ticket_valid,ctrl.capture_diagnostic)
                    if qa and pairs:
                        adapter.start.assert_not_called()
                        ctrl.defer_experimental_capture.assert_called_once_with(adapter)
                        ctrl.set_capture_status.assert_called_once_with("experimental_capture_ready")
                    elif qa:
                        adapter.start.assert_called_once_with(runtime_evidence=False)
                        ctrl.defer_experimental_capture.assert_not_called()
                        ctrl.set_capture_status.assert_called_once_with(adapter.start.return_value)
                    events.reset_mock()
                    plugin.on_plugin_unload()
                    expected=["controller.set_capture_status","controller.stop"] if not qa or pairs else ["controller.set_capture_status","adapter.stop","controller.stop"]
                    self.assertEqual([x[0] for x in events.mock_calls],expected)
                    plugin.remove_menu_item.assert_called_once_with("menu")

    def test_manual_capture_requires_environment_and_isolated_pairs(self):
        from plugin.src.qa_diagnostics import Diagnostics, compatible_environment
        from test_qa_diagnostics import ENV
        import json
        for pairs,env,eligible,expected in (
                ((),ENV,("123",),"manual_unbound"),
                ((("123","456"),),dict(ENV,sdk="unknown"),("123",),"manual_environment_blocked"),
                ((("123","456"),),ENV,("123","999"),"manual_account_blocked"),
                ((("123","456"),),ENV,("123",),"experimental_capture_ready")):
            with self.subTest(expected=expected):
                modules={}
                def fake(name,**attrs):
                    m=ModuleType(name)
                    m.__dict__.update(attrs)
                    modules[name]=m
                ctrl,adapter=Mock(),Mock()
                adapter.start.return_value="experimental_capture_binding" if expected=="experimental_capture_binding" else "blocked_capture_binding"
                ctrl.qa_report.return_value="safe report"
                copy=Mock()
                fake("base_plugin",BasePlugin=type("BasePlugin",(),{}),MenuItemData=Mock(),MenuItemType=SimpleNamespace(DRAWER_MENU=1),AppEvent=Mock())
                fake("android_utils",run_on_ui_thread=Mock())
                fake("client_utils",get_last_fragment=Mock())
                fake("ui.settings",Text=Mock())
                fake("android.widget",Toast=Mock())
                fake("plugin.src.android_security",app_context=Mock(),open_storage=Mock())
                fake("plugin.src.android_integration",accounts=lambda:("123",eligible),locale=Mock(),read_uri=Mock(),write_uri=Mock(),copy_sensitive=copy)
                fake("plugin.src.rewind_backup",AndroidBackupCrypto=Mock())
                fake("plugin.src.rewind_controller",JournalController=Mock(return_value=ctrl))
                fake("plugin.src.capture_adapter",CaptureAdapter=Mock(return_value=adapter))
                fake("plugin.src.rewind_build",QA_BUILD=True,MANUAL_QA=True,QA_ALLOWED_PAIRS=pairs,PLUGIN_NAME="Rewind QA")
                fake("plugin.src.qa_diagnostics",Diagnostics=Diagnostics,runtime_environment=lambda:env,compatible_environment=compatible_environment,copy_report=copy,show_notice=Mock())
                spec=importlib.util.spec_from_file_location("plugin.src.rewind_main_manual_test",Path(__file__).resolve().parents[1]/"plugin/src/main.py")
                module=importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules,modules):
                    spec.loader.exec_module(module)
                    plugin=module.RewindPlugin()
                    plugin.add_menu_item=Mock(return_value="menu")
                    plugin.on_plugin_load()
                    if expected=="experimental_capture_ready":
                        adapter.start.assert_not_called()
                        ctrl.defer_experimental_capture.assert_called_once_with(adapter)
                    else:
                        adapter.start.assert_called_once_with(runtime_evidence=False)
                        ctrl.defer_experimental_capture.assert_not_called()
                    ctrl.set_capture_status.assert_called_once_with(expected)
                    self.assertEqual(json.loads(plugin._diagnostics.report())["states"]["initialization"],"loaded")
                    plugin.copy_qa_report()
                    copy.assert_called_once_with("safe report")
                    ctrl.qa_report.assert_called_once_with()
                    self.assertEqual(len(plugin.create_settings()),2 if pairs else 3)

    def test_manual_diagnostic_survives_import_or_constructor_failure(self):
        import json
        from plugin.src.qa_diagnostics import Diagnostics, compatible_environment
        from test_qa_diagnostics import ENV
        for failure in ("android_utils","plugin.src.android_security","plugin.src.android_integration","plugin.src.rewind_backup","plugin.src.rewind_controller","plugin.src.capture_adapter","constructor"):
            with self.subTest(failure=failure):
                modules={}
                def fake(name,**attrs):
                    m=ModuleType(name)
                    m.__dict__.update(attrs)
                    modules[name]=m
                copy,notice=Mock(),Mock()
                constructor=Mock(side_effect=RuntimeError("PRIVATE_TEST_VALUE"))
                adapter=Mock()
                fake("base_plugin",BasePlugin=type("BasePlugin",(),{}),MenuItemData=Mock(),MenuItemType=SimpleNamespace(DRAWER_MENU=1),AppEvent=Mock())
                fake("ui.settings",Text=Mock())
                fake("android_utils",run_on_ui_thread=Mock())
                fake("plugin.src.android_security",open_storage=Mock())
                fake("plugin.src.android_integration",accounts=Mock(),locale=Mock(),read_uri=Mock(),write_uri=Mock())
                fake("plugin.src.rewind_backup",AndroidBackupCrypto=Mock())
                fake("plugin.src.rewind_controller",JournalController=constructor)
                fake("plugin.src.capture_adapter",CaptureAdapter=adapter)
                fake("plugin.src.rewind_build",QA_BUILD=True,MANUAL_QA=True,QA_ALLOWED_PAIRS=(),PLUGIN_NAME="Rewind QA")
                fake("plugin.src.qa_diagnostics",Diagnostics=Diagnostics,runtime_environment=lambda:ENV,compatible_environment=compatible_environment,copy_report=copy,show_notice=notice)
                if failure!="constructor":
                    modules[failure]=None
                spec=importlib.util.spec_from_file_location("plugin.src.rewind_failed_start",Path(__file__).resolve().parents[1]/"plugin/src/main.py")
                module=importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules,modules):
                    spec.loader.exec_module(module)
                    plugin=module.RewindPlugin()
                    plugin.add_menu_item=Mock()
                    plugin.on_plugin_load()
                    self.assertIsNone(plugin._controller)
                    adapter.assert_not_called()
                    plugin.add_menu_item.assert_not_called()
                    self.assertEqual(len(plugin.create_settings()),3)
                    plugin.open_screen()
                    plugin.copy_qa_report()
                    payload=copy.call_args.args[0]
                    report=json.loads(payload)
                    self.assertNotIn("PRIVATE_TEST_VALUE",payload)
                    self.assertEqual(report["states"]["initialization"],"failed")
                    self.assertEqual(report["states"]["storage"],"not_started")
                    self.assertEqual(report["states"]["recording"],"off")
                    self.assertEqual(report["states"]["capture"],"stopped")
                    code="startup_controller_error" if failure=="constructor" else "startup_import_error"
                    self.assertEqual(report["counters"][code],1)
                    self.assertEqual(report["configured_pair_count"],0)
                    self.assertEqual(notice.call_count,2)
                    plugin.on_plugin_unload()

    def test_manual_report_snapshot_and_copy_failures_are_sanitized(self):
        import json
        from plugin.src.qa_diagnostics import Diagnostics
        from test_qa_diagnostics import ENV
        def fake(name,**attrs):
            m=ModuleType(name)
            m.__dict__.update(attrs)
            return m
        copy,notice=Mock(),Mock()
        modules={"base_plugin":fake("base_plugin",BasePlugin=type("BasePlugin",(),{}),MenuItemData=Mock(),MenuItemType=Mock(),AppEvent=Mock()),
                 "ui.settings":fake("ui.settings",Text=Mock()),
                 "plugin.src.rewind_build":fake("plugin.src.rewind_build",QA_BUILD=True,MANUAL_QA=True,QA_ALLOWED_PAIRS=(),PLUGIN_NAME="Rewind QA"),
                 "plugin.src.qa_diagnostics":fake("plugin.src.qa_diagnostics",copy_report=copy,show_notice=notice)}
        spec=importlib.util.spec_from_file_location("plugin.src.rewind_copy_failure",Path(__file__).resolve().parents[1]/"plugin/src/main.py")
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,modules):
            spec.loader.exec_module(module)
            plugin=module.RewindPlugin()
            plugin._diagnostics=Diagnostics(ENV,0)
            plugin._controller=Mock()
            plugin._controller.qa_report.side_effect=RuntimeError("PRIVATE_SNAPSHOT")
            plugin._diagnostics.state("recording","on")
            plugin._diagnostics.state("account_scope","test_only")
            plugin.copy_qa_report()
            report=json.loads(copy.call_args.args[0])
            self.assertNotIn("PRIVATE_SNAPSHOT",copy.call_args.args[0])
            # Empty allowlist archives have no real capture module, so off
            # remains known even when refreshing the live snapshot fails.
            self.assertEqual(report["states"]["recording"],"off")
            self.assertEqual(report["states"]["account_scope"],"unknown")
            self.assertEqual(report["counters"]["report_snapshot_error"],1)
            copy.side_effect=RuntimeError("PRIVATE_CLIPBOARD")
            plugin.copy_qa_report()
            self.assertIn("copy failed",notice.call_args.args[0])
            report=json.loads(plugin._diagnostics.report())
            self.assertEqual(report["counters"]["report_copy_error"],1)
            self.assertNotIn("PRIVATE_CLIPBOARD",plugin._diagnostics.report())
            copy.side_effect=None
            with patch.object(module,"QA_ALLOWED_PAIRS",(("1","2"),)):
                plugin._diagnostics=Diagnostics(ENV,1)
                plugin._diagnostics.state("recording","on")
                plugin.copy_qa_report()
                self.assertEqual(json.loads(copy.call_args.args[0])["states"]["recording"],"unknown")
