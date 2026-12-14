"""Check reproducible package boundaries, not Android installation."""
import importlib.util
import ast
import json
import tempfile
import unittest
import zipfile
from pathlib import Path


class BuildTests(unittest.TestCase):
    def test_deterministic_and_distinct_builds(self):
        root=Path(__file__).resolve().parents[1]
        spec=importlib.util.spec_from_file_location("rewind_packager",root/"scripts/build.py")
        build=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        with tempfile.TemporaryDirectory() as tmp:
            tmp=Path(tmp)
            for qa in (False,True):
                first,second=tmp/(str(qa)+"a.elyx"),tmp/(str(qa)+"b.elyx")
                build.build(first,qa=qa)
                build.build(second,qa=qa)
                self.assertEqual(first.read_bytes(),second.read_bytes())
                with zipfile.ZipFile(first) as archive:
                    self.assertIsNone(archive.testzip())
                    expected=set(build.FILES)-{"plugin/src/android_capture.py"}
                    if qa:
                        expected.remove("plugin/src/active_notifications.py")
                        expected.remove("plugin/src/published_metadata.py")
                    self.assertEqual(set(archive.namelist()),expected)
                    meta=json.loads(archive.read("plugin/meta.json"))
                    self.assertEqual(meta["id"],"rewind_qa" if qa else "rewind")
                    self.assertEqual(meta["version"],"1.0.0")
                    config={}
                    exec(archive.read("plugin/src/rewind_build.py"),config)
                    self.assertIs(config["QA_BUILD"],qa)
                    self.assertEqual(config["STORAGE_DIRECTORY"],"rewind-qa" if qa else "rewind")
                    self.assertEqual(config["KEY_NAMESPACE"],"rewind.qa.v1" if qa else "rewind.v1")
                    self.assertNotIn("plugin/src/android_capture.py",archive.namelist())
                    self.assertEqual("plugin/src/active_notifications.py" in archive.namelist(),not qa)
            self.assertNotEqual((tmp/"Truea.elyx").read_bytes(),(tmp/"Falsea.elyx").read_bytes())
            bound=tmp/"bound.elyx"
            build.build(bound,qa=True,qa_pairs=(("123","456"),))
            with zipfile.ZipFile(bound) as archive:
                config={}
                exec(archive.read("plugin/src/rewind_build.py"),config)
                self.assertEqual(config["QA_ALLOWED_PAIRS"],(("123","456"),))
                self.assertIn("plugin/src/android_capture.py",archive.namelist())
                self.assertNotIn("plugin/src/active_notifications.py",archive.namelist())
            with self.assertRaises(ValueError):
                build.build(tmp/"invalid.elyx",qa_pairs=(("123","456"),))
            with self.assertRaises(ValueError):
                build.build(tmp/"invalid-manual.elyx",manual=True)
            first,second=tmp/"manual1.elyx",tmp/"manual2.elyx"
            build.build(first,qa=True,manual=True)
            build.build(second,qa=True,manual=True)
            self.assertEqual(first.read_bytes(),second.read_bytes())
            with zipfile.ZipFile(first) as archive:
                self.assertIn(build.MANUAL_SOURCE,archive.namelist())
                original=(root/build.MANUAL_SOURCE).read_bytes()
                self.assertEqual(archive.read(build.MANUAL_SOURCE),
                    original.replace(b'"Rewind 1.0.0 manual QA r6"',b'"Rewind 1.0.0 manual QA r9"',1))
                self.assertNotIn("plugin/src/android_capture.py",archive.namelist())
                self.assertNotIn("plugin/src/active_notifications.py",archive.namelist())
                self.assertEqual(archive.read(build.SELFTEST_SOURCE),(root/build.SELFTEST_SOURCE).read_bytes())
                model={}
                exec(archive.read(build.ROUTE_MODEL_SOURCE),model)
                self.assertEqual({name for name in model["AndroidRouteBoundary"].__dict__ if not name.startswith("__")},{"classify"})
                self.assertEqual(archive.read(build.ROUTE_MODEL_SOURCE),
                                 build.synthetic_route_model((root/build.ROUTE_MODEL_SOURCE).read_bytes()))
                source_tree=ast.parse((root/build.ROUTE_MODEL_SOURCE).read_bytes())
                model_tree=ast.parse(archive.read(build.ROUTE_MODEL_SOURCE))
                original_classifier=next(node for node in source_tree.body[-1].body
                                         if isinstance(node,ast.FunctionDef) and node.name=="classify")
                self.assertEqual(ast.dump(model_tree.body[-1].body[0]),ast.dump(original_classifier))
                self.assertEqual([ast.dump(node) for node in model_tree.body[:-1]],
                                 [ast.dump(node) for node in source_tree.body[:-1]])
                with self.assertRaises(ValueError):
                    build.synthetic_route_model((root/build.ROUTE_MODEL_SOURCE).read_bytes().replace(b"import json",b"import android"))
                config={}
                exec(archive.read("plugin/src/rewind_build.py"),config)
                self.assertTrue(config["MANUAL_QA"])
                self.assertTrue(config["QA_BUILD"])
                self.assertEqual(config["QA_ALLOWED_PAIRS"],())
            with zipfile.ZipFile(tmp/"Falsea.elyx") as archive:
                self.assertNotIn(build.MANUAL_SOURCE,archive.namelist())
                self.assertNotIn(build.SELFTEST_SOURCE,archive.namelist())
                self.assertNotIn(build.ROUTE_MODEL_SOURCE,archive.namelist())
