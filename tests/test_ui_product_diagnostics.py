"""Ordinary settings must display and copy the same sanitized runtime facts."""
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_ui_r5_strict as strict
from plugin.src import android_integration


class ProductDiagnosticScreenTests(unittest.TestCase):
    def test_normal_settings_display_and_copy_observed_versions(self):
        dispatcher=strict.Dispatch()
        controller=strict.Controller()
        context=strict.Context()
        modules,spec,loaded=strict.load_screen(dispatcher)
        modules["_sdk_version"]=strict.module("_sdk_version",__version__="1.5.0")
        runtime_context=Mock()
        runtime_context.getPackageName.return_value="com.exteragram.messenger"
        runtime_context.getPackageManager.return_value.getPackageInfo.return_value=SimpleNamespace(
            versionName="13.3.1")
        with patch.dict(sys.modules,modules),patch.object(
                android_integration,"app_context",return_value=runtime_context):
            spec.loader.exec_module(loaded)
            loaded.QA_BUILD=loaded.MANUAL_QA=False
            loaded.PLUGIN_NAME="Rewind"
            loaded.time=SimpleNamespace(monotonic=lambda:dispatcher.now)
            copied=Mock()
            loaded.copy_sensitive=copied
            screen=loaded.RewindScreen(controller)
            screen.java=strict.Fragment(context)
            screen.tab=3
            context.root=screen.createView(context)
            controller.reply("state")
            data=[json.loads(value) for value in strict.texts(screen.body)
                  if value.startswith("{")]
            self.assertEqual(len(data),1)
            report=data[0]
            self.assertEqual(report["client"],"13.3.1")
            self.assertEqual(report["sdk"],"1.5.0")
            self.assertEqual(report["target_client"],"13.2.2")
            self.assertEqual(report["target_sdk"],"1.4.6.5")
            self.assertIs(report["recording"],False)
            self.assertEqual(report["records"],1)
            self.assertEqual(report["bytes"],4096)
            copied.assert_not_called()
            button=next(view for view in strict.walk(screen.body)
                        if isinstance(view,strict.TextView) and view.text=="Copy diagnostics")
            button.performClick()
            copied.assert_called_once()
            self.assertEqual(json.loads(copied.call_args.args[0]),report)
