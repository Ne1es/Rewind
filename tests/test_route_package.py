"""Verify the separate route-only archive and the consent UI without Android."""
import ast
import importlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from scripts.build_route_qa import build


class PackageTests(unittest.TestCase):
    def test_archive_has_no_capture_or_journal_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp)/"one.elyx", Path(tmp)/"two.elyx"
            build(first)
            build(second)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            with zipfile.ZipFile(first) as z:
                self.assertEqual(set(z.namelist()), {
                    "refmap.json", "plugin/meta.json", "plugin/src/main.py",
                    "plugin/src/route_qa.py", "plugin/src/qa_diagnostics.py"})
                self.assertEqual(json.loads(z.read("plugin/meta.json"))["id"], "rewind_route_qa")
                for name in z.namelist():
                    if not name.endswith(".py"):
                        continue
                    tree = ast.parse(z.read(name))
                    for node in ast.walk(tree):
                        if isinstance(node, ast.ImportFrom):
                            self.assertNotIn(node.module, {"android_capture", "capture_adapter",
                                "rewind_core", "rewind_controller", "android_security", "rewind_backup"})
                        if isinstance(node, ast.Attribute):
                            self.assertNotIn(node.attr, {"getActiveNotifications", "getNotification",
                                "getResult", "args", "getCharSequence", "extras", "messageOwner",
                                "getNoBackupFilesDir", "submit", "getMessage"})


class Dialog:
    def __init__(self, _): self.view=None
    def set_title(self, text): self.title=text
    def set_message(self, text): self.message=text
    def set_view(self, view): self.view=view
    def set_positive_button(self, text, callback): self.confirm=callback
    def set_negative_button(self, text, callback): self.cancel=callback
    def set_on_dismiss_listener(self, callback): self.dismiss_callback=callback
    def show(self): pass
    def dismiss(self): self.dismiss_callback()


class Field:
    def __init__(self, _): self.value=""
    def setInputType(self, value): self.input_type=value
    def setSingleLine(self, value): self.single=value
    def setSaveEnabled(self, value): self.saved=value
    def setImportantForAutofill(self, value): self.autofill=value
    def setImeOptions(self, value): self.ime=value
    def setHint(self, value): self.hint=value
    def setText(self, value): self.value=value
    def getText(self): return self.value


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.dialogs=[]
        self.pending=[]
        self.probe=Mock()
        self.probe.consent_epoch.return_value=17
        self.probe.start.return_value=True
        self.probe.report.return_value='{"recording":"unavailable"}'
        self.copy=Mock()
        self.notice=Mock()
        def fake(name, **attrs):
            module=ModuleType(name)
            module.__dict__.update(attrs)
            return module
        def dialog(context):
            result=Dialog(context)
            self.dialogs.append(result)
            return result
        def dispatch(callback, delay=0):
            self.pending.append(callback)
        mods={
            "base_plugin":fake("base_plugin",BasePlugin=type("BasePlugin",(),{})),
            "ui.settings":fake("ui.settings",Text=SimpleNamespace),
            "ui.alert":fake("ui.alert",AlertDialogBuilder=dialog),
            "android.widget":fake("android.widget",EditText=Field),
            "android.text":fake("android.text",InputType=SimpleNamespace(TYPE_CLASS_NUMBER=2)),
            "android_utils":fake("android_utils",run_on_ui_thread=dispatch),
            "client_utils":fake("client_utils",get_last_fragment=lambda:SimpleNamespace(getParentActivity=lambda:object())),
        }
        with patch.dict(sys.modules,mods):
            self.module=importlib.import_module("plugin.src.route_main")
            self.module=importlib.reload(self.module)
        patcher=patch.dict(sys.modules,mods)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name,value in (("RouteProbe",Mock(return_value=self.probe)),("copy_report",self.copy),("show_notice",self.notice)):
            patcher=patch.object(self.module,name,value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.plugin=self.module.RewindRoutePlugin()
        self.plugin.on_plugin_load()
        self.addCleanup(self.plugin.on_plugin_unload)

    def display(self):
        self.plugin.create_settings()[0].on_click(None)
        self.pending.pop(0)()
        return self.dialogs[-1]

    def test_explicit_consent_then_clear_local_input(self):
        self.probe.start.assert_not_called()
        dialog=self.display()
        self.probe.start.assert_not_called()
        self.assertFalse(dialog.view.saved)
        self.assertEqual(dialog.view.autofill,8)
        dialog.view.value="202"
        dialog.confirm()
        self.probe.start.assert_called_once_with("202",confirmed=True,expected_epoch=17)
        self.assertEqual(dialog.view.value,"")
        self.plugin.create_settings()[2].on_click(None)
        self.probe.stop.assert_called_once_with()
        self.copy.assert_called_once_with(self.probe.report.return_value)

    def test_stop_or_unload_invalidates_pending_confirmation(self):
        dialog=self.display()
        dialog.view.value="202"
        self.plugin.stop_route()
        dialog.confirm()
        self.probe.start.assert_not_called()
        self.pending.pop(0)()
        self.assertEqual(dialog.view.value,"")
        dialog=self.display()
        dialog.view.value="303"
        self.plugin.on_plugin_unload()
        dialog.confirm()
        self.probe.start.assert_not_called()
        self.probe.close.assert_called_once_with()
        self.pending.pop(0)()
        self.assertEqual(dialog.view.value,"")

    def test_stop_before_dispatch_drops_queued_consent(self):
        self.plugin.open_consent()
        self.assertEqual(len(self.pending),1)
        self.plugin.stop_route()
        self.pending.pop(0)()
        self.assertEqual(self.dialogs,[])
        self.assertIsNone(self.plugin._dialog_token)
        self.probe.start.assert_not_called()

    def test_new_request_survives_old_queued_callback_after_stop(self):
        self.plugin.open_consent()
        stale=self.pending.pop(0)
        self.plugin.stop_route()
        self.probe.consent_epoch.return_value=18
        self.plugin.open_consent()
        current=self.pending.pop(0)
        stale()
        self.assertEqual(self.dialogs,[])
        current()
        self.assertEqual(len(self.dialogs),1)
        dialog=self.dialogs[0]
        dialog.view.value="303"
        dialog.confirm()
        self.probe.start.assert_called_once_with("303",confirmed=True,expected_epoch=18)

    def test_queued_request_cannot_open_after_unload_or_reload(self):
        for unload in (True,False):
            with self.subTest(unload=unload):
                old=self.plugin._probe
                self.plugin.open_consent()
                stale=self.pending.pop(0)
                if unload:
                    self.plugin.on_plugin_unload()
                    stale()
                    self.assertEqual(self.dialogs,[])
                # Deliberately reuse the same mocked probe identity, so the
                # request token itself must be invalidated across reload.
                self.plugin.on_plugin_load()
                self.plugin.open_consent()
                current=self.pending.pop(0)
                stale()
                self.assertEqual(self.dialogs,[])
                old.start.assert_not_called()
                current()
                self.assertEqual(len(self.dialogs),1)
                self.dialogs.pop().cancel()

    def test_epoch_change_before_dispatch_rejects_request(self):
        self.plugin.open_consent()
        self.probe.consent_epoch.return_value=18
        self.pending.pop(0)()
        self.assertEqual(self.dialogs,[])
        self.assertIsNone(self.plugin._dialog_token)
        dialog=self.display()
        dialog.view.value="303"
        dialog.confirm()
        self.probe.start.assert_called_once_with("303",confirmed=True,expected_epoch=18)

    def test_delayed_dismiss_does_not_cancel_new_request(self):
        old=self.display()
        self.plugin.stop_route()
        dismiss=self.pending.pop(0)
        self.probe.consent_epoch.return_value=18
        current=self.display()
        current.view.value="303"
        dismiss()
        old.confirm()
        self.probe.start.assert_not_called()
        current.confirm()
        self.probe.start.assert_called_once_with("303",confirmed=True,expected_epoch=18)

    def test_only_one_queued_consent_and_dispatch_failure_releases_reservation(self):
        dispatcher=sys.modules["android_utils"]
        with patch.object(dispatcher,"run_on_ui_thread",side_effect=RuntimeError("dispatch failed")):
            self.plugin.open_consent()
        self.assertIsNone(self.plugin._dialog_token)
        self.plugin.open_consent()
        self.plugin.open_consent()
        self.assertEqual(len(self.pending),1)
        self.pending.pop(0)()
        self.assertEqual(len(self.dialogs),1)
        self.dialogs[0].view.value="303"
        self.dialogs[0].confirm()
        self.probe.start.assert_called_once_with("303",confirmed=True,expected_epoch=17)
