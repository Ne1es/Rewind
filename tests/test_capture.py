import unittest
from dataclasses import replace
from plugin.src.capture_adapter import PublicationIdentity, PublicationProof, verified_snapshot, CaptureAdapter
from plugin.src.rewind_core import Snapshot


class CaptureBoundaryTests(unittest.TestCase):
    def test_only_all_positive_proof_passes(self):
        snap=Snapshot('a','d','m','e','personal','message','title','sender','test',1000,'1')
        proof=PublicationProof(True,True,True,True,True,False,False,False,False,True,
                               PublicationIdentity.from_snapshot(snap)).bind_snapshot(snap)
        self.assertIs(verified_snapshot(snap,proof),snap)
        for field in proof.__dataclass_fields__:
            with self.subTest(field=field):
                self.assertIsNone(verified_snapshot(snap,replace(proof,**{field:None})))
                self.assertIsNone(verified_snapshot(snap,replace(proof,**{field:not getattr(proof,field)})))
                if field not in ("identity","captured"):
                    self.assertIsNone(verified_snapshot(snap,replace(proof,**{field:int(getattr(proof,field))})))

    def test_identity_is_required_and_bound_to_every_publication_field(self):
        snap=Snapshot('a','d','m','e','personal','message','title','sender','test',1000,'1')
        identity=PublicationIdentity.from_snapshot(snap)
        proof=PublicationProof(True,True,True,True,True,False,False,False,False,True,identity)
        materialized=proof.materialize('title','sender','test')
        self.assertEqual(materialized.captured,snap)
        self.assertIs(verified_snapshot(materialized.captured,materialized),materialized.captured)
        self.assertIsNone(verified_snapshot(snap,materialized))
        self.assertIsNone(verified_snapshot(materialized.captured,proof))
        self.assertIsNone(materialized.bind_snapshot(materialized.captured))
        bound=proof.bind_snapshot(snap)
        for field,value in (('account','b'),('dialog','other'),('message','m2'),('event','e2'),
                            ('category','group'),('kind','reply'),('published_ms',1001),
                            ('revision','2'),('archived',True)):
            with self.subTest(field=field):
                changed=replace(snap,**{field:value})
                self.assertIsNone(verified_snapshot(changed,bound))
                self.assertIsNone(verified_snapshot(changed,replace(bound,captured=changed)))
                self.assertIsNone(proof.bind_snapshot(changed))
        self.assertIsNone(verified_snapshot(replace(snap,text="different"),bound))
        for field,value in (('account',''),('dialog',None),('message',123),('event',''),
                            ('category','unknown'),('kind',[]),('published_ms',0),
                            ('published_ms',True),('published_ms',253402300800000),
                            ('revision',''),('archived',1),('event','x'*257),
                            ('dialog','\ud800')):
            with self.subTest(field=field):
                invalid=replace(proof,identity=replace(identity,**{field:value}))
                self.assertFalse(invalid.permits())
                self.assertIsNone(invalid.materialize('title','sender','test'))
        self.assertIsNone(proof.materialize('title','sender',None))
        self.assertIsNone(proof.materialize('title','sender','x'*32769))

    def test_proof_subclass_cannot_override_validation(self):
        class FakeProof(PublicationProof):
            def permits(self):
                return True
        snap=Snapshot('a','d','m','e','personal','message','title','sender','test',1000,'1')
        identity=PublicationIdentity.from_snapshot(snap)
        proof=FakeProof(False,False,False,False,False,True,True,True,True,False,
                        identity=identity,captured=snap)
        self.assertTrue(identity.valid())
        self.assertIs(proof.captured,snap)
        self.assertTrue(proof.permits())
        self.assertFalse(PublicationProof.permits(proof))
        self.assertIsNone(verified_snapshot(snap,proof))

    def test_adapter_does_not_invent_hooks(self):
        received=[]
        adapter=CaptureAdapter(None,received.append)
        self.assertEqual(adapter.start(),'blocked_capture_binding')
        adapter.stop()
        self.assertEqual(received,[])
