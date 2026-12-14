"""Host-side UI interaction checks; Java widgets and SDK are mocked, not validated."""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from plugin.src.rewind_core import Policy


def load_screen():
    packages = {
        "android.content": ("Intent",),
        "android.app": ("Activity",),
        "android.graphics.drawable": ("GradientDrawable",),
        "android.view": ("Gravity",),
        "android.widget": ("LinearLayout", "TextView", "EditText", "ScrollView", "Toast"),
        "android.text": ("InputType",),
        "android_utils": ("OnClickListener", "OnLongClickListener", "run_on_ui_thread"),
        "extera_utils.classes": ("Base", "java_subclass", "joverride", "joverload"),
        "org.telegram.ui.ActionBar": ("BaseFragment", "Theme"),
    }
    modules = {}
    for name, attrs in packages.items():
        module = modules[name] = ModuleType(name)
        for attr in attrs:
            setattr(module, attr, object)
    proxy = modules["extera_utils.classes"]
    proxy.java_subclass = proxy.joverride = proxy.joverload = lambda *a, **kw: lambda obj: obj
    spec = importlib.util.spec_from_file_location(
        "plugin.src.rewind_ui_host", Path(__file__).resolve().parents[1] / "plugin/src/rewind_ui.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module.RewindScreen


class ScreenTests(unittest.TestCase):
    def setUp(self):
        screen_class = load_screen()
        self.screen = screen_class.__new__(screen_class)
        self.screen.controller = Mock()
        self.screen.controller.locale.return_value = "en"
        self.screen.state = {
            "active": "a", "eligible": ["a", "b", "c"],
            "policy": Policy().to_dict(), "capture_status": "blocked_capture_binding",
            "options": {"hide_text": False, "lock_enabled": True},
        }
        self.screen.patch = Mock()
        self.screen.refresh = Mock()
        self.screen.text = Mock()
        self.screen.button = Mock()
        self.screen.confirm = Mock()
        self.screen.request = Mock()
        self.screen.body = object()
        self.screen.consent_dismissed = False
        self.screen.backup_inflight = False
        self.screen.backup_attempt = None
        self.screen.pending_document = None
        self.screen.subpage = None

    def test_recording_requires_explicit_consent_and_verified_capture(self):
        screen = self.screen
        screen.set_recording(True)
        screen.patch.assert_not_called()
        screen.set_consent(True)
        screen.patch.assert_called_once_with({"consent": True, "recording": False, "accounts": ["a"]})
        screen.patch.reset_mock()
        screen.state["policy"].update(consent=True, accounts=["a"])
        screen.set_recording(True)
        screen.patch.assert_not_called()
        screen.state["capture_status"] = "verified"
        screen.set_recording(True)
        screen.patch.assert_called_once_with({"recording": True})
        screen.patch.reset_mock()
        screen.state["capture_status"] = "blocked_capture_binding"
        screen.set_recording(False)
        screen.patch.assert_called_once_with({"recording": False})

    def test_manual_diagnostics_page_and_copy_use_only_report(self):
        from plugin.src.qa_diagnostics import Diagnostics
        screen=self.screen
        screen.shell=Mock()
        screen.say=Mock()
        content=Diagnostics({},0).report()
        screen.controller.qa_report.return_value=content
        namespace=screen.qa_diagnostics_page.__func__.__globals__
        copied=Mock()
        with patch.dict(namespace,{"QA_BUILD":True,"MANUAL_QA":True,"copy_sensitive":copied}):
            screen.qa_diagnostics_page()
            self.assertEqual(screen.subpage,"qa_diagnostics")
            copy=next(call.args[2] for call in screen.button.call_args_list if call.args[1]=="Copy report")
            copy()
            copied.assert_called_once_with(content)
            texts="\n".join(str(call.args[1]) for call in screen.text.call_args_list)
            self.assertIn("Plugin SDK: unknown",texts)
            self.assertIn("Candidates: 0",texts)
            self.assertNotIn("'active'",texts)

    def test_manual_account_label_marks_current_without_changing_scope(self):
        screen=self.screen
        namespace=screen.account_label.__func__.__globals__
        with patch.dict(namespace,{"QA_BUILD":True,"MANUAL_QA":True}):
            self.assertEqual(screen.account_label("a"),"Account 1 (current)")
            self.assertEqual(screen.account_label("b"),"Account 2")
        self.assertEqual(screen.account_label("a"),"Account 1 (current)")

    def test_first_entry_consent_can_be_declined_without_enabling_capture(self):
        screen = self.screen
        screen.consent_panel()
        buttons = screen.button.call_args_list
        self.assertEqual(len(buttons), 2)
        buttons[1].args[2]()
        self.assertTrue(screen.consent_dismissed)
        screen.patch.assert_not_called()
        screen.refresh.assert_called_once()
        screen.button.reset_mock()
        screen.consent_panel()
        screen.button.assert_not_called()

    def test_clear_uses_same_explicit_scope_and_predicate_for_preview_and_commit(self):
        screen = self.screen
        params = {"all_accounts": True, "account": "b", "before_ms": 123, "category": "service"}
        screen.clear_action(params, "Account b")
        op, query, callback = screen.request.call_args.args
        self.assertEqual(op, "query")
        self.assertEqual(query, {"all_accounts": True, "account": "b", "end_ms": 123,
                                 "category": "service", "limit": 1})
        callback({"total": 7})
        message, action = screen.confirm.call_args.args
        self.assertIn("7", message)
        self.assertIn("Account b", message)
        action()
        self.assertEqual(screen.request.call_args.args[:2], ("clear", dict(params, confirmed=True)))

    def test_request_refuses_stale_scope_even_if_current_account_did_not_change(self):
        screen = self.screen
        screen.visible_scope = ("a", ("a", "b", "c"), True, 1)
        screen.controller.account.return_value = "a"
        screen.controller.account_context.return_value = ("a", ("a", "c"), True, 2)
        screen.reset_private = Mock()
        screen.serial = 1
        type(screen).request(screen, "clear", {"all_accounts": True, "confirmed": True}, Mock())
        screen.reset_private.assert_called_once()
        screen.refresh.assert_called_once()
        screen.controller.request.assert_not_called()

    def test_open_no_account_screen_refreshes_both_knownness_transitions(self):
        for initial in (False, True):
            with self.subTest(initial=initial):
                screen=self.screen
                screen.visible=True
                screen.alive=True
                screen.watch_generation=0
                screen.root=Mock()
                screen.shell=Mock()
                screen.reset_private=Mock()
                screen.refresh.reset_mock()
                screen.button.reset_mock()
                screen.controller.account_context.return_value=(None,(),initial,1)
                screen.render({"account_available":False,"account_state_known":initial,
                               "account_revision":1,"local_cleanup_available":initial})
                self.assertEqual(screen.button.call_count,int(initial))
                queued=[]
                with patch.dict(type(screen).watch_account.__globals__,
                                {"run_on_ui_thread":lambda callback,delay:queued.append(callback)}):
                    screen.watch_account()
                    screen.controller.account_context.return_value=(None,(),not initial,2)
                    queued.pop(0)()
                    screen.refresh.assert_called_once()
                    screen.reset_private.assert_called()
                screen.button.reset_mock()
                screen.render({"account_available":False,"account_state_known":not initial,
                               "account_revision":2,"local_cleanup_available":not initial})
                self.assertEqual(screen.button.call_count,int(not initial))

    def test_stale_empty_state_cannot_render_cleanup_after_provider_failure(self):
        screen=self.screen
        screen.shell=Mock()
        screen.controller.account_context.return_value=(None,(),False,3)
        screen.reset_private=Mock()
        screen.refresh.reset_mock()
        screen.render({"account_available":False,"account_state_known":True,
                       "account_revision":2,"local_cleanup_available":True})
        screen.reset_private.assert_called_once()
        screen.refresh.assert_called_once()
        screen.button.assert_not_called()

    def test_product_restricted_screen_has_no_recording_controls(self):
        for known in (True,False):
            with self.subTest(account_state_known=known):
                screen=self.screen
                screen.alive=screen.visible=True
                screen.serial=1
                screen.shell=Mock()
                screen.controller.account_context.return_value=(None,(),known,1)
                screen.button.reset_mock()
                screen.controller.request.reset_mock()
                screen.render({"product_capture":True,"account_available":False,
                    "account_state_known":known,"account_revision":1,
                    "capture_status":"active_capture_running",
                    "capture_control":{"recording":True,"pending":False}})
                buttons={c.args[1]:c for c in screen.button.call_args_list}
                self.assertEqual(set(buttons),{"Retry"})
                screen.controller.request.assert_not_called()

    def test_account_independent_button_still_checks_attachment_and_serial(self):
        screen=self.screen
        screen.alive=screen.visible=True
        screen.serial=1
        screen.visible_scope=(None,(),False,1)
        screen.controller.account_context.return_value=("b",("b",),True,2)
        view=Mock()
        view.isAttachedToWindow.return_value=True
        stop,ordinary=Mock(),Mock()
        revoke=screen.guarded_action(view,stop,account_independent=True)
        self.assertFalse(screen.guarded_action(view,ordinary)())
        self.assertTrue(revoke())
        stop.assert_called_once()
        view.isAttachedToWindow.return_value=False
        self.assertFalse(revoke())
        view.isAttachedToWindow.return_value=True
        screen.serial+=1
        self.assertFalse(revoke())
        stop.assert_called_once()
        ordinary.assert_not_called()

    def test_picker_refuses_stale_displayed_account_before_launch(self):
        screen=self.screen
        screen.alive=screen.visible=True
        screen.auth_token=screen.pending_picker=None
        screen.visible_scope=("a",("a","b"),True,1)
        screen.state["account_revision"]=1
        screen.controller.account_context.return_value=("b",("a","b"),True,2)
        screen.reset_private=Mock()
        screen.java=Mock()
        screen.pick(True)
        screen.java.startActivityForResult.assert_not_called()
        screen.refresh.assert_called_once()

    def test_backup_cancel_and_back_cancel_controller_work(self):
        screen=self.screen
        screen.pending_document=("export","content://test",())
        screen.subpage="backup"
        screen.selected=set()
        screen.backup_inflight=True
        screen.cancel_backup()
        screen.controller.cancel_ui_operations.assert_called_once()
        self.assertFalse(screen.backup_inflight)
        self.assertIsNone(screen.pending_document)

    def test_capture_notice_reports_protected_capacity_and_overflow(self):
        screen=self.screen
        screen.state["protected_capacity"]=True
        screen.state["diagnostics"]={"verifier_queue_full":2}
        screen.capture_notice()
        messages=[args.args[1] for args in screen.text.call_args_list]
        self.assertTrue(any("Protected favorites" in s for s in messages))
        self.assertTrue(any("verification queue was full" in s for s in messages))

    def test_backup_error_retry_theme_and_stale_completion(self):
        screen=self.screen
        screen.alive=screen.visible=True
        screen.root=Mock()
        screen.shell=Mock()
        screen.error=Mock()
        screen.say=Mock()
        screen.field=Mock()
        screen.field.return_value.getText.return_value="password123"
        screen.selected=set()
        screen.serial=7
        context=("a",("a","b","c"),True,1)
        screen.visible_scope=context
        screen.controller.account_context.return_value=context
        screen.pending_document=(29112,"content://test",context)
        screen.password_page()
        screen.button.call_args_list[-2].args[2]()
        self.assertTrue(screen.backup_inflight)
        first=screen.request.call_args.args
        self.assertEqual(first[0],"backup_import")
        self.assertEqual(first[1]["uri"],"content://test")
        screen.field.return_value.setText.assert_called_once_with("")
        self.assertFalse(screen.button.call_args_list[-2].kwargs["enabled"])
        type(screen).refresh(screen)
        self.assertEqual(screen.serial,7)
        self.assertEqual(screen.button.call_args.args[1],"Cancel")
        self.assertEqual(screen.request.call_count,1)
        first[3]("wrong_password")
        screen.error.assert_called_once_with("wrong_password")
        self.assertFalse(screen.backup_inflight)
        screen.button.call_args_list[-2].args[2]()
        second=screen.request.call_args.args
        self.assertEqual(second[1]["uri"],"content://test")
        first[2]({})
        self.assertTrue(screen.backup_inflight)
        second[3]("queue_full")
        self.assertFalse(screen.backup_inflight)
        screen.button.call_args_list[-2].args[2]()
        third=screen.request.call_args.args
        screen.button.call_args.args[2]()
        self.assertFalse(screen.backup_inflight)
        self.assertIsNone(screen.pending_document)
        third[2]({})
        screen.say.assert_not_called()
        screen.controller.cancel_ui_operations.assert_called_once()

    def test_backup_error_callback_is_routed_by_request(self):
        screen=self.screen
        screen.alive=screen.visible=True
        screen.serial=1
        context=("a",("a","b","c"),True,1)
        screen.visible_scope=context
        screen.controller.account_context.return_value=context
        success,failure=Mock(),Mock()
        type(screen).request(screen,"backup_import",{},success,failure)
        callback=screen.controller.request.call_args.args[2]
        callback({"ok":False,"error":"queue_full"})
        failure.assert_called_once_with("queue_full")
        success.assert_not_called()
        screen.serial+=1
        callback({"ok":False,"error":"wrong_password"})
        self.assertEqual(failure.call_count,1)

    def test_credential_request_has_distinct_identity_and_cancels_failed_launch(self):
        screen=self.screen
        screen.alive=screen.visible=True
        screen.auth_token=screen.pending_picker=screen.auth_request_code=None
        screen.next_activity_code=29110
        screen.visible_scope=("a",("a","b"),True,1)
        screen.state["account_revision"]=1
        screen.controller.account_context.return_value=screen.visible_scope
        screen.controller.begin_auth.side_effect=["first","second","third"]
        screen.java=Mock()
        screen.say=Mock()
        globals_=type(screen).authenticate.__globals__
        with patch.dict(globals_,{"credential_intent":Mock(return_value=object())}):
            screen.authenticate(False)
            first=screen.auth_request_code
            screen.authenticate(True)
            self.assertEqual(screen.java.startActivityForResult.call_count,1)
            screen.auth_token=None
            screen.authenticate(True)
            second=screen.auth_request_code
            self.assertNotEqual(first,second)
            screen.onActivityResultFragment(first,0,None)
            screen.controller.complete_auth.assert_not_called()
            self.assertEqual(screen.auth_token,"second")
            screen.auth_token=None
            screen.java.startActivityForResult.side_effect=RuntimeError("launch failed")
            screen.authenticate(False)
            screen.controller.cancel_auth.assert_called_once_with("third")
            self.assertIsNone(screen.auth_token)

    def test_empty_history_favorites_and_filtered_results_have_distinct_states(self):
        screen = self.screen
        screen.row = Mock()
        screen.offset = screen.scroll_y = 0
        for tab, filters, expected in (
            (0, {}, "History is empty"),
            (1, {}, "No favorites yet"),
            (0, {"search": "abc"}, "No matching records"),
            (0, {"viewed": False}, "No matching records"),
        ):
            screen.tab, screen.filters = tab, filters
            screen.render_rows({"rows": [], "total": 0})
            self.assertEqual(screen.text.call_args.args[1], expected)

    def test_reset_restores_policy_defaults_without_disabling_authentication(self):
        screen = self.screen
        screen.reset_settings()
        message, action = screen.confirm.call_args.args
        self.assertIn("retention", message)
        self.assertIn("remove", message)
        action()
        values = screen.patch.call_args.args[0]
        self.assertEqual(values, dict(Policy().to_dict(), hide_text=False))
        self.assertNotIn("lock_enabled", values)

    def test_message_action_uses_reauthorized_route_and_no_implicit_chat_fallback(self):
        screen = self.screen
        screen.filters = {"all_accounts": True, "account": "b"}
        screen.java = Mock()
        screen.say = Mock()
        route = Mock(return_value=False)
        row = {"id": "local-entry", "message": "stale-ui-value"}
        resolved = {"account": "b", "dialog": "123", "message": "789", "category": "personal"}
        with patch.dict(type(screen).open_chat.__globals__, {"navigate": route}):
            screen.open_chat(row, message=True)
            op, params, callback = screen.request.call_args.args
            self.assertEqual(op, "navigate")
            self.assertEqual(params, {"all_accounts": True, "account": "b", "id": "local-entry"})
            callback(resolved)
            route.assert_called_once_with(screen.java, resolved, message=True)
            self.assertIn("open the chat separately", screen.say.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
