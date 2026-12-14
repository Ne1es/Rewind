"""LinearLayout receives View APIs, not TextView-only methods."""
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from test_ui import load_screen


class SettingsReceiverTests(unittest.TestCase):
    def setUp(self):
        cls = load_screen()
        self.screen = s = cls.__new__(cls)
        s.alive = s.visible = True
        s.serial = 1
        s.visible_scope = None
        s.controller = Mock()
        s.context = Mock()
        s.body = s.settings_group = Mock()
        s.dp = lambda n: n
        s.color = lambda key: 0
        s.label = Mock(return_value=Mock())
        s.row_divider = Mock()
        self.line = Mock(spec_set=["setGravity", "setMinimumHeight", "addView",
                                   "setContentDescription", "setOnClickListener",
                                   "isAttachedToWindow"])
        s.row = Mock(return_value=self.line)
        self.ns = cls.setting_row.__globals__

    def test_action_row_uses_view_minimum_height(self):
        with patch.dict(self.ns, {"Gravity": SimpleNamespace(CENTER_VERTICAL=16, END=8388613),
                                  "LinearLayout": SimpleNamespace(LayoutParams=Mock()),
                                  "OnClickListener": lambda fn: fn}):
            self.screen.setting_row(self.screen.body, "Exclusions", "0", lambda: None)
        self.line.setMinimumHeight.assert_called_once_with(48)
        self.assertEqual(self.line.addView.call_count, 2)

    def test_switch_row_uses_view_minimum_height(self):
        widget = ModuleType("android.widget")
        widget.Switch = Mock(return_value=Mock())
        with patch.dict(sys.modules, {"android.widget": widget}), patch.dict(self.ns, {
                "Gravity": SimpleNamespace(CENTER_VERTICAL=16),
                "LinearLayout": SimpleNamespace(LayoutParams=Mock()),
                "OnClickListener": lambda fn: fn}):
            self.screen.switch("Recording", False, lambda _: None, enabled=False)
        self.line.setMinimumHeight.assert_called_once_with(48)
        self.assertEqual(self.line.addView.call_count, 2)


if __name__ == "__main__":
    unittest.main()
