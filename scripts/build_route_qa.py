"""Build a separate source-only diagnostic, with no capture or journal code."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "plugin/src/main.py": "plugin/src/route_main.py",
    "plugin/src/route_qa.py": "plugin/src/route_qa.py",
    "plugin/src/qa_diagnostics.py": "plugin/src/qa_diagnostics.py",
}


def build(path):
    metadata = json.loads((ROOT / "plugin/meta.json").read_text())
    metadata.update(id="rewind_route_qa", name="Rewind Route QA",
                    description="Opt-in metadata-only routing diagnostics; no content access or journal. Not a release.")
    payload = {name: (ROOT / source).read_bytes() for name, source in SOURCES.items()}
    for name, data in payload.items():
        ast.parse(data.decode(), filename=name, feature_version=(3, 11))
    payload["plugin/meta.json"] = (json.dumps(metadata, indent=2) + "\n").encode()
    payload["refmap.json"] = (ROOT / "refmap.json").read_bytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(payload):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, payload[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert sorted(archive.namelist()) == sorted(payload)
        assert all(archive.read(name) == data for name, data in payload.items())
    print(hashlib.sha256(path.read_bytes()).hexdigest(), path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
