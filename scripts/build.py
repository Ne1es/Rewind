"""Reproducible, source-only Elyx archive; no host or private inputs."""
import argparse
import ast
import hashlib
import json
import zipfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SOURCES=("active_notifications.py","published_metadata.py","android_capture.py","android_integration.py","android_security.py","capture_adapter.py","main.py","rewind_build.py",
         "rewind_backup.py","rewind_controller.py","rewind_core.py","rewind_ui.py","rewind_drawer.py")
MANUAL_SOURCE="plugin/src/qa_diagnostics.py"
MANUAL_BUILD_ID="Rewind 1.0.0 manual QA r9"
SELFTEST_SOURCE="plugin/src/qa_selftest.py"
ROUTE_MODEL_SOURCE="plugin/src/route_qa.py"
FILES=("refmap.json","plugin/meta.json",*("plugin/src/"+name for name in SOURCES))


def synthetic_route_model(source):
    """Ship the exact pure probe and classifier, never its Android hook adapter."""
    text=source.decode("utf-8")
    tree=ast.parse(text,feature_version=(3,11))
    boundary=tree.body[-1]
    if not isinstance(boundary,ast.ClassDef) or boundary.name!="AndroidRouteBoundary" or boundary.bases or boundary.decorator_list:
        raise ValueError("unexpected_route_boundary")
    methods=[node for node in boundary.body if isinstance(node,ast.FunctionDef) and node.name=="classify"]
    if len(methods)!=1 or methods[0].decorator_list:
        raise ValueError("unexpected_route_classifier")
    classifier=methods[0]
    lines=text.splitlines(keepends=True)
    model="".join(lines[:boundary.lineno-1])+"class AndroidRouteBoundary:\n"+"".join(lines[classifier.lineno-1:classifier.end_lineno])
    parsed=ast.parse(model,feature_version=(3,11))
    if len(parsed.body[-1].body)!=1 or parsed.body[-1].body[0].name!="classify":
        raise ValueError("unexpected_route_model")
    # Fail the build rather than accidentally reintroducing a native import.
    for node in ast.walk(parsed):
        if isinstance(node,ast.Import):
            if not all(alias.name in {"json","threading","time"} for alias in node.names):
                raise ValueError("route_model_import")
        if isinstance(node,ast.ImportFrom):
            raise ValueError("route_model_import")
        if isinstance(node,ast.Attribute) and node.attr in {"hook_method","unhook_method","getActiveNotifications","getDeclaredMethod","getDeclaredField"}:
            raise ValueError("route_model_native_call")
    return model.encode("utf-8")


def build(path, *, qa=False, qa_pairs=(), manual=False):
    metadata=json.loads((ROOT/"plugin/meta.json").read_text())
    refs=json.loads((ROOT/"refmap.json").read_text())
    assert metadata["id"]=="rewind" and metadata["version"]=="1.0.0" and not metadata["requirements"]
    assert refs=={"metainfo":"plugin/meta.json","main":"plugin/src/main.py"}
    payload={name:(ROOT/name).read_bytes() for name in FILES}
    assert b"QA_BUILD = False\n" in payload["plugin/src/rewind_build.py"]
    if qa_pairs and not qa:
        raise ValueError("qa_pairs_require_qa")
    if manual and not qa:
        raise ValueError("manual_requires_qa")
    qa_pairs=tuple(sorted(set(tuple(pair) for pair in qa_pairs)))
    if len(qa_pairs)>8 or any(len(pair)!=2 or any(not isinstance(x,str) or not x.isascii() or not x.isdecimal() or not 0<int(x)<2**63 for x in pair) or pair[0]==pair[1] for pair in qa_pairs):
        raise ValueError("invalid_qa_pairs")
    if qa:
        metadata.update(id="rewind_qa",name="Rewind QA",description="Experimental isolated test build. Only controlled REWIND_QA_ messages; not a release.")
        payload["plugin/meta.json"]=(json.dumps(metadata,indent=2)+"\n").encode()
        payload["plugin/src/rewind_build.py"]=payload["plugin/src/rewind_build.py"].replace(b"QA_BUILD = False\n",b"QA_BUILD = True\n",1)
        payload["plugin/src/rewind_build.py"]=payload["plugin/src/rewind_build.py"].replace(b"QA_ALLOWED_PAIRS = ()",("QA_ALLOWED_PAIRS = "+repr(qa_pairs)).encode(),1)
    if manual:
        payload["plugin/src/rewind_build.py"]=payload["plugin/src/rewind_build.py"].replace(b"MANUAL_QA = False\n",b"MANUAL_QA = True\n",1)
        payload[MANUAL_SOURCE]=(ROOT/MANUAL_SOURCE).read_bytes()
        # Generate the product QA marker just like the build flags. Leave the
        # shared diagnostic helper byte-identical for frozen Route QA rev. 2.
        original=b'"Rewind 1.0.0 manual QA r6"'
        assert payload[MANUAL_SOURCE].count(original)==1
        payload[MANUAL_SOURCE]=payload[MANUAL_SOURCE].replace(
            original,json.dumps(MANUAL_BUILD_ID).encode("ascii"),1)
        ast.parse(payload[MANUAL_SOURCE].decode(),filename=MANUAL_SOURCE,feature_version=(3,11))
        if not qa_pairs:
            metadata["description"]="Synthetic self-test and isolated QA journal. Live capture unavailable; not a release."
            payload["plugin/meta.json"]=(json.dumps(metadata,indent=2)+"\n").encode()
            payload[SELFTEST_SOURCE]=(ROOT/SELFTEST_SOURCE).read_bytes()
            ast.parse(payload[SELFTEST_SOURCE].decode(),filename=SELFTEST_SOURCE,feature_version=(3,11))
            payload[ROUTE_MODEL_SOURCE]=synthetic_route_model((ROOT/ROUTE_MODEL_SOURCE).read_bytes())
    for name in SOURCES:
        ast.parse(payload["plugin/src/"+name].decode(),filename=name,feature_version=(3,11))
    if not qa_pairs:
        del payload["plugin/src/android_capture.py"]
    if qa:
        del payload["plugin/src/active_notifications.py"]
        del payload["plugin/src/published_metadata.py"]
    path.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(path,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=9) as archive:
        for name in sorted(payload):
            entry=zipfile.ZipInfo(name,date_time=(1980,1,1,0,0,0))
            entry.create_system=3
            entry.external_attr=0o100644<<16
            entry.compress_type=zipfile.ZIP_DEFLATED
            archive.writestr(entry,payload[name],compress_type=zipfile.ZIP_DEFLATED,compresslevel=9)
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert sorted(archive.namelist())==sorted(payload)
        for name in payload:
            assert archive.read(name)==payload[name]
    print(hashlib.sha256(path.read_bytes()).hexdigest(),path)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("output",type=Path)
    parser.add_argument("--qa",action="store_true",help="Build isolated experimental QA archive, not a release")
    parser.add_argument("--manual-qa",action="store_true",help="Manual QA diagnostics; requires --qa")
    parser.add_argument("--qa-pair",nargs=2,action="append",default=[],metavar=("ACCOUNT_ID","PEER_ID"),help="Explicit controlled account/peer; no capture without a pair")
    args=parser.parse_args()
    build(args.output,qa=args.qa,qa_pairs=args.qa_pair,manual=args.manual_qa)
