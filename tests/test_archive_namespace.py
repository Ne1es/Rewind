"""Host model of the Elyx package namespace, not a Chaquopy/device test."""
import ast
import importlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SIBLINGS = ("main", "rewind_build", "rewind_core", "rewind_backup",
            "rewind_controller", "capture_adapter", "android_security",
            "android_integration", "rewind_ui", "android_capture", "qa_diagnostics",
            "qa_selftest", "route_qa", "active_notifications", "published_metadata", "rewind_drawer")


def _sdk_stubs():
    # Only external SDK/Android names are stubbed, never a Rewind sibling.
    def stub(name, **attrs):
        module = ModuleType(name)
        module.__dict__.update(attrs)
        sys.modules[name] = module

    class BasePlugin:
        def add_menu_item(self, item):
            return item

        def remove_menu_item(self, item):
            pass

    def record(**kwargs):
        return SimpleNamespace(**kwargs)

    stub("base_plugin", BasePlugin=BasePlugin, MenuItemData=record,
         MenuItemType=SimpleNamespace(DRAWER_MENU=1), AppEvent=SimpleNamespace())
    stub("ui.settings", Text=record)
    stub("android_utils", run_on_ui_thread=lambda fn: fn(),
         OnClickListener=object, OnLongClickListener=object)
    for name, attrs in {
        "android.content": ("Intent",),
        "android.app": ("Activity",),
        "android.graphics.drawable": ("GradientDrawable",),
        "android.view": ("Gravity",),
        "android.widget": ("LinearLayout", "TextView", "EditText", "ScrollView", "Toast"),
        "android.text": ("InputType",),
        "org.telegram.ui.ActionBar": ("BaseFragment", "Theme"),
    }.items():
        stub(name, **dict.fromkeys(attrs, object))
    decorator = lambda *a, **kw: lambda obj: obj
    stub("extera_utils.classes", Base=object, java_subclass=decorator,
         joverride=decorator, joverload=decorator)


def _exercise(root, plugin_id, mode, entry):
    # The only added search root is above ElyxPlugins. In particular neither
    # the repository's nor the extracted archive's plugin/src is on sys.path.
    sys.path.insert(0, str(root))
    initial_path = tuple(sys.path)
    _sdk_stubs()
    prefix = f"ElyxPlugins.{plugin_id}.plugin.src"
    package_root = root / "ElyxPlugins" / plugin_id
    entry_name = f"ElyxPlugins.{plugin_id}." + entry.removesuffix(".py").replace("/", ".")
    qa = mode != "normal"
    manual = mode.startswith("manual_")
    expected_pairs = (("123", "456"),) if mode.endswith("_bound") else ()
    previous_main = None
    for _ in range(2):
        main = importlib.import_module(entry_name)
        assert main is not previous_main
        previous_main = main
        build = importlib.import_module(prefix + ".rewind_build")
        security = importlib.import_module(prefix + ".android_security")
        core = importlib.import_module(prefix + ".rewind_core")
        adapter = importlib.import_module(prefix + ".capture_adapter")
        backup = importlib.import_module(prefix + ".rewind_backup")
        controller = importlib.import_module(prefix + ".rewind_controller")
        integration = importlib.import_module(prefix + ".android_integration")
        screen = importlib.import_module(prefix + ".rewind_ui")
        assert build.QA_BUILD is qa
        assert build.MANUAL_QA is manual
        assert build.QA_ALLOWED_PAIRS == expected_pairs
        assert security.STORAGE_DIRECTORY == ("rewind-qa" if qa else "rewind")
        assert security.AES_ALIAS == ("rewind.qa.v1.aes" if qa else "rewind.v1.aes")
        assert security.HMAC_ALIAS == ("rewind.qa.v1.hmac" if qa else "rewind.v1.hmac")
        assert adapter.Snapshot is core.Snapshot
        assert controller.Snapshot is core.Snapshot
        assert controller.verified_snapshot is adapter.verified_snapshot
        assert integration.BackupError is backup.BackupError
        assert screen.Policy is core.Policy
        if expected_pairs:
            capture = importlib.import_module(prefix + ".android_capture")
            assert capture.PublicationIdentity is adapter.PublicationIdentity
            assert capture.PublicationProof is adapter.PublicationProof
            # The actual adapter's lazy import must reach the archive binding,
            # not merely fail closed by swallowing a ModuleNotFoundError.
            events = []
            boundary = Mock()
            boundary.compatible.return_value = False
            candidate = adapter.CaptureAdapter(
                None, Mock(), Mock(), Mock(), events.append)
            assert candidate.start(runtime_evidence=True, boundary=boundary) == "blocked_capture_binding"
            boundary.compatible.assert_called_once_with()
            assert events == ["binding_incompatible"]
            candidate.stop()
        else:
            assert importlib.util.find_spec(prefix + ".android_capture") is None
        assert (importlib.util.find_spec(prefix + ".active_notifications") is not None) is not qa
        assert (importlib.util.find_spec(prefix + ".qa_diagnostics") is not None) is manual
        autonomous = manual and not expected_pairs
        assert (importlib.util.find_spec(prefix + ".qa_selftest") is not None) is autonomous
        assert (importlib.util.find_spec(prefix + ".route_qa") is not None) is autonomous
        if autonomous:
            model=importlib.import_module(prefix + ".route_qa")
            assert {name for name in model.AndroidRouteBoundary.__dict__ if not name.startswith("__")}=={"classify"}

        plugin = main.RewindPlugin()
        try:
            plugin.on_plugin_load()
            journal = plugin._controller
            assert isinstance(journal, controller.JournalController)
            if qa:
                assert isinstance(plugin._capture, adapter.CaptureAdapter)
            else:
                active=importlib.import_module(prefix + ".active_notifications")
                assert isinstance(plugin._capture,active.ActiveNotificationCapture)
                assert active.ActivePublicationProof is adapter.ActivePublicationProof
                assert controller.observed_snapshot is adapter.observed_snapshot
                assert plugin._capture._worker is None
                assert plugin._capture_deferred
            assert plugin._menu is not None
            assert len(plugin.create_settings()) == (3 if autonomous else 2 if manual else 1)
            # Exercise the entry point's delayed screen import without
            # constructing a native Android fragment.
            fake_screen = SimpleNamespace(alive=True, java=Mock(), background=Mock())
            parent = Mock()
            parent.presentFragment.return_value = True
            client = ModuleType("client_utils")
            client.get_last_fragment = lambda: parent
            with patch.dict(sys.modules, {"client_utils": client}), patch.object(
                screen.RewindScreen, "new_instance", create=True, return_value=fake_screen
            ):
                plugin.open_screen()
            assert plugin._screen is fake_screen
            parent.presentFragment.assert_called_once_with(fake_screen.java)
            if manual:
                report = json.loads(plugin._diagnostics.report())
                assert report["states"]["initialization"] == "loaded"
                assert report["build"] == "Rewind 1.0.0 manual QA r9"
                assert report["configured_pair_count"] == len(expected_pairs)
                assert report["states"]["capture"] == (
                    "manual_environment_blocked" if expected_pairs else "manual_unbound")
                assert all(report["counters"][key] == 0 for key in report["counters"]
                           if key.startswith("hook_") and key.endswith("_registered"))
                # Exercise a real source frame in the installed namespace;
                # no external traceback location or message may be serialized.
                probe=Mock()
                probe.ui_stage.side_effect=journal.qa_ui_stage
                probe.ui_failure.side_effect=journal.qa_ui_failure
                probe._request.side_effect=TypeError("PRIVATE_ARCHIVE_SENTINEL")
                screen.RewindScreen.request(probe,"state",{},Mock())
                content=plugin._diagnostics.report()
                report=json.loads(content)
                error=report["ui"]["failures"][-1]
                assert error["source"]=="rewind_ui" and error["function"]=="request"
                assert error["exception"]=="TypeError" and type(error["line"]) is int
                assert report["counters"]["ui_error"]==1
                assert "PRIVATE_ARCHIVE_SENTINEL" not in content
            else:
                assert plugin._diagnostics is None
        finally:
            journal = getattr(plugin, "_controller", None)
            plugin.on_plugin_unload()
            if journal is not None:
                assert journal.join(timeout=3), "journal worker did not stop"
        assert plugin._controller is None
        assert plugin._capture is None
        assert plugin._menu is None
        if manual:
            # Simulate an unavailable external startup dependency with the
            # actual archive diagnostics, independent of the journal.
            sdk = sys.modules["android_utils"]
            sys.modules["android_utils"] = None
            try:
                failed = main.RewindPlugin()
                failed.on_plugin_load()
                assert failed._controller is None
                assert failed._capture is None
                assert len(failed.create_settings()) == (3 if autonomous else 2)
                report = json.loads(failed._diagnostics.report())
                assert report["states"]["initialization"] == "failed"
                assert report["states"]["storage"] == "not_started"
                assert report["states"]["recording"] == "off"
                assert report["counters"]["startup_import_error"] == 1
                # The copy action must still import the actual diagnostics
                # sibling and reach the Android clipboard boundary. Fake only
                # SDK/Java objects; no journal module aliases are provided.
                clipboard = Mock()
                context = Mock()
                context.getSystemService.return_value = clipboard
                messenger = ModuleType("org.telegram.messenger")
                messenger.ApplicationLoader = SimpleNamespace(applicationContext=context)
                android_content = ModuleType("android.content")
                android_content.Context = SimpleNamespace(CLIPBOARD_SERVICE="clipboard")
                clip = Mock()
                android_content.ClipData = SimpleNamespace(newPlainText=Mock(return_value=clip))
                android_os = ModuleType("android.os")
                android_os.PersistableBundle = Mock()
                widgets = ModuleType("android.widget")
                widgets.Toast = Mock()
                with patch.dict(sys.modules, {
                    "org.telegram.messenger": messenger, "android.content": android_content,
                    "android.os": android_os, "android.widget": widgets,
                }):
                    failed.copy_qa_report()
                label, content = android_content.ClipData.newPlainText.call_args.args
                assert label == "Rewind QA"
                assert json.loads(content)["counters"]["startup_import_error"] == 1
                clipboard.setPrimaryClip.assert_called_once_with(clip)
                failed.on_plugin_unload()
            finally:
                sys.modules["android_utils"] = sdk

        assert tuple(sys.path) == initial_path
        assert not set(SIBLINGS).intersection(sys.modules), "flat Rewind module leaked"
        for name, module in list(sys.modules.items()):
            if name.startswith(prefix + "."):
                assert Path(module.__file__).is_relative_to(package_root)
        # A fresh loader cycle is modeled by clearing this plugin namespace,
        # not by retaining old module objects or adding flat aliases.
        namespace = f"ElyxPlugins.{plugin_id}"
        for name in sorted(list(sys.modules), reverse=True):
            if name == namespace or name.startswith(namespace + "."):
                del sys.modules[name]
        parent = sys.modules["ElyxPlugins"]
        if hasattr(parent, plugin_id):
            delattr(parent, plugin_id)
        importlib.invalidate_caches()


class ArchiveNamespaceTests(unittest.TestCase):
    def test_isolated_archive_import_start_and_reload(self):
        spec = importlib.util.spec_from_file_location("rewind_packager", ROOT / "scripts/build.py")
        packager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(packager)
        for mode, options in (
            ("normal", {}),
            ("qa_unbound", {"qa": True}),
            ("qa_bound", {"qa": True, "qa_pairs": (("123", "456"),)}),
            ("manual_unbound", {"qa": True, "manual": True}),
            ("manual_bound", {"qa": True, "manual": True, "qa_pairs": (("123", "456"),)}),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                archive_path = root / "package.elyx"
                packager.build(archive_path, **options)
                with zipfile.ZipFile(archive_path) as archive:
                    self.assertIsNone(archive.testzip())
                    refs = json.loads(archive.read("refmap.json"))
                    meta = json.loads(archive.read(refs["metainfo"]))
                    plugin_id = "rewind" if mode == "normal" else "rewind_qa"
                    self.assertEqual(meta["id"], plugin_id)
                    self.assertEqual(refs["main"], "plugin/src/main.py")
                    self.assertIn(refs["main"], archive.namelist())
                    bound=mode.endswith("_bound")
                    self.assertEqual("plugin/src/android_capture.py" in archive.namelist(), bound)
                    manual = mode.startswith("manual_")
                    autonomous=manual and not bound
                    self.assertEqual("plugin/src/qa_diagnostics.py" in archive.namelist(), manual)
                    expected = {"refmap.json", "plugin/meta.json"} | {
                        f"plugin/src/{name}.py" for name in SIBLINGS
                        if (name != "android_capture" or bound)
                        and (name not in ("active_notifications","published_metadata") or mode=="normal")
                        and (name != "qa_diagnostics" or manual)
                        and (name not in ("qa_selftest","route_qa") or autonomous)}
                    self.assertEqual(set(archive.namelist()), expected)
                    self.assertEqual(meta["requirements"], "")
                    for filename in expected:
                        if not filename.endswith(".py"):
                            continue
                        tree = ast.parse(archive.read(filename), filename=filename, feature_version=(3, 11))
                        for node in ast.walk(tree):
                            if isinstance(node, ast.ImportFrom) and node.module in SIBLINGS:
                                self.assertEqual(node.level, 1, (filename, node.lineno, node.module))
                            elif isinstance(node, ast.Import):
                                self.assertTrue(all(alias.name not in SIBLINGS for alias in node.names),
                                                (filename, node.lineno))
                    archive.extractall(root / "ElyxPlugins" / plugin_id)
                result = subprocess.run(
                    [sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                     "--probe", str(root), plugin_id, mode, refs["main"]],
                    cwd=root, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__" and sys.argv[1:2] == ["--probe"]:
    _exercise(Path(sys.argv[2]), *sys.argv[3:])
