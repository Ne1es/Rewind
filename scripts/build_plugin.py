"""Build the real single-source .plugin format for the legacy SDK engine."""
import argparse
import ast
import hashlib
import io
import tokenize
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = ("rewind_build", "rewind_core", "capture_adapter",
           "android_security", "android_integration", "active_notifications", "published_metadata",
           "rewind_controller", "rewind_ui", "rewind_drawer", "main")


def build(path):
    metadata = json.loads((ROOT / "plugin/meta.json").read_text())
    if metadata["id"] != "rewind" or metadata["requirements"]:
        raise ValueError("unexpected product metadata")
    sources = {}
    for name in PRODUCT:
        source = (ROOT / "plugin/src" / (name + ".py")).read_text()
        tree = ast.parse(source, feature_version=(3, 11))
        # The editable sources stay unchanged. Normalize the embedded
        # installer sources, proving that comments/formatting alone changed.
        normalized = ast.unparse(tree) + "\n"
        # Reduce indentation only outside multiline string literals. Python
        # allows one-space indent levels; the AST comparison is authoritative.
        literal_lines = set()
        for token in tokenize.generate_tokens(io.StringIO(normalized).readline):
            if token.type == tokenize.STRING and token.start[0] != token.end[0]:
                literal_lines.update(range(token.start[0] + 1, token.end[0] + 1))
        lines = []
        for number, line in enumerate(normalized.splitlines(keepends=True), 1):
            if number not in literal_lines:
                indent = len(line) - len(line.lstrip(" "))
                line = " " * (indent // 4) + line[indent:]
            lines.append(line)
        compact = "".join(lines)
        if ast.dump(tree) != ast.dump(ast.parse(compact, feature_version=(3, 11))):
            raise ValueError("source normalization changed semantics: " + name)
        sources[name] = compact
    if "QA_BUILD = False\n" not in sources["rewind_build"]:
        raise ValueError("not a product build")
    fields = {key: metadata[key] for key in ("id", "name", "version", "author", "description", "app_version", "sdk_version")}
    fields["icon"] = "msg_recent"
    fields["requirements"] = []
    header = "# Rewind single-file plugin; generated from the source distribution.\n"
    header += "\n".join(f"__{key}__ = {value!r}" for key, value in fields.items()) + "\n\n"
    runtime = (ROOT / "scripts/legacy_bundle.py").read_text()
    # Real Python source format, independently syntax- and AST-checked.
    payload = "\n_bundle_sources = {\n" + "".join(f"    {name!r}: {source!r},\n" for name, source in sources.items()) + "}\n"
    entry = '''
_bundle = _Bundle(_bundle_sources, __file__, __id__)

# The legacy engine imports rewind.py, then discovers this subclass.
# It evicts that module on disable/reload; each import owns a fresh bundle.
try:
    class RewindPlugin(_bundle.load("main").RewindPlugin):
        def on_plugin_unload(self):
            try:
                super().on_plugin_unload()
            finally:
                _bundle.release()
except BaseException:
    _bundle.release()
    raise
'''
    text = header + runtime + payload + entry
    ast.parse(text, feature_version=(3, 11))
    path = Path(path)
    if path.suffix != ".plugin":
        raise ValueError("expected .plugin extension")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(hashlib.sha256(path.read_bytes()).hexdigest(), path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
