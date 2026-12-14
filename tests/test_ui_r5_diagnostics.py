"""R5 regression: terminal async UI errors are visible and safely reported."""
import json
import unittest
from unittest.mock import Mock, patch

from plugin.src.qa_diagnostics import Diagnostics
from test_ui import load_screen


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        cls = load_screen()
        self.screen = screen = cls.__new__(cls)
        screen.controller = Mock()
        screen.controller.locale.return_value = "en"
        self.diag = Diagnostics({}, 0)
        screen.controller.qa_ui_stage.side_effect = getattr(self.diag, "ui_stage", lambda *a: None)
        screen.controller.qa_ui_failure.side_effect = getattr(self.diag, "ui_failure", lambda *a: None)
        screen.controller.qa_ui_insets.side_effect = getattr(self.diag, "ui_insets", lambda *a: None)
        screen.controller.account_context.return_value = ("test", ("test",), True, 1)
        screen.state = {"active": "test"}
        screen.visible_scope = screen.controller.account_context.return_value
        screen.alive = screen.visible = True
        screen.serial = 1
        screen.root = Mock()
        screen.body = Mock()
        screen.say = Mock()
        screen.shell = Mock(side_effect=RuntimeError("broken shell"))
        screen.reset_private = Mock()
        screen._discard_external_requests = Mock()
        screen._ui_recovery_page = Mock()

    def test_async_success_callback_failure_counts_and_recovers_once(self):
        screen = self.screen
        screen.request("state", {}, Mock(side_effect=TypeError("PRIVATE_SENTINEL")))
        callback = screen.controller.request.call_args.args[2]
        callback({"ok": True, "data": {}})
        report = json.loads(self.diag.report())
        self.assertEqual(report["counters"]["ui_error"], 1)
        self.assertEqual(report["ui"]["stages"]["callback"], "failed")
        self.assertEqual(report["ui"]["failures"][-1]["exception"], "TypeError")
        self.assertNotIn("PRIVATE_SENTINEL", self.diag.report())
        screen._ui_recovery_page.assert_called_once()
        screen.shell.assert_not_called()
        screen.controller.suspend.assert_called_once()
        screen.reset_private.assert_called_once()

    def test_failure_callback_exception_is_not_swallowed(self):
        screen = self.screen
        screen.request("state", {}, Mock(), Mock(side_effect=RuntimeError("PRIVATE_SENTINEL")))
        screen.controller.request.call_args.args[2]({"ok": False, "error": "storage_unavailable"})
        self.assertEqual(json.loads(self.diag.report())["counters"]["ui_error"], 1)
        screen._ui_recovery_page.assert_called_once()

    def test_stale_callback_does_not_count_or_render(self):
        screen = self.screen
        success = Mock(side_effect=TypeError("not reached"))
        screen.request("state", {}, success)
        callback = screen.controller.request.call_args.args[2]
        screen.serial += 1
        callback({"ok": True, "data": {}})
        success.assert_not_called()
        screen._ui_recovery_page.assert_not_called()
        self.assertEqual(json.loads(self.diag.report())["counters"]["ui_error"], 0)

    def test_recovery_page_has_retry_and_safe_copy_without_shell(self):
        screen=self.screen
        screen.context=object()
        screen.watch_account=Mock()
        screen.refresh=Mock()
        screen.controller.qa_report.side_effect=self.diag.report
        message,retry,copy=Mock(),Mock(),Mock()
        copy_sensitive=Mock()
        globals_=type(screen)._ui_recovery_page.__globals__
        with patch.dict(globals_,{"QA_BUILD":True,"MANUAL_QA":True,
                "TextView":Mock(side_effect=[message,retry,copy]),"OnClickListener":lambda cb:cb,
                "copy_sensitive":copy_sensitive}):
            type(screen)._ui_recovery_page(screen)
            copy_callback=copy.setOnClickListener.call_args.args[0]
            retry_callback=retry.setOnClickListener.call_args.args[0]
            copy_callback(None)
            copy_sensitive.assert_called_once_with(self.diag.report())
            retry_callback(None)
            screen.watch_account.assert_called_once()
            screen.refresh.assert_called_once()
            copy_callback(None)
            retry_callback(None)
            self.assertEqual(copy_sensitive.call_count,1)
            self.assertEqual(screen.refresh.call_count,1)
        self.assertEqual(screen.root.addView.call_count,3)
        screen.shell.assert_not_called()

    def test_failed_recovery_does_not_reenter_shell_or_double_count(self):
        screen=self.screen
        screen.java=Mock()
        screen._ui_recovery_page.side_effect=RuntimeError("PRIVATE_RECOVERY")
        screen.ui_failure("render",TypeError("PRIVATE_RENDER"))
        report=json.loads(self.diag.report())
        self.assertEqual(report["counters"]["ui_error"],1)
        self.assertEqual(report["ui"]["stages"]["recovery"],"failed")
        self.assertFalse(screen.visible)
        screen.controller.close_session.assert_called_once()
        screen.java.finishFragment.assert_called_once()
        screen.shell.assert_not_called()
        self.assertNotIn("PRIVATE_",self.diag.report())
