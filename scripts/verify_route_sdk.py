"""Verify only the new route QA archive with the pinned Elyx SDK importer.

Platform boundaries remain host stubs. No Android hooks are installed.
"""
import argparse
import importlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import zipfile

_helpers = runpy.run_path(str(Path(__file__).with_name("verify_elyx_sdk.py")))
pinned_importer, install_boundaries, stub, require, qualified_prefix, unload, error_code = (
    _helpers[name] for name in ("pinned_importer", "install_boundaries", "stub", "require",
                                "qualified_prefix", "unload", "error_code"))


MODULES = frozenset(("main", "route_qa", "qa_diagnostics"))


def verify(apk, archive):
    with tempfile.TemporaryDirectory(prefix="rewind-route-check-") as temp:
        plugins = Path(temp)
        directory = plugins / "rewind_route_qa"
        expected = {"refmap.json", "plugin/meta.json"} | {
            "plugin/src/" + name + ".py" for name in MODULES}
        with zipfile.ZipFile(archive) as z:
            require(len(z.infolist()) == len(expected) and set(z.namelist()) == expected,
                    "archive_layout_mismatch")
            meta = json.loads(z.read("plugin/meta.json"))
            require(meta["id"] == directory.name and meta["version"] == "1.0.0" and
                    not meta["requirements"], "metadata_mismatch")
            require(json.loads(z.read("refmap.json")) == {
                "metainfo": "plugin/meta.json", "main": "plugin/src/main.py"}, "refmap_mismatch")
            for name in expected:
                path = directory / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(z.read(name))
        code = pinned_importer(apk)
        clipboard = install_boundaries(plugins)
        sdk = stub("elyxcore._importer")
        exec(code, sdk.__dict__)
        sdk.setup()
        try:
            prefix = qualified_prefix(directory.name)
            for iteration in range(2):
                main = importlib.import_module(prefix + ".main")
                for name in MODULES:
                    module = importlib.import_module(prefix + "." + name)
                    require(module.__package__ == prefix and module.__spec__.loader is sdk.importer,
                            "module_namespace_mismatch")
                plugin = main.RewindRoutePlugin()
                try:
                    plugin.on_plugin_load()
                    require(len(plugin.create_settings()) == 3, "settings_missing")
                    report = json.loads(plugin._probe.report())
                    require(report["state"] == "idle" and report["hook_state"] == "not_installed",
                            "startup_not_inert")
                    require(report["build"] == "Rewind route QA 2", "route_revision_mismatch")
                    require(not plugin._probe.start("202", confirmed=True), "host_must_fail_closed")
                    plugin.copy_route_report()
                    require(len(clipboard) == 1, "clipboard_unavailable")
                    clip = clipboard.pop()
                    report = json.loads(clip.content)
                    require(clip.extras.get("android.content.extra.IS_SENSITIVE") is True and
                            report["failure"] == "environment_incompatible" and
                            report["hook_state"] == "not_installed" and
                            report["recording"] == "unavailable" and
                            report["storage"] == "not_implemented", "report_mismatch")
                finally:
                    plugin.on_plugin_unload()
                unload(sdk.importer, directory.name)
                print("PASS route-only archive import, inert lifecycle, safe host refusal and report", iteration + 1)
        finally:
            sdk.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apk", required=True, type=Path)
    parser.add_argument("--archive", required=True, type=Path)
    args = parser.parse_args()
    try:
        verify(args.apk, args.archive)
    except Exception as exc:
        print("FAIL route SDK:", error_code(exc), file=sys.stderr)
        sys.exit(1)
    print("PASS exact SDK importer; Android routing NOT VERIFIED")
