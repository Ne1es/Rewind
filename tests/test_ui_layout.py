"""Host-side layout contracts; native widget measurement still needs Android QA."""
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from test_ui import load_screen


class LayoutTests(unittest.TestCase):
    def setUp(self):
        cls = load_screen()
        self.screen = cls.__new__(cls)
        self.screen.java = Mock()
        self.screen.java.getBottomInset.return_value = 18
        self.screen.alive = self.screen.visible = True
        self.screen.subpage = self.screen.detail_id = None
        self.screen.selected = set()
        self.screen.tab = 2
        self.screen.serial = 9
        self.screen.backup_inflight = False
        self.screen.context = Mock()
        self.screen.root = Mock()
        self.screen.tr = lambda ru, en: en
        self.screen.dp = lambda value: int(value)
        self.screen.color = lambda key: {
            "key_windowBackgroundWhiteBlueText": 0x112233,
            "key_windowBackgroundWhiteGrayText": 0x445566,
        }.get(key, 0)
        self.screen.refresh = Mock()
        self.screen.go_back = Mock()
        self.namespace = cls.shell.__globals__

    def test_native_actionbar_title_and_back_routing(self):
        screen = self.screen
        bar = screen.java.getActionBar.return_value
        messenger = ModuleType("org.telegram.messenger")
        messenger.R = SimpleNamespace(drawable=SimpleNamespace(ic_ab_back=123))
        with patch.dict(sys.modules, {"org.telegram.messenger": messenger}), patch.dict(
                self.namespace, {"OnClickListener": lambda callback: callback}):
            self.assertTrue(screen._layout_actionbar("Rewind", "Notification history"))
        bar.setAddToContainer.assert_called_once_with(True)
        bar.setTitle.assert_called_once_with("Rewind")
        bar.setSubtitle.assert_called_once_with("Notification history")
        bar.setBackButtonImage.assert_called_once_with(123)
        back = bar.getBackButton.return_value.setOnClickListener.call_args.args[0]
        screen.subpage = "backup"
        back(None)
        screen.go_back.assert_called_once_with()
        screen.subpage = None
        back(None)
        screen.java.finishFragment.assert_called_once_with()
        screen.visible = False
        back(None)
        screen.java.finishFragment.assert_called_once_with()

    def test_actionbar_failure_disables_native_container_for_fallback(self):
        screen = self.screen
        bar = screen.java.getActionBar.return_value
        bar.setBackButtonImage.side_effect = RuntimeError("unavailable")
        messenger = ModuleType("org.telegram.messenger")
        messenger.R = SimpleNamespace(drawable=SimpleNamespace(ic_ab_back=123))
        with patch.dict(sys.modules, {"org.telegram.messenger": messenger}):
            self.assertFalse(screen._layout_actionbar("Rewind", ""))
        bar.setAddToContainer.assert_called_with(False)

    def test_insets_keep_horizontal_cutout_and_largest_bottom_without_accumulation(self):
        screen = self.screen
        view = Mock()
        insets = SimpleNamespace(
            getSystemWindowInsetLeft=lambda: 4, getSystemWindowInsetTop=lambda: 24,
            getSystemWindowInsetRight=lambda: 6, getStableInsetBottom=lambda: 20,
            getDisplayCutout=lambda: SimpleNamespace(
                getSafeInsetLeft=lambda: 12, getSafeInsetTop=lambda: 28,
                getSafeInsetRight=lambda: 9, getSafeInsetBottom=lambda: 2))
        view.getRootWindowInsets.return_value = insets
        screen._layout_native_header = True
        screen._layout_apply_insets(view)
        screen._layout_apply_insets(view)
        self.assertEqual([call.args for call in view.setPadding.call_args_list],
                         [(12, 0, 9, 20), (12, 0, 9, 20)])
        view.getRootWindowInsets.return_value = None
        screen._layout_apply_insets(view)
        view.setPadding.assert_called_with(0, 0, 0, 18)

    def test_typed_insets_exclude_ime_and_keep_fallback_top(self):
        screen = self.screen
        view = Mock()
        insets = Mock()
        insets.getInsets.return_value = SimpleNamespace(left=10, top=30, right=7, bottom=22)
        view.getRootWindowInsets.return_value = insets
        android_view = ModuleType("android.view")
        android_view.WindowInsets = SimpleNamespace(Type=SimpleNamespace(
            systemBars=lambda: 1, displayCutout=lambda: 2))
        screen._layout_native_header = False
        with patch.dict(sys.modules, {"android.view": android_view}):
            screen._layout_apply_insets(view)
        insets.getInsets.assert_called_once_with(3)
        view.setPadding.assert_called_once_with(10, 30, 7, 22)

    def test_native_inset_callback_values_survive_unattached_root(self):
        screen = self.screen
        screen._layout_native_header = True
        screen._layout_native_insets = (12, 24, 8, 24)
        screen.root.getRootWindowInsets.return_value = None
        screen._layout_apply_insets(screen.root)
        screen.root.setPadding.assert_called_once_with(12, 0, 8, 24)

    def test_refresh_error_uses_retry_shell_and_backup_guard_survives(self):
        screen = self.screen
        screen.backup_inflight = False
        screen.shell = Mock()
        screen.text = Mock()
        screen.button = Mock()
        screen.request = Mock()
        screen.render = Mock()
        screen.body = Mock()
        screen._layout_loading = Mock()
        screen.controller = Mock()
        with patch.object(type(screen), "_dismiss_confirmation", create=True) as dismiss:
            type(screen).refresh(screen)
            dismiss.assert_called_once_with(screen)
        screen.controller.cancel_queries.assert_called_once_with()
        screen._layout_loading.assert_called_once_with()
        request = screen.request.call_args.args
        self.assertEqual(request[:3], ("state", {}, screen.render))
        request[3]("unavailable")
        self.assertEqual(screen.shell.call_args.args[2], False)
        self.assertEqual(screen.button.call_args.args[1], "Retry")
        screen.button.call_args.args[2]()
        screen.refresh.assert_called_once_with()
        screen.backup_inflight = True
        scope = ("a", ("a",), True, 1)
        screen.pending_document = (1, "content://test", scope)
        screen.controller.account_context.return_value = scope
        screen.password_page = Mock()
        serial = screen.serial
        type(screen).refresh(screen)
        screen.password_page.assert_called_once_with()
        self.assertEqual(screen.serial, serial)
        self.assertEqual(screen.request.call_count, 1)
        screen.controller.cancel_queries.assert_called_once_with()

    def test_tab_width_reserves_full_label_at_large_text_scale(self):
        screen = self.screen
        text = Mock()
        text.getPaint.return_value.measureText.return_value = 135.2
        self.assertGreaterEqual(screen._layout_tab_width(text, "Favorites"), 136 + 12)
        text.getPaint.return_value.measureText.return_value = 28
        self.assertGreaterEqual(screen._layout_tab_width(text, "History"), 64)

    def test_bottom_tabs_icons_selection_and_scaled_width(self):
        screen = self.screen
        tiles = [Mock() for _ in range(4)]
        labels = [Mock() for _ in range(4)]
        icons = [Mock() for _ in range(4)]
        screen.column = Mock(side_effect=tiles)
        screen.select_tab = Mock()
        widths = (72, 136, 124, 101)
        for label, width in zip(labels, widths):
            label.getPaint.return_value.measureText.return_value = width
        linear = Mock()
        linear.HORIZONTAL = 0
        linear.LayoutParams.side_effect = lambda *args: SimpleNamespace(
            args=args, setMargins=Mock())
        bar = linear.return_value
        horizontal = Mock()
        horizontal.LayoutParams = linear.LayoutParams
        nav = horizontal.return_value
        nav.isAttachedToWindow.return_value = True
        nav.getWidth.return_value = 300
        tiles[2].getRight.return_value = 420
        widget = ModuleType("android.widget")
        widget.HorizontalScrollView = horizontal
        widget.ImageView = Mock(side_effect=icons)
        messenger = ModuleType("org.telegram.messenger")
        messenger.R = SimpleNamespace(drawable=SimpleNamespace(
            msg_recent=101, msg_fave=102, msg_stats=103, msg_settings=104))
        drawable = Mock()
        dispatch = Mock()
        with patch.dict(sys.modules, {"android.widget": widget,
                                     "org.telegram.messenger": messenger}), patch.dict(
                self.namespace, {"LinearLayout": linear, "TextView": Mock(side_effect=labels),
                                 "GradientDrawable": drawable,
                                 "Gravity": SimpleNamespace(CENTER_VERTICAL=16, CENTER=17),
                                 "OnClickListener": lambda callback: callback,
                                 "run_on_ui_thread": dispatch}):
            screen._layout_tabs()
        nav.setFillViewport.assert_called_once_with(True)
        self.assertEqual([call.args[0] for call in bar.addView.call_args_list], tiles)
        for i, (tile, label, icon, width) in enumerate(zip(tiles, labels, icons, widths)):
            self.assertEqual([call.args[0] for call in tile.addView.call_args_list], [icon, label])
            tile.setSelected.assert_called_once_with(i == 2)
            tile.setMinimumHeight.assert_called_once_with(64)
            label.setSingleLine.assert_called_once_with(True)
            label.setTextSize.assert_called_once_with(12)
            icon.setImageResource.assert_called_once_with(101+i)
            icon.setColorFilter.assert_called_once_with(0x112233 if i == 2 else 0x445566)
            self.assertEqual(bar.addView.call_args_list[i].args[1].args, (width+12, -2, 1.0))
        self.assertEqual([tile.setContentDescription.call_args.args[0] for tile in tiles],
                         ["History", "Favorites", "Statistics", "Settings"])
        tiles[2].setBackground.assert_called_once_with(drawable.return_value)
        tiles[0].setBackground.assert_not_called()
        drawable.return_value.setCornerRadius.assert_called_once_with(16)
        dispatch.call_args.args[0]()
        nav.scrollTo.assert_called_once_with(120, 0)
        click = tiles[1].setOnClickListener.call_args.args[0]
        click(None)
        screen.select_tab.assert_called_once_with(1)
        screen.backup_inflight = True
        click(None)
        screen.backup_inflight = False
        screen.serial += 1
        click(None)
        screen.select_tab.assert_called_once_with(1)

    def test_shell_uses_native_header_without_duplicate_and_weighted_body(self):
        screen = self.screen
        screen._layout_actionbar = Mock(return_value=True)
        screen._layout_tabs = Mock()
        screen._layout_apply_insets = Mock()
        screen.row = Mock()
        screen.column = Mock()
        linear = Mock()
        scroll = Mock()
        with patch.dict(self.namespace, {"LinearLayout": linear, "ScrollView": scroll}):
            screen.shell("Statistics", "Local journal only")
        screen._layout_actionbar.assert_called_once_with(
            self.namespace["PLUGIN_NAME"], "Statistics · Local journal only")
        screen.row.assert_not_called()
        screen.root.addView.assert_called_once_with(scroll.return_value, linear.LayoutParams.return_value)
        linear.LayoutParams.assert_called_once_with(-1, 0, 1.0)
        screen._layout_tabs.assert_called_once_with()
        screen._layout_apply_insets.assert_called_once_with(screen.root)


if __name__ == "__main__":
    unittest.main()
