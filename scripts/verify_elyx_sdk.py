"""Optional host regression using the exact SDK 1.4.6.5 Elyx importer.

Run on CPython 3.11 with trusted, locally built Rewind archives only. The
official importer executes archive code; this is not a security sandbox.
Android/Java and SDK API boundaries are stubs, not Android runtime evidence.
No account identifiers, report contents or exception payloads are printed.
"""
import argparse
import ast
import builtins
import hashlib
import importlib
import importlib.util
import io
import json
import marshal
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import zipfile


APK_SHA256 = "6820377359819f5ccfd8470964e05659b5b8430e7a1d9c17461eb12734f8e320"
IMPORTER_SHA256 = "6cf5e32790d68e5a6ff7ce802063de067cb7cea4f4fdf0da8ce40cf15986c017"
SDK_ARCHIVE = "assets/plugins_pysdk/sdk-arm64-v8a.zip"
IMPORTER = "elyxcore/_importer.pyc"
COMMON = frozenset({
    "main", "android_integration", "android_security", "capture_adapter",
    "rewind_backup", "rewind_build", "rewind_controller", "rewind_core", "rewind_ui", "rewind_drawer",
})
QA_ONLY = frozenset({"android_capture", "qa_diagnostics"})
PRODUCT_ONLY = frozenset({"active_notifications","published_metadata"})
SYNTHETIC_ONLY = frozenset({"qa_selftest", "route_qa"})
LOCAL_MODULES = COMMON | QA_ONLY | PRODUCT_ONLY | SYNTHETIC_ONLY


class VerificationError(Exception):
    """Only fixed, non-sensitive diagnostic codes may be used here."""


def require(condition, code):
    if not condition:
        raise VerificationError(code)


def pinned_importer(apk):
    require(sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 11),
            "requires_cpython_3_11")
    with apk.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == APK_SHA256,
                "apk_sha256_mismatch")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            require(archive.read("assets/plugins_pysdk/v.txt").strip() == b"1.4.6.5",
                    "sdk_version_mismatch")
            with zipfile.ZipFile(io.BytesIO(archive.read(SDK_ARCHIVE))) as sdk:
                data = sdk.read(IMPORTER)
    require(hashlib.sha256(data).hexdigest() == IMPORTER_SHA256,
            "importer_sha256_mismatch")
    require(data[:4] == importlib.util.MAGIC_NUMBER, "bytecode_magic_mismatch")
    return marshal.loads(data[16:])


def stub(name, **attributes):
    """Stub only external SDK/platform modules, never a Rewind module."""
    module = ModuleType(name)
    module.__dict__.update(attributes)
    sys.modules[name] = module
    return module


class BasePlugin:
    def __init__(self):
        self.menu = {}

    def add_menu_item(self, item):
        self.menu[item.item_id] = item
        return item.item_id

    def remove_menu_item(self, item_id):
        del self.menu[item_id]


def unavailable(*args, **kwargs):
    raise RuntimeError("host_platform_unavailable")


class Clip:
    def __init__(self, _label, content):
        self.content = content
        self.extras = None

    def getDescription(self):
        return self

    def setExtras(self, extras):
        self.extras = extras


class Bundle(dict):
    def putBoolean(self, key, value):
        self[key] = value


def install_boundaries(plugins_dir):
    clipboard = []
    stub("elyxcore", __path__=[], _public_api=lambda: {})
    stub("elyxcore._plugin", ElyxPlugin=SimpleNamespace(instances_by_id={}),
         _read_wheel_roots=lambda _: ())
    stub("elyxcore.assets", load_data_file=unavailable)
    stub("elyxcore.utils", LazyDict=dict)
    stub("elyxcore._plugin_engine", ElyxEngine=SimpleNamespace(
        instance=SimpleNamespace(plugins_dir_path=str(plugins_dir))))
    stub("base_plugin", BasePlugin=BasePlugin, MenuItemData=SimpleNamespace,
         MenuItemType=SimpleNamespace(DRAWER_MENU=1,MAIN_MENU=2), AppEvent=SimpleNamespace(PAUSE=1, STOP=2))
    stub("ui.settings", Text=SimpleNamespace)
    stub("android_utils", OnClickListener=object, OnLongClickListener=object,
         run_on_ui_thread=lambda callback: callback())
    stub("client_utils", get_last_fragment=lambda: None)
    stub("android.content", Intent=object, Context=SimpleNamespace(CLIPBOARD_SERVICE="clipboard"),
         ClipData=SimpleNamespace(newPlainText=Clip))
    stub("android.app", Activity=object)
    stub("android.graphics.drawable", GradientDrawable=object)
    stub("android.view", Gravity=object)
    stub("android.widget", LinearLayout=object, TextView=object, EditText=object, ScrollView=object,
         Toast=SimpleNamespace(LENGTH_LONG=1, makeText=lambda *args: SimpleNamespace(show=lambda: None)))
    stub("android.text", InputType=object)
    stub("android.os", PersistableBundle=Bundle)
    # No fake identity, signing, native crypto, storage or capture success.
    context = SimpleNamespace(
        getPackageName=lambda: "com.exteragram.messenger",
        getPackageManager=unavailable, getNoBackupFilesDir=unavailable,
        getSystemService=lambda _: SimpleNamespace(setPrimaryClip=clipboard.append))
    stub("org.telegram.messenger", ApplicationLoader=SimpleNamespace(applicationContext=context),
         UserConfig=SimpleNamespace(selectedAccount=0, MAX_ACCOUNT_COUNT=1,
                                    getInstance=lambda _: SimpleNamespace(isClientActivated=lambda: False)))
    stub("_sdk_version", __version__="1.4.6.5")
    def decorator(*args, **kwargs):
        return lambda obj: obj
    stub("extera_utils.classes", Base=object, java_subclass=decorator,
         joverride=decorator, joverload=decorator)
    stub("org.telegram.ui.ActionBar", BaseFragment=object, Theme=object)
    return clipboard


def extract_archive(archive_path, destination, kind):
    """Extract the exact source-only payload into a fresh SDK plugin directory."""
    qa = kind != "normal"
    modules = COMMON | (QA_ONLY if kind == "bound" else
                        SYNTHETIC_ONLY | {"qa_diagnostics"} if kind == "unbound" else PRODUCT_ONLY)
    expected = {"refmap.json", "plugin/meta.json"} | {
        f"plugin/src/{name}.py" for name in modules
    }
    with zipfile.ZipFile(archive_path) as archive:
        infos = archive.infolist()
        require(len(infos) == len(expected) and set(archive.namelist()) == expected,
                "archive_layout_mismatch")
        for info in infos:
            require(not info.is_dir() and info.file_size <= 1024 * 1024,
                    "archive_member_invalid")
        refs = json.loads(archive.read("refmap.json"))
        meta = json.loads(archive.read("plugin/meta.json"))
        require(refs == {"metainfo": "plugin/meta.json", "main": "plugin/src/main.py"},
                "refmap_mismatch")
        require(meta.get("id") == ("rewind_qa" if qa else "rewind") and
                meta.get("version") == "1.0.0" and not meta.get("requirements"),
                "metadata_mismatch")
        # Do not use extractall: archive names are restricted to the known payload,
        # and writing regular files ourselves cannot follow archive symlinks.
        for name in sorted(expected):
            output = destination / name
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(archive.read(name))
    return modules


def ensure_no_global_aliases(original_path, original_import):
    require(tuple(sys.path) == original_path and builtins.__import__ is original_import,
            "global_import_state_changed")
    require(not LOCAL_MODULES.intersection(sys.modules), "unqualified_module_alias")


def audit_deferred_imports(directory, modules):
    """Check all lexical paths, including gated callbacks not executed on a host."""
    for name in sorted(modules):
        tree = ast.parse((directory / "plugin" / "src" / f"{name}.py").read_bytes())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                roots = {(node.module or "").split(".")[0]}
            else:
                continue
            require(not roots.intersection(LOCAL_MODULES | {"ElyxPlugins"}),
                    "absolute_internal_import")


def check_config(config, kind):
    qa = kind != "normal"
    require(config.QA_BUILD is qa and config.MANUAL_QA is qa, "build_flags_mismatch")
    pairs = config.QA_ALLOWED_PAIRS
    require(isinstance(pairs, tuple) and bool(pairs) == (kind == "bound"),
            "build_pair_scope_mismatch")
    require(config.STORAGE_DIRECTORY == ("rewind-qa" if qa else "rewind") and
            config.KEY_NAMESPACE == ("rewind.qa.v1" if qa else "rewind.v1"),
            "build_namespace_mismatch")
    return len(pairs)


def check_report(instance, clipboard, pair_count, *, failed=False):
    clipboard.clear()
    instance.copy_qa_report()
    require(len(clipboard) == 1, "diagnostics_clipboard_unavailable")
    clip = clipboard.pop()
    require(clip.extras.get("android.content.extra.IS_SENSITIVE") is True,
            "diagnostics_clipboard_not_sensitive")
    report = json.loads(clip.content)
    require(report["configured_pair_count"] == pair_count and report["release"] is False,
            "diagnostics_build_mismatch")
    require(report["environment_matches"] is False and report["states"]["recording"] == "off",
            "diagnostics_host_must_fail_closed")
    require(report["states"]["initialization"] == ("failed" if failed else "loaded"),
            "diagnostics_initialization_mismatch")
    if failed:
        require(report["counters"]["startup_import_error"] == 1 and
                report["states"]["storage"] == "not_started",
                "diagnostics_startup_failure_missing")
    else:
        require(report["states"]["capture"] ==
                ("manual_environment_blocked" if pair_count else "manual_unbound"),
                "diagnostics_capture_not_blocked")
        require(report["states"]["storage"] == "unavailable",
                "diagnostics_storage_not_blocked")
    return report


def check_ui_trace(instance, clipboard, pair_count):
    """Exercise trusted source attribution through the actual Elyx loader."""
    screen = importlib.import_module(instance.__class__.__module__.rsplit(".", 1)[0] + ".rewind_ui")
    before = json.loads(instance._diagnostics.report())["counters"]["ui_error"]
    sentinel = "SYNTHETIC_PRIVATE_UI_EXCEPTION_42"
    class BrokenContext:
        def getResources(self):
            raise RuntimeError(sentinel)
    try:
        screen.RewindScreen.dp(SimpleNamespace(context=BrokenContext()), 1)
    except RuntimeError as exc:
        instance._controller.qa_ui_failure("shell", exc)
    else:
        raise VerificationError("expected_ui_exception_missing")
    report = check_report(instance, clipboard, pair_count)
    require(report["build"] == "Rewind 1.0.0 manual QA r9", "ui_report_build_mismatch")
    require(all(key in report["counters"] for key in ("hook_scope_before","active_match","verification_queued","recording_stop_committed")),
            "capture_diagnostics_missing")
    require(report["counters"]["ui_error"] == before + 1, "ui_error_counter_mismatch")
    failures = report["ui"]["failures"]
    require(any(item["stage"] == "shell" and item["exception"] == "RuntimeError" and
                item["source"] == "rewind_ui" and item["function"] == "dp" and
                type(item["line"]) is int and item["line"] > 0 for item in failures),
            "ui_source_attribution_missing")
    require(sentinel not in json.dumps(report), "unsafe_ui_exception_payload")


def check_selftest_report(instance, clipboard):
    """Actual packaged model and repository; only crypto bridge substituted on host."""
    prefix = instance.__class__.__module__.rsplit(".", 1)[0]
    module = importlib.import_module(prefix + ".qa_selftest")
    model = importlib.import_module(prefix + ".route_qa")
    require({n for n in model.AndroidRouteBoundary.__dict__ if not n.startswith("__")}
            == {"classify"}, "unexpected_native_route_boundary")
    require(importlib.util.find_spec(prefix + ".android_capture") is None,
            "unexpected_live_capture_module")
    def run():
        clipboard.clear()
        instance.run_qa_selftest()
        deadline = time.monotonic() + 3
        while instance._selftest_token is not None:
            require(time.monotonic() < deadline, "selftest_timeout")
            time.sleep(0.01)
        require(len(clipboard) == 1, "selftest_copy_missing")
        clip = clipboard.pop()
        require(clip.extras.get("android.content.extra.IS_SENSITIVE") is True,
                "selftest_clipboard_not_sensitive")
        report = json.loads(clip.content)
        require(report["configured_pair_count"] == 0 and report["release"] is False
                and report["states"]["recording"] == "off"
                and report["diagnostic_snapshot"] == "cached_session_no_account_refresh",
                "selftest_scope_mismatch")
        result = report["synthetic_selftest"]
        require(result["evidence"] == "synthetic_route_policy_repository_not_native_capture"
                and result["live_capture"] is False and set(result["checks"]) == set(module.CHECKS),
                "selftest_evidence_mismatch")
        require("REWIND_QA_SELFTEST" not in clip.content, "selftest_fixture_leak")
        return result
    unavailable_result = run()
    require(unavailable_result["result"] == "fail"
            and unavailable_result["checks"]["crypto_roundtrip"] == "fail"
            and all(value == "pass" for name,value in unavailable_result["checks"].items()
                    if name.startswith("route_")), "selftest_unavailable_not_closed")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    class HostCryptoBoundary:
        def encrypt(self,key,nonce,data,aad):
            return AESGCM(key).encrypt(nonce,data,aad)
        def decrypt(self,key,nonce,data,aad):
            return AESGCM(key).decrypt(nonce,data,aad)
    original = module.AndroidBackupCrypto
    try:
        module.AndroidBackupCrypto = HostCryptoBoundary
        result = run()
        require(result["result"] == "pass" and all(v == "pass" for v in result["checks"].values()),
                "selftest_host_fixture_failed")
    finally:
        module.AndroidBackupCrypto = original


def lifecycle(main, kind, pair_count, clipboard, *, fail_import=False, verify_ui=False):
    instance = main.RewindPlugin()
    controller = None
    sdk_dispatch = sys.modules["android_utils"]
    try:
        if fail_import:
            # Only the external SDK boundary is blocked. The actual Rewind
            # diagnostics, entrypoint and all internal imports remain intact.
            sys.modules["android_utils"] = None
        try:
            instance.on_plugin_load()
        finally:
            sys.modules["android_utils"] = sdk_dispatch
        controller = instance._controller
        require(len(instance.create_settings()) == (1 if kind == "normal" else 3 if kind == "unbound" else 2),
                "entrypoint_settings_mismatch")
        if fail_import:
            require(controller is None and not instance.menu and instance._capture is None,
                    "startup_failure_not_closed")
            check_report(instance, clipboard, pair_count, failed=True)
        else:
            require(controller is not None and len(instance.menu) == 1,
                    "entrypoint_initialization_failed")
            require(next(iter(instance.menu.values())).menu_type==sys.modules["base_plugin"].MenuItemType.MAIN_MENU,
                    "canonical_main_menu_not_registered")
            require(instance._capture is not None and instance._capture._binding is None,
                    "unexpected_capture_binding")
            if kind=="normal":
                require(instance._capture_deferred and instance._capture._worker is None,
                        "product_observer_started_without_consent")
            # Exercise the entrypoint's deferred UI import. The missing native
            # parent must produce a safe refusal, not a fake successful screen.
            instance.open_screen()
            require(instance._screen is None, "unexpected_native_screen")
            if kind != "normal":
                # The actual controller opens storage on its worker thread.
                deadline = time.monotonic() + 2
                while json.loads(instance._diagnostics.report())["states"]["storage"] == "starting":
                    require(time.monotonic() < deadline, "storage_worker_timeout")
                    time.sleep(0.01)
                check_report(instance, clipboard, pair_count)
                if verify_ui:
                    check_ui_trace(instance, clipboard, pair_count)
                    if kind == "unbound":
                        check_selftest_report(instance, clipboard)
    finally:
        # Always stop the real worker before the SDK unloads its modules.
        controller = controller or getattr(instance, "_controller", None)
        instance.on_plugin_unload()
        if controller is not None:
            require(controller.join(2), "controller_shutdown_timeout")
        require(not instance.menu, "drawer_menu_leak")


def qualified_prefix(plugin_id):
    return f"ElyxPlugins.{plugin_id}.plugin.src"


def load_variant(importer, directory, kind, modules, clipboard, *, fail_import=False, verify_ui=False):
    prefix = qualified_prefix(directory.name)
    main = importlib.import_module(prefix + ".main")
    config = importlib.import_module(prefix + ".rewind_build")
    pair_count = check_config(config, kind)
    lifecycle(main, kind, pair_count, clipboard, fail_import=fail_import, verify_ui=verify_ui)
    # Import even modules excluded by startup privacy gates, with real code.
    for name in sorted(modules):
        module = importlib.import_module(prefix + "." + name)
        require(module.__package__ == prefix and module.__spec__.loader is importer and
                Path(module.__spec__.origin) == directory / "plugin" / "src" / f"{name}.py",
                "module_namespace_mismatch")
    audit_deferred_imports(directory, modules)
    return main, config


def unload(importer, plugin_id):
    importer.unload_plugin(plugin_id)
    prefix = "ElyxPlugins." + plugin_id
    require(not any(name == prefix or name.startswith(prefix + ".") for name in sys.modules),
            "sdk_module_unload_failed")


def error_code(exc):
    if isinstance(exc, VerificationError):
        return str(exc)
    cause = exc
    while cause is not None:
        if isinstance(cause, ModuleNotFoundError) and cause.name in LOCAL_MODULES:
            return "missing_internal_module:" + cause.name
        cause = cause.__cause__
    return type(exc).__name__


def verify(args):
    stage = "pinned_sdk"
    try:
        code = pinned_importer(args.apk)
        original_path = tuple(sys.path)
        original_import = builtins.__import__
        ensure_no_global_aliases(original_path, original_import)
        with tempfile.TemporaryDirectory(prefix="rewind-elyx-check-") as temp:
            plugins = Path(temp)
            clipboard = install_boundaries(plugins)
            sdk = stub("elyxcore._importer")
            exec(code, sdk.__dict__)
            sdk.setup()
            try:
                stage = "normal"
                normal_dir = plugins / "rewind"
                normal_modules = extract_archive(args.normal, normal_dir, stage)
                normal_main, normal_config = load_variant(
                    sdk.importer, normal_dir, stage, normal_modules, clipboard)
                ensure_no_global_aliases(original_path, original_import)
                print("PASS normal: real archive imports and lifecycle")
                for kind, path in (("unbound", args.unbound), ("bound", args.bound)):
                    stage = kind
                    qa_dir = plugins / "rewind_qa"
                    # The same QA ID is used by both variants: replace only after
                    # SDK unload, while the independent normal namespace stays live.
                    require(not qa_dir.exists(), "qa_extraction_directory_not_empty")
                    modules = extract_archive(path, qa_dir, kind)
                    qa_main, qa_config = load_variant(
                        sdk.importer, qa_dir, kind, modules, clipboard,
                        verify_ui=args.expect_ui_diagnostics)
                    require(qa_config is not normal_config and normal_config.QA_BUILD is False,
                            "qa_normal_namespace_collision")
                    ensure_no_global_aliases(original_path, original_import)
                    unload(sdk.importer, "rewind_qa")
                    require(sys.modules[normal_main.__name__] is normal_main,
                            "normal_unloaded_with_qa")
                    failed_main, _ = load_variant(
                        sdk.importer, qa_dir, kind, modules, clipboard, fail_import=True)
                    require(failed_main is not qa_main, "qa_reload_reused_module")
                    unload(sdk.importer, "rewind_qa")
                    reloaded_main, _ = load_variant(
                        sdk.importer, qa_dir, kind, modules, clipboard)
                    require(reloaded_main is not failed_main, "qa_reload_reused_module")
                    unload(sdk.importer, "rewind_qa")
                    require(sys.modules[normal_main.__name__] is normal_main,
                            "normal_unloaded_with_qa")
                    ensure_no_global_aliases(original_path, original_import)
                    # Only this verifier's temporary extracted payload is removed.
                    shutil.rmtree(qa_dir)
                    print(f"PASS {kind}: real archive imports, blocked diagnostics, failure recovery and reload")
                    if args.expect_ui_diagnostics:
                        print(f"PASS {kind}: manager UI diagnostics, trusted source attribution and redaction")
                        if kind == "unbound":
                            print("PASS unbound: packaged synthetic route and journal self-test; absent JCA fails closed, substituted host AES-GCM succeeds")
                stage = "normal_reload"
                unload(sdk.importer, "rewind")
                reloaded_main, _ = load_variant(
                    sdk.importer, normal_dir, "normal", normal_modules, clipboard)
                require(reloaded_main is not normal_main, "normal_reload_reused_module")
                unload(sdk.importer, "rewind")
                ensure_no_global_aliases(original_path, original_import)
                print("PASS normal reload and QA namespace isolation")
            finally:
                sdk.stop()
        print("PASS exact SDK importer host regression; Android runtime NOT VERIFIED")
        return 0
    except Exception as exc:
        # Never print arbitrary exceptions: archive paths/configuration and
        # application payloads may be private.
        print(f"FAIL {stage}: {error_code(exc)}", file=sys.stderr)
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("apk", "normal", "unbound", "bound"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--expect-ui-diagnostics", action="store_true", help="Require r9 safe UI and synthetic self-test diagnostics via exact SDK importer")
    return verify(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
