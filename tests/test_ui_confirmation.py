"""Confirmation callbacks must not outlive the displayed account/session."""
import sys
import unittest
from types import ModuleType
from unittest.mock import Mock, patch

from test_ui import load_screen


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        cls = load_screen()
        self.screen = cls.__new__(cls)
        s = self.screen
        s.alive = s.visible = True
        s.serial = 9
        s.controller = Mock()
        s.controller.locale.return_value = "en"
        s.controller.account_context.return_value = ("1", ("1",), True, 3)
        s.context = Mock()
        s.body = Mock()
        s.shell = s.text = s.button = s.say = s.go_back = Mock()
        self.builder = Mock()
        for name in ("set_title", "set_message", "set_positive_button", "set_negative_button", "set_on_dismiss_listener", "show"):
            getattr(self.builder, name).return_value = self.builder
        module = ModuleType("ui.alert")
        module.AlertDialogBuilder = Mock(return_value=self.builder)
        self.modules = {"ui": ModuleType("ui"), "ui.alert": module}

    def show(self, action):
        with patch.dict(sys.modules, self.modules):
            self.screen.confirm("Delete?", action)
        return self.builder.set_positive_button.call_args.args[1]

    def test_native_confirmation_one_shot(self):
        action = Mock()
        positive = self.show(action)
        self.builder.show.assert_called_once()
        positive(self.builder, -1)
        positive(self.builder, -1)
        action.assert_called_once_with()

    def test_native_cancel_preserves_live_page_generation(self):
        action=Mock()
        serial=self.screen.serial
        self.show(action)
        negative=self.builder.set_negative_button.call_args.args[1]
        negative(self.builder,-2)
        self.assertEqual(self.screen.serial,serial)
        self.assertIsNone(self.screen._confirmation)
        action.assert_not_called()

    def test_account_revision_change_rejects_late_confirmation(self):
        action = Mock()
        positive = self.show(action)
        self.screen.controller.account_context.return_value = ("1", ("1",), True, 4)
        positive(self.builder, -1)
        action.assert_not_called()

    def test_background_or_explicit_dismiss_rejects_callback(self):
        action = Mock()
        positive = self.show(action)
        self.screen._dismiss_confirmation()
        self.builder.dismiss.assert_called_once()
        positive(self.builder, -1)
        action.assert_not_called()
        positive = self.show(action)
        self.screen.visible = False
        positive(self.builder, -1)
        action.assert_not_called()

    def test_fallback_confirmation_is_also_one_shot_and_guarded(self):
        action = Mock()
        self.builder.show.side_effect = RuntimeError("no native dialog")
        with patch.dict(sys.modules, self.modules):
            self.screen.confirm("Delete?", action)
        self.builder.set_positive_button.call_args.args[1](self.builder,-1)
        action.assert_not_called()
        positive = self.screen.button.call_args_list[-2].args[2]
        positive()
        positive()
        action.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
