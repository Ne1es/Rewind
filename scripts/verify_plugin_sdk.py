"""Exercise the legacy source artifact using the exact SDK metadata/lifecycle code.

Android/Java boundaries are stubs. This does not claim installation on a phone.
"""
import argparse
import hashlib
import importlib.util
import inspect
import io
import marshal
from pathlib import Path
import shutil
import sys
import tempfile
from types import FunctionType, ModuleType, SimpleNamespace, CodeType
import zipfile

from verify_elyx_sdk import APK_SHA256, SDK_ARCHIVE, install_boundaries, lifecycle, require
from build_plugin import build


def load_sdk(sdk, name):
    code = marshal.loads(sdk.read(name.replace(".", "/") + ".pyc")[16:])
    mod = ModuleType(name)
    sys.modules[name] = mod
    exec(code, mod.__dict__)
    return mod


def code_named(code, name):
    if code.co_name == name:
        return code
    for child in code.co_consts:
        if isinstance(child, CodeType):
            found = code_named(child, name)
            if found is not None:
                return found
    return None


def verify(apk, artifact):
    require(sys.version_info[:2] == (3, 11), "requires_cpython_3_11")
    with apk.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == APK_SHA256, "apk_sha256_mismatch")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            require(archive.read("assets/plugins_pysdk/v.txt").strip() == b"1.4.6.5", "sdk_version_mismatch")
            sdk_bytes = archive.read(SDK_ARCHIVE)
    with tempfile.TemporaryDirectory() as directory, zipfile.ZipFile(io.BytesIO(sdk_bytes)) as sdk:
        directory = Path(directory)
        # Legacy engine saves the plugin source under its stable ID as .py.
        installed = directory / "rewind.py"
        shutil.copyfile(artifact, installed)
        clipboard = install_boundaries(directory)
        sys.modules["_sdk_version"].Z = SimpleNamespace(c=lambda: None)
        sys.modules["extera_utils"] = ModuleType("extera_utils")
        sys.modules["extera_utils"].__path__ = []
        parser = load_sdk(sdk, "extera_utils.metadata_parser")
        caller = load_sdk(sdk, "extera_utils.get_caller")
        sdk_lifecycle = load_sdk(sdk, "extera_utils.lifecycle")
        metadata = parser.get_metadata(str(installed))
        require(metadata["id"] == "rewind" and metadata["name"] == "Rewind", "metadata_identity")
        require(metadata["version"] == "1.0.0" and metadata["app_version"] == ">=13.2.2"
                and metadata["sdk_version"] == ">=1.4.6.5" and metadata["requirements"] == "", "metadata_compatibility")
        print("PASS exact SDK metadata parser; ID, version, requirements")
        exact_class_finder = FunctionType(code_named(marshal.loads(sdk.read("base_plugin.pyc")[16:]), "_findPluginClass"),
                                          {"inspect": inspect})
        path_before, importer_before = tuple(sys.path), tuple(sys.meta_path)
        previous = None
        for generation in range(2):
            sdk_lifecycle.begin("rewind")
            spec = importlib.util.spec_from_file_location("rewind", installed)
            module = importlib.util.module_from_spec(spec)
            sys.modules["rewind"] = module
            spec.loader.exec_module(module)
            bundle = module._bundle
            require(bundle.prefix != previous, "stale_bundle_namespace")
            previous = bundle.prefix
            require(exact_class_finder(sys.modules["base_plugin"].BasePlugin, module) is module.RewindPlugin,
                    "sdk_class_discovery")
            core, security = bundle.load("rewind_core"), bundle.load("android_security")
            controller = bundle.load("rewind_controller")
            require(controller.Snapshot is core.Snapshot and security.StorageBusy is core.StorageBusy, "module_identity")
            require(security.STORAGE_DIRECTORY == "rewind" and security.AES_ALIAS == "rewind.v1.aes"
                    and security.HMAC_ALIAS == "rewind.v1.hmac", "storage_identity")
            require(caller.get_plugin_id(controller.JournalController.request)[1] == "rewind", "sdk_callback_owner")
            require(sdk_lifecycle.capture_scope(controller.JournalController.request).plugin_id == "rewind", "sdk_scope_owner")
            require(not set(bundle.sources) & {"qa_diagnostics", "qa_selftest", "android_capture", "route_qa"}, "qa_source_in_product")
            lifecycle(module, "normal", 0, clipboard)
            sdk_lifecycle.stop("rewind")
            require(bundle.closed and not any(name.startswith(bundle.prefix + ".") for name in sys.modules), "bundle_unload_leak")
            sys.modules.pop("rewind", None)
            require(tuple(sys.path) == path_before and tuple(sys.meta_path) == importer_before, "global_import_state_changed")
            print(f"PASS generation {generation + 1}: class discovery, storage identity, scope, product load/unload")
        a, b = directory / "a.plugin", directory / "b.plugin"
        build(a)
        build(b)
        require(a.read_bytes() == b.read_bytes() == artifact.read_bytes(), "nonreproducible_artifact")
        print("PASS byte-for-byte deterministic source bundle")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    parser.add_argument("plugin", type=Path)
    args = parser.parse_args()
    verify(args.apk, args.plugin)
