"""Canonical SDK menu registration, fallback and lifecycle (host model)."""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


class MenuTests(unittest.TestCase):
    def setUp(self):
        def module(name,**attrs):
            m=ModuleType(name)
            m.__dict__.update(attrs)
            return m
        self.menu_type=SimpleNamespace(MAIN_MENU="main",DRAWER_MENU="drawer")
        modules={
            "base_plugin":module("base_plugin",BasePlugin=type("BasePlugin",(),{}),
                                 MenuItemData=SimpleNamespace,MenuItemType=self.menu_type,AppEvent=Mock()),
            "ui.settings":module("ui.settings",Text=SimpleNamespace),
            "plugin.src.rewind_build":module("plugin.src.rewind_build",QA_BUILD=False,
                MANUAL_QA=False,QA_ALLOWED_PAIRS=(),PLUGIN_NAME="Rewind")}
        scope=patch.dict(sys.modules,modules)
        scope.start()
        self.addCleanup(scope.stop)
        spec=importlib.util.spec_from_file_location("plugin.src.rewind_menu_test",
            Path(__file__).resolve().parents[1]/"plugin/src/main.py")
        self.module=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.plugin=self.module.RewindPlugin()
        self.plugin._menu_generation=object()
        self.plugin._menu=None
        self.plugin._controller=Mock()
        self.plugin._screen=None
        self.plugin._dispatch=Mock()
        self.plugin.add_menu_item=Mock(return_value="registered-id")
        self.plugin.remove_menu_item=Mock()

    def test_one_canonical_entry_with_stable_identity_and_unload_cleanup(self):
        p=self.plugin
        p._register_open_menu()
        p.add_menu_item.assert_called_once()
        item=p.add_menu_item.call_args.args[0]
        self.assertEqual((item.menu_type,item.text,item.item_id,item.icon),
                         ("main","Rewind","rewind.open","msg_recent"))
        with patch.object(p,"open_screen") as opened:
            item.on_click(None)
            opened.assert_called_once()
            p.on_plugin_unload()
            p.remove_menu_item.assert_called_once_with("registered-id")
            item.on_click(None)
            opened.assert_called_once()

    def test_native_registration_does_not_add_sdk_menu_and_unloads(self):
        p=self.plugin
        with patch("plugin.src.rewind_drawer.NativeDrawer") as native:
            drawer=native.return_value
            drawer.start.return_value=True
            p._register_open_menu()
            p.add_menu_item.assert_not_called()
            self.assertIs(p._drawer,drawer)
            self.assertNotIn("Plugins block",p.create_settings()[0].subtext)
            callback=native.call_args.args[-1]
            with patch.object(p,"open_screen") as opened:
                callback()
                opened.assert_called_once()
                p.on_plugin_unload()
                drawer.stop.assert_called_once()
                callback()
                opened.assert_called_once()
            p.remove_menu_item.assert_not_called()

    def test_legacy_location_and_registration_failure_keep_manager_entry(self):
        p=self.plugin
        del self.menu_type.MAIN_MENU
        p._register_open_menu()
        self.assertEqual(p.add_menu_item.call_args.args[0].menu_type,"drawer")
        p.add_menu_item.reset_mock()
        p._menu=None
        self.menu_type.MAIN_MENU="main"
        p.add_menu_item.side_effect=[None,"registered-id"]
        p._register_open_menu()
        self.assertEqual([call.args[0].menu_type for call in p.add_menu_item.call_args_list],
                         ["main","drawer"])
        self.assertEqual({call.args[0].item_id for call in p.add_menu_item.call_args_list},{"rewind.open"})
        p._menu=None
        p.add_menu_item.reset_mock()
        p.add_menu_item.side_effect=RuntimeError("fixture failure")
        p._register_open_menu()
        p.add_menu_item.assert_called_once()  # No ambiguous duplicate.
        self.assertIsNone(p._menu)
        with patch.object(p,"open_screen") as opened:
            settings=p.create_settings()
            self.assertEqual(len(settings),1)
            self.assertIn("Plugins block",settings[0].subtext)
            settings[0].on_click(None)
            opened.assert_called_once()

    def test_unload_closes_native_screen_and_invalidates_callbacks(self):
        p=self.plugin
        p._screen=SimpleNamespace(alive=True,visible=True,root=Mock(),java=Mock(),background=Mock())
        screen=p._screen
        loop=object()
        android_os=ModuleType("android.os")
        android_os.Looper=SimpleNamespace(myLooper=lambda:loop,getMainLooper=lambda:loop)
        with patch.dict(sys.modules,{"android.os":android_os}):
            p.on_plugin_unload()
        self.assertFalse(screen.alive)
        self.assertFalse(screen.visible)
        screen.root.setVisibility.assert_called_once_with(8)
        screen.root.removeAllViews.assert_called_once()
        screen.background.assert_called_once()
        screen.java.finishFragment.assert_called_once()
        self.assertIsNone(p._screen)

    def test_queued_launch_and_old_menu_cannot_open_after_reload(self):
        p=self.plugin
        p._register_open_menu()
        old=p.add_menu_item.call_args.args[0]
        old.on_click(None)
        launch=p._dispatch.call_args.args[0]
        old_controller=p._controller
        p.on_plugin_unload()
        p._menu_generation=object()
        p._controller=Mock()
        p._dispatch.reset_mock()
        old.on_click(None)
        p._dispatch.assert_not_called()
        launch()
        self.assertIsNone(p._screen)
        p._controller.close_session.assert_not_called()
        old_controller.stop.assert_called_once()


if __name__=="__main__":
    unittest.main()
