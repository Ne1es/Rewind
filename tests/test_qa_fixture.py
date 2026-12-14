import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location("qa_fixture",Path(__file__).resolve().parents[1]/"scripts/qa_fixture.py")
fixture=importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class FixtureTests(unittest.TestCase):
    def test_fixture_is_encrypted_qa_only_and_counts_match(self):
        pair=("123","456")
        rows=fixture.rows_for(pair,0,100,1700000000000,"1")
        blob=fixture.encode(rows,"qa-password",fixture.Backend(),qa=True)
        self.assertNotIn(b"REWIND_QA_FIXTURE",blob)
        with self.assertRaises(fixture.BackupError):
            fixture.decode(blob,"qa-password",fixture.Backend())
        report=fixture.check_rows(fixture.decode(blob,"qa-password",fixture.Backend(),qa=True),{pair},100)
        self.assertEqual((report["count"],report["favorites"],report["viewed"]),(100,10,50))
        self.assertEqual(report["capture_provenance"],"NOT VERIFIED")

    def test_check_refuses_wrong_scope_duplicates_and_unmarked(self):
        pair=("123","456")
        rows=fixture.rows_for(pair,0,1,1700000000000,"1")
        for bad,pairs,count in ((rows,{("123","789")},1),(rows*2,{pair},2),
                                ([dict(rows[0],text="ordinary")],{pair},1),(rows,{pair},2)):
            with self.assertRaises(ValueError):
                fixture.check_rows(bad,pairs,count)
