import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from dataclasses import replace
from unittest.mock import Mock, patch

from test_core import TestCrypto
from plugin.src.capture_adapter import PublicationIdentity, PublicationProof, verified_snapshot
from plugin.src.rewind_controller import JournalController, OperationError
from plugin.src.rewind_core import Repository, Snapshot, StorageBusy


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.crypto=TestCrypto()
        self.active="a"
        self.eligible=("a","b")
        self.events=queue.Queue()
        self.ctrl=JournalController(
            lambda:(Path(self.tmp.name)/"history.sqlite",self.crypto),
            lambda:(self.active,self.eligible), self.events.put,
            capture_status="verified")
        self.ctrl.open_session()
        self.snap=Snapshot(account="a",dialog="d",message="1",event="e",
                           category="personal",kind="message",title="Synthetic",
                           sender="",text="SYNTHETIC_ёж",published_ms=int(time.time()*1000),revision="1")
        self.proof=PublicationProof(True,True,True,True,True,False,False,False,False,True,
                                    PublicationIdentity.from_snapshot(self.snap)).bind_snapshot(self.snap)
        self.call("state")

    def tearDown(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        self.tmp.cleanup()

    def call(self,op,params=None):
        results=[]
        self.ctrl.request(op,params or {},results.append)
        deadline=time.monotonic()+3
        while not results:
            self.events.get(timeout=max(0.01,deadline-time.monotonic()))()
        return results[0]

    def enable(self):
        self.assertTrue(self.call("settings",{"patch":{"consent":True,"recording":True,"accounts":["a","b"]}})["ok"])

    def submit(self, snapshot=None):
        snap=self.snap if snapshot is None else snapshot
        ticket=self.ctrl.capture_ticket(snap.account,snap.dialog,snap.category,snap.archived)
        proof=replace(self.proof,identity=PublicationIdentity.from_snapshot(snap),captured=None).bind_snapshot(snap)
        return self.ctrl.submit(snap,proof,ticket)

    def gate(self, account="a", dialog="d", category="personal", archived=False):
        return self.ctrl.allows_capture(account,dialog,category,archived)

    def block_worker(self):
        entered,release=threading.Event(),threading.Event()
        original=self.ctrl._operate
        def block(*args):
            if args[2]=="stats":
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test_timeout")
            return original(*args)
        self.ctrl._operate=block
        self.addCleanup(release.set)
        self.ctrl.request("stats",{},lambda _:None)
        self.assertTrue(entered.wait(3))
        return release

    def test_consent_scope_and_switch(self):
        self.assertFalse(self.submit())
        self.assertEqual(self.call("query")["data"]["total"],0)
        self.enable()
        self.assertTrue(self.submit())
        self.assertTrue(self.submit(replace(self.snap,account="b")))
        self.assertEqual(self.call("query")["data"]["total"],1)
        self.assertEqual(self.call("query",{"all_accounts":True})["data"]["total"],2)
        self.assertFalse(self.call("query",{"account":"b"})["ok"])
        self.active="b"
        rows=self.call("query")["data"]["rows"]
        self.assertEqual([r["account"] for r in rows],["b"])

    def test_remove_last_eligible_selection_persists_stop(self):
        self.enable()
        self.assertTrue(self.submit())
        self.assertEqual(self.call("query")["data"]["total"],1)
        # The second account is still selected, but no longer eligible.
        self.eligible=("a",)
        self.call("state")
        state=self.call("settings",{"patch":{"accounts":["b"]}})["data"]
        self.assertFalse(state["policy"]["recording"])
        self.assertFalse(self.gate())
        state=self.call("settings",{"patch":{"accounts":["a","b"]}})["data"]
        # The logged-out account cannot be re-added, but can remain selected.
        self.assertFalse(state["policy"]["recording"])
        self.assertFalse(self.submit())
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        repo=Repository(Path(self.tmp.name)/"history.sqlite",self.crypto)
        try:
            self.assertFalse(repo.get_settings()["policy"]["recording"])
            self.assertEqual(repo.count(),1)
        finally:
            repo.close()

    def test_deferred_worker_wait_can_be_cancelled(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        self.eligible=("a",)
        self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"deferred.sqlite",self.crypto),
            lambda:(self.active,self.eligible),self.events.put,
            allow_experimental_capture=True,qa_pairs=(("a","d"),))
        source=Mock()
        source.start.side_effect=["blocked_capture_worker","experimental_capture_binding"]
        source.stop.return_value="stopped"
        source.restart_ready.return_value=False
        self.ctrl.defer_experimental_capture(source)
        self.ctrl.open_session()
        self.call("state")
        state=self.call("settings",{"patch":{"consent":True,"recording":True,"accounts":["a"]}})["data"]
        self.assertEqual(state["capture_status"],"blocked_capture_worker")
        self.assertTrue(state["policy"]["recording"])
        self.assertTrue(state["capture_available"])
        self.assertFalse(self.gate())
        context=self.ctrl.account_context()
        self.assertEqual(self.ctrl.capture_presentation(context),
                         ("blocked_capture_worker",True,True,True))
        for _ in range(3):
            self.call("state")
        source.start.assert_called_once()
        state=self.call("settings",{"patch":{"recording":False,"consent":False}})["data"]
        self.assertFalse(state["policy"]["recording"])
        self.assertEqual(self.ctrl.capture_presentation(context),
                         ("blocked_capture_worker",True,False,True))
        source.restart_ready.return_value=True
        deadline=time.monotonic()+3
        while self.call("state")["data"]["capture_status"]!="experimental_capture_ready":
            self.assertLess(time.monotonic(),deadline)
        source.start.assert_called_once()
        self.assertFalse(self.gate())
        self.assertEqual(self.ctrl.capture_presentation(context),
                         ("experimental_capture_ready",True,False,True))
        state=self.call("settings",{"patch":{"consent":True,"recording":True}})["data"]
        self.assertEqual(state["capture_status"],"experimental_capture_binding")
        self.assertTrue(self.gate())
        self.assertEqual(source.start.call_count,2)
        self.assertEqual(self.ctrl.capture_presentation(context),
                         ("experimental_capture_binding",True,True,True))

    def test_capture_presentation_is_scope_bound_and_does_not_enqueue(self):
        self.enable()
        context=self.ctrl.account_context()
        with self.ctrl._mutex:
            provider=Mock(side_effect=AssertionError("unexpected account lookup"))
            with patch.object(self.ctrl,"_account_provider",provider), patch.object(self.ctrl._queue,"put_nowait",side_effect=AssertionError("unexpected request")):
                self.assertEqual(self.ctrl.capture_presentation(context),("verified",True,True,True))
                self.assertIsNone(self.ctrl.capture_presentation((*context[:3],context[3]+1)))
                provider.assert_not_called()
        self.ctrl.close_session()
        self.assertIsNone(self.ctrl.capture_presentation(context))

    def test_selected_qa_peer_without_receiver_does_not_keep_recording(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        self.eligible=("a","b")
        self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"deferred.sqlite",self.crypto),
            lambda:(self.active,self.eligible),self.events.put,
            allow_experimental_capture=True,qa_pairs=(("a","b"),))
        source=Mock()
        source.start.return_value="experimental_capture_binding"
        source.stop.return_value="stopped"
        self.ctrl.defer_experimental_capture(source)
        self.ctrl.open_session()
        self.call("state")
        self.enable()
        state=self.call("settings",{"patch":{"accounts":["b"]}})["data"]
        self.assertFalse(state["policy"]["recording"])
        self.assertFalse(state["capture_selection_available"])
        source.stop.assert_called_once()
        state=self.call("settings",{"patch":{"accounts":["a","b"]}})["data"]
        self.assertTrue(state["capture_selection_available"])
        self.assertFalse(state["policy"]["recording"])
        self.assertFalse(self.gate(dialog="b"))
        source.start.assert_called_once()

    def test_deferred_scope_provider_failure_is_latched(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        self.eligible=("a",)
        self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"deferred.sqlite",self.crypto),
            lambda:(self.active,self.eligible),self.events.put,
            allow_experimental_capture=True,qa_pairs=(("a","d"),))
        source=Mock()
        source.start.return_value="experimental_capture_binding"
        source.stop.return_value="stopped"
        self.ctrl.defer_experimental_capture(source)
        self.ctrl.open_session()
        self.call("state")
        self.assertTrue(self.call("settings",{"patch":{"consent":True,"recording":True,"accounts":["a"]}})["ok"])
        with self.ctrl._mutex:
            old=self.ctrl.capture_ticket("a","d","personal",False)
            self.assertIsNotNone(old)
            self.ctrl._account_provider=Mock(side_effect=RuntimeError("unavailable"))
            self.assertFalse(self.gate())
            self.ctrl._account_provider=lambda:(self.active,self.eligible)
            self.ctrl.account_context()
            self.assertFalse(self.gate())
            self.assertFalse(self.ctrl.capture_ticket_valid(old,"a","d","personal",False))
        deadline=time.monotonic()+3
        while self.call("state")["data"]["capture_status"]!="manual_account_blocked":
            self.assertLess(time.monotonic(),deadline)
        self.assertFalse(self.call("state")["data"]["policy"]["recording"])
        self.assertFalse(self.call("settings",{"patch":{"recording":True}})["ok"])
        source.start.assert_called_once()
        source.stop.assert_called_once()

    def test_destructive_confirmation(self):
        self.enable()
        self.submit()
        row=self.call("query")["data"]["rows"][0]
        self.assertFalse(self.call("delete",{"ids":[row["id"]]})["ok"])
        self.assertFalse(self.call("clear")["ok"])
        self.assertEqual(self.call("query")["data"]["total"],1)
        self.assertEqual(self.call("delete",{"ids":[row["id"]],"confirmed":True})["data"]["changed"],1)

    def test_stale_callback_not_delivered(self):
        self.enable()
        self.submit()
        old=[]
        self.ctrl.request("query",{},old.append)
        callback=self.events.get(timeout=3)
        self.active="b"
        callback()
        self.assertEqual(old,[])
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_cancel_queries_invalidates_results_without_cancelling_other_ui_work(self):
        self.enable()
        self.submit()
        old=[]
        self.ctrl.request("query",{},old.append)
        callback=self.events.get(timeout=3)
        state=[]
        self.ctrl.request("state",{},state.append)
        state_callback=self.events.get(timeout=3)
        self.ctrl.cancel_queries()
        callback()
        state_callback()
        self.assertEqual(old,[])
        self.assertTrue(state[0]["ok"])
        self.assertTrue(self.gate())
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_logged_out_data_remains_deletable_after_deselect(self):
        self.enable()
        self.assertTrue(self.submit(replace(self.snap,account="b")))
        self.call("state")
        self.assertTrue(self.call("settings",{"patch":{"accounts":["a"]}})["ok"])
        self.eligible=("a",)
        self.assertEqual(self.call("state")["data"]["inactive_accounts"],["b"])
        self.assertFalse(self.call("clear_inactive",{"inactive":"b"})["ok"])
        self.assertEqual(self.call("clear_inactive",{"inactive":"b","confirmed":True})["data"]["changed"],1)
        self.assertEqual(self.call("state")["data"]["inactive_accounts"],[])

    def test_last_logout_cleanup_requires_one_shot_device_auth(self):
        self.enable()
        self.assertTrue(self.submit())
        self.assertTrue(self.submit(replace(self.snap,account="b")))
        self.assertEqual(self.call("query",{"all_accounts":True})["data"]["total"],2)
        self.active=None
        self.eligible=()
        state=self.call("state")["data"]
        self.assertTrue(state["local_cleanup_available"])
        self.assertNotIn("inactive_accounts",state)
        self.assertNotIn("count",state)
        self.assertFalse(self.call("query")["ok"])
        self.assertFalse(self.call("auth_clear_inactive",{"confirmed":True})["ok"])
        with self.assertRaises(OperationError):
            self.ctrl.begin_auth()
        token=self.ctrl.begin_auth(cleanup=True)
        results=[]
        self.ctrl.complete_auth(token,False,results.append)
        self.events.get(timeout=3)()
        self.assertFalse(results[0]["ok"])
        self.assertTrue(self.call("state")["data"]["local_cleanup_available"])
        token=self.ctrl.begin_auth(cleanup=True)
        results=[]
        self.ctrl.complete_auth(token,True,results.append)
        self.events.get(timeout=3)()
        self.assertTrue(results[0]["ok"])
        self.assertFalse(results[0]["data"]["local_cleanup_available"])
        results=[]
        self.ctrl.complete_auth(token,True,results.append)
        self.events.get(timeout=3)()
        self.assertFalse(results[0]["ok"])
        self.active="a"
        self.eligible=("a","b")
        self.assertEqual(self.call("query",{"all_accounts":True})["data"]["total"],0)

    def test_unknown_account_state_never_authorizes_cleanup(self):
        self.enable()
        self.assertTrue(self.submit())
        self.call("state")
        original=self.ctrl._account_provider
        def unavailable():
            raise RuntimeError("provider unavailable")
        self.ctrl._account_provider=unavailable
        self.assertFalse(self.call("state")["data"].get("local_cleanup_available",False))
        with self.assertRaises(OperationError):
            self.ctrl.begin_auth(cleanup=True)
        self.ctrl._account_provider=original
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_account_context_changes_on_empty_knownness_and_invalidates_auth(self):
        self.enable()
        self.assertTrue(self.submit())
        self.call("state")
        self.active=None
        self.eligible=()
        original=self.ctrl._account_provider
        def unavailable():
            raise RuntimeError("provider unavailable")
        self.ctrl._account_provider=unavailable
        unknown=self.ctrl.account_context()
        self.assertEqual(unknown[:3],(None,(),False))
        state=self.call("state")["data"]
        self.assertFalse(state["account_state_known"])
        self.assertEqual(state["account_revision"],unknown[3])
        self.ctrl._account_provider=original
        known=self.ctrl.account_context()
        self.assertEqual(known[:3],(None,(),True))
        self.assertNotEqual(known[3],unknown[3])
        state=self.call("state")["data"]
        self.assertTrue(state["local_cleanup_available"])
        self.assertEqual(state["account_revision"],known[3])
        token=self.ctrl.begin_auth(cleanup=True)
        self.ctrl._account_provider=unavailable
        self.assertEqual(self.ctrl.account_context()[:3],(None,(),False))
        self.assertFalse(self.call("state")["data"].get("local_cleanup_available",False))
        self.ctrl._account_provider=original
        results=[]
        self.ctrl.complete_auth(token,True,results.append)
        self.events.get(timeout=3)()
        self.assertFalse(results[0]["ok"])
        self.assertTrue(self.call("state")["data"]["local_cleanup_available"])

    def test_auth_rejects_duplicate_and_stale_result_cannot_consume_replacement(self):
        context=self.ctrl.account_context()
        old=self.ctrl.begin_auth(expected_context=context)
        with self.assertRaises(OperationError):
            self.ctrl.begin_auth(expected_context=context)
        self.ctrl.cancel_auth(old)
        new=self.ctrl.begin_auth(expected_context=context)
        results=[]
        self.ctrl.complete_auth(old,True,results.append)
        self.events.get(timeout=3)()
        self.assertFalse(results[0]["ok"])
        results=[]
        self.ctrl.complete_auth(new,True,results.append)
        self.events.get(timeout=3)()
        self.assertTrue(results[0]["ok"])

    def test_request_expected_context_rejects_same_account_changed_eligible(self):
        expected=self.ctrl.account_context()
        self.eligible=("a",)
        reply=self.call("clear",{"confirmed":True,"expected_context":expected})
        self.assertEqual(reply["error"],"account_scope")

    def test_last_logout_cleanup_cancelled_when_account_returns(self):
        self.enable()
        self.assertTrue(self.submit())
        self.call("state")
        self.active=None
        self.eligible=()
        self.assertTrue(self.call("state")["data"]["local_cleanup_available"])
        token=self.ctrl.begin_auth(cleanup=True)
        self.active="a"
        self.eligible=("a",)
        results=[]
        self.ctrl.complete_auth(token,True,results.append)
        self.events.get(timeout=3)()
        self.assertFalse(results[0]["ok"])
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_storage_writer_busy_is_retried_without_reset(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        attempts=[]
        def storage():
            attempts.append(1)
            if len(attempts)<3:
                raise StorageBusy("writer_busy")
            return Path(self.tmp.name)/"history.sqlite",self.crypto
        self.ctrl=JournalController(storage,lambda:(self.active,self.eligible),self.events.put)
        self.ctrl.open_session()
        self.assertIsNone(self.call("state")["data"]["storage_error"])
        self.assertEqual(len(attempts),3)

    def test_storage_retry_stops_with_controller(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        entered=threading.Event()
        def storage():
            entered.set()
            raise StorageBusy("writer_busy")
        self.ctrl=JournalController(storage,lambda:(self.active,self.eligible),self.events.put)
        self.assertTrue(entered.wait(1))
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(1))

    def test_search_filter_invalidated_on_background_and_account_switch(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        repositories=[]
        def track(*args):
            repo=Repository(*args)
            repositories.append(repo)
            return repo
        with patch("plugin.src.rewind_controller.Repository",side_effect=track):
            self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"history.sqlite",self.crypto),
                lambda:(self.active,self.eligible),self.events.put,capture_status="verified")
            self.ctrl.open_session()
            self.call("state")
        self.enable()
        self.assertTrue(self.submit())
        self.assertEqual(self.call("query",{"search":"synthetic"})["data"]["total"],1)
        repo=repositories[0]
        self.assertTrue(repo._search_filter.entries)
        self.ctrl.suspend()
        self.call("state")
        self.assertEqual(repo._search_filter.entries,{})
        self.assertIsNone(repo._search_filter.key)
        self.assertEqual(self.call("query",{"search":"synthetic"})["data"]["total"],1)
        self.assertTrue(repo._search_filter.entries)
        self.active="b"
        self.call("state")
        self.assertEqual(repo._search_filter.entries,{})
        self.assertIsNone(repo._search_filter.key)

    def test_lock_requires_auth_and_relocks(self):
        self.assertFalse(self.call("settings",{"patch":{"lock_enabled":True}})["ok"])
        token=self.ctrl.begin_auth(True)
        results=[]
        self.ctrl.complete_auth(token,True,results.append)
        self.events.get(timeout=3)()
        self.assertTrue(results[0]["ok"])
        self.ctrl.suspend()
        self.assertTrue(self.call("state")["data"]["locked"])
        self.assertEqual(self.call("query")["error"],"locked")
        token=self.ctrl.begin_auth()
        results=[]
        self.ctrl.complete_auth(token,False,results.append)
        self.events.get(timeout=3)()
        self.assertFalse(results[0]["ok"])
        self.assertEqual(self.call("query")["error"],"locked")

    def test_no_capture_when_blocked(self):
        self.enable()
        self.ctrl.set_capture_status("blocked_capture_binding")
        self.assertFalse(self.gate())
        self.assertFalse(self.submit())
        self.assertFalse(self.call("state")["data"]["policy"]["recording"])
        self.assertFalse(self.call("settings",{"patch":{"recording":True}})["ok"])
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_requires_proof_for_every_snapshot(self):
        self.enable()
        self.assertFalse(self.ctrl.submit(self.snap))
        self.assertFalse(self.ctrl.submit(self.snap,self.proof))
        ticket=self.ctrl.capture_ticket("a","d","personal",False)
        for field in self.proof.__dataclass_fields__:
            with self.subTest(field=field):
                self.assertFalse(self.ctrl.submit(self.snap,replace(self.proof,**{field:None}),ticket))
                self.assertFalse(self.ctrl.submit(self.snap,replace(self.proof,**{field:not getattr(self.proof,field)}),ticket))
        self.assertTrue(self.submit())
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_ticket_is_bound_to_metadata_and_policy_epoch(self):
        self.enable()
        ticket=self.ctrl.capture_ticket("a","d","personal",False)
        self.assertIsNotNone(ticket)
        self.assertTrue(self.ctrl.capture_ticket_valid(ticket,"a","d","personal",False))
        self.assertFalse(self.ctrl.capture_ticket_valid(ticket,"a","other","personal",False))
        other=replace(self.snap,dialog="other")
        proof=replace(self.proof,identity=PublicationIdentity.from_snapshot(other),captured=None).bind_snapshot(other)
        # A valid proof must reach submit's independent ticket check.
        self.assertIs(verified_snapshot(other,proof),other)
        self.assertFalse(self.ctrl.submit(other,proof,ticket))
        self.assertEqual(self.call("query")["data"]["total"],0)
        other_ticket=self.ctrl.capture_ticket("a","other","personal",False)
        self.assertIsNotNone(other_ticket)
        self.assertTrue(self.ctrl.submit(other,proof,other_ticket))
        result=self.call("query")["data"]
        self.assertEqual(result["total"],1)
        self.assertEqual(result["rows"][0]["dialog"],"other")
        self.assertTrue(self.call("settings",{"patch":{"recording":False}})["ok"])
        self.assertTrue(self.call("settings",{"patch":{"recording":True}})["ok"])
        self.assertFalse(self.ctrl.capture_ticket_valid(ticket,"a","d","personal",False))
        self.assertFalse(self.ctrl.submit(self.snap,self.proof,ticket))
        self.assertTrue(self.submit())
        self.assertEqual(self.call("query")["data"]["total"],2)

    def test_publication_proof_cannot_authorize_another_event_in_same_scope(self):
        self.enable()
        ticket=self.ctrl.capture_ticket("a","d","personal",False)
        self.assertIsNotNone(ticket)
        for field,value in (("message","other"),("event","different"),("revision","2"),
                            ("published_ms",self.snap.published_ms+1),("kind","reply"),
                            ("text","different text for same event")):
            with self.subTest(field=field):
                self.assertFalse(self.ctrl.submit(replace(self.snap,**{field:value}),self.proof,ticket))
        self.assertEqual(self.call("query")["data"]["total"],0)
        self.assertTrue(self.ctrl.submit(self.snap,self.proof,ticket))
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_experimental_status_never_enables_normal_build(self):
        self.ctrl.set_capture_status("experimental_capture_binding")
        self.assertFalse(self.call("settings",{"patch":{"consent":True,"recording":True,"accounts":["a"]}})["ok"])
        self.assertFalse(self.call("state")["data"]["capture_available"])
        self.assertIsNone(self.ctrl.capture_ticket("a","d","personal",False))

    def test_explicit_experimental_build_only_accepts_test_marker(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"qa.sqlite",self.crypto),
            lambda:(self.active,self.eligible),self.events.put,
            capture_status="experimental_capture_binding",allow_experimental_capture=True,qa_pairs=(("a","d"),))
        self.ctrl.open_session()
        self.assertTrue(self.call("state")["data"]["capture_available"])
        self.enable()
        self.assertFalse(self.gate(account="b"))
        self.assertFalse(self.gate(dialog="other"))
        self.assertFalse(self.submit())
        self.assertTrue(self.submit(replace(self.snap,text="REWIND_QA_controlled")))
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_qa_reload_requires_new_consent_but_preserves_history(self):
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        def reopen():
            self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"qa.sqlite",self.crypto),
                lambda:(self.active,self.eligible),self.events.put,
                capture_status="experimental_capture_binding",allow_experimental_capture=True,qa_pairs=(("a","d"),))
            self.ctrl.open_session()
            return self.call("state")["data"]
        reopen()
        self.enable()
        self.assertTrue(self.submit(replace(self.snap,text="REWIND_QA_controlled")))
        self.assertEqual(self.call("query")["data"]["total"],1)
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        state=reopen()
        self.assertFalse(state["policy"]["consent"])
        self.assertFalse(state["policy"]["recording"])
        self.assertFalse(self.gate())
        self.assertEqual(self.call("query")["data"]["total"],1)
        self.enable()
        self.assertTrue(self.gate())

    def test_manual_qa_scope_marker_and_anonymous_saved_counts(self):
        import json
        from plugin.src.qa_diagnostics import Diagnostics
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        diag=Diagnostics({},1)
        self.eligible=("a",)
        self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"manual.sqlite",self.crypto),
            lambda:(self.active,self.eligible),self.events.put,
            capture_status="experimental_capture_binding",allow_experimental_capture=True,
            qa_pairs=(("a","d"),),qa_diagnostics=diag)
        self.ctrl.open_session()
        self.assertTrue(self.call("settings",{"patch":{"consent":True,"recording":True,"accounts":["a"]}})["ok"])
        self.assertFalse(self.submit())
        self.assertTrue(self.submit(replace(self.snap,text="REWIND_QA_PRIVATE_MARKER")))
        self.assertEqual(self.call("query")["data"]["total"],1)
        self.eligible=("a","unexpected_personal_account")
        self.assertFalse(self.gate())
        self.assertFalse(self.call("state")["data"]["capture_available"])
        content=self.ctrl.qa_report()
        self.assertNotIn("unexpected_personal_account",content)
        self.assertNotIn("REWIND_QA_PRIVATE_MARKER",content)
        report=json.loads(content)
        self.assertEqual(report["states"]["account_scope"],"blocked")
        self.assertEqual(report["counters"]["rejected_marker"],1)
        self.assertEqual(report["counters"]["marker_verified"],1)
        self.assertEqual(report["counters"]["saved"],1)
        self.eligible=("a",)
        self.assertTrue(self.gate()) # no intervening UI refresh
        ticket=self.ctrl.capture_ticket("a","d","personal",False)
        self.assertIsNotNone(ticket)
        self.active=None
        self.assertFalse(self.gate())
        self.assertEqual(json.loads(self.ctrl.qa_report())["states"]["account_scope"],"blocked")
        self.active="a"
        self.assertTrue(self.gate())
        self.assertFalse(self.ctrl.capture_ticket_valid(ticket,"a","d","personal",False))
        self.eligible=("a","unexpected_personal_account")
        report=json.loads(self.ctrl.qa_report()) # no prior candidate/UI call
        self.assertEqual(report["states"]["account_scope"],"blocked")
        self.assertEqual(report["states"]["recording"],"off")
        self.eligible=("a",)
        self.ctrl.set_capture_status("verified")
        self.assertFalse(self.gate()) # manual QA never accepts a production status

    def test_manual_qa_stop_intent_and_durable_revocation_diagnostics(self):
        import json
        from plugin.src.qa_diagnostics import Diagnostics
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        diag=Diagnostics({},1)
        self.eligible=("a",)
        self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"stop.sqlite",self.crypto),
            lambda:(self.active,self.eligible),self.events.put,
            capture_status="experimental_capture_binding",allow_experimental_capture=True,
            qa_pairs=(("a","d"),),qa_diagnostics=diag)
        self.ctrl.open_session()
        self.assertTrue(self.call("settings",{"patch":{"consent":True,"recording":True,"accounts":["a"]}})["ok"])
        self.assertTrue(self.gate())
        self.assertTrue(self.call("settings",{"patch":{"recording":False}})["ok"])
        report=json.loads(self.ctrl.qa_report())
        self.assertEqual(report["states"]["recording"],"off")
        self.assertEqual(report["counters"]["recording_stop_requested"],1)
        self.assertEqual(report["counters"]["recording_stop_committed"],1)
        self.assertFalse(self.gate())

    def test_full_queue_revocation_closes_gate_and_persists(self):
        self.enable()
        release=self.block_worker()
        try:
            ticket=self.ctrl.capture_ticket("a","d","personal",False)
            self.assertIsNotNone(ticket)
            for _ in range(128):
                self.ctrl.request("state",{},lambda _:None)
            self.assertTrue(self.ctrl._queue.full())
            self.ctrl.request("settings",{"patch":{"recording":False,"consent":False}},lambda _:None)
            self.assertFalse(self.gate())
            self.assertFalse(self.ctrl.submit(self.snap,self.proof,ticket))
        finally:
            release.set()
        deadline=time.monotonic()+3
        while self.ctrl._emergency_revoke is not None and time.monotonic()<deadline:
            time.sleep(.01)
        self.assertIsNone(self.ctrl._emergency_revoke)
        self.assertFalse(self.call("state")["data"]["policy"]["consent"])

    def test_queued_revoke_survives_background_and_close(self):
        for transition in (self.ctrl.suspend,self.ctrl.close_session):
            with self.subTest(transition=transition.__name__):
                self.enable()
                release=self.block_worker()
                try:
                    self.ctrl.request("settings",{"patch":{"recording":False,"consent":False}},lambda _:None)
                    self.assertFalse(self.gate())
                    transition()
                finally:
                    release.set()
                self.ctrl.open_session()
                self.assertFalse(self.call("state")["data"]["policy"]["recording"])
                self.assertFalse(self.call("state")["data"]["policy"]["consent"])
                self.assertFalse(self.gate())

    def test_graceful_unload_flushes_accepted_revocation(self):
        self.enable()
        release=self.block_worker()
        try:
            self.ctrl.request("settings",{"patch":{"consent":False}},lambda _:None)
            self.assertFalse(self.gate())
            self.ctrl.stop()
        finally:
            release.set()
        self.assertTrue(self.ctrl.join(3))
        self.ctrl=JournalController(lambda:(Path(self.tmp.name)/"history.sqlite",self.crypto),
            lambda:(self.active,self.eligible),self.events.put,capture_status="verified")
        self.ctrl.open_session()
        state=self.call("state")["data"]
        self.assertFalse(state["policy"]["recording"])
        self.assertFalse(state["policy"]["consent"])
        self.assertFalse(self.gate())

    def test_backup_cancel_during_read_prevents_decode_and_commit(self):
        self.enable()
        entered,release=threading.Event(),threading.Event()
        self.ctrl._backup_backend=object()
        self.ctrl._file_writer=lambda *a,**kw:None
        def read(uri,*,cancelled):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("timeout")
            self.assertTrue(cancelled())
            return b"untrusted"
        self.ctrl._file_reader=read
        results=[]
        with patch("plugin.src.rewind_controller.decode") as decode:
            self.ctrl.request("backup_import",{"uri":"content://qa","password":"test-password","confirmed":True},results.append)
            try:
                self.assertTrue(entered.wait(3))
                self.ctrl.cancel_ui_operations()
            finally:
                release.set()
            self.assertEqual(self.call("query")["data"]["total"],0)
            decode.assert_not_called()
        self.assertEqual(results,[])

    def test_backup_cancel_during_write_invalidates_success(self):
        self.enable()
        entered,release=threading.Event(),threading.Event()
        self.ctrl._backup_backend=object()
        self.ctrl._file_reader=lambda *a,**kw:b""
        def write(uri,data,*,cancelled):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("timeout")
            self.assertTrue(cancelled())
        self.ctrl._file_writer=write
        results=[]
        with patch("plugin.src.rewind_controller.encode",return_value=b"ciphertext"):
            self.ctrl.request("backup_export",{"uri":"content://qa","password":"test-password","confirmed":True},results.append)
            try:
                self.assertTrue(entered.wait(3))
                self.ctrl.cancel_ui_operations()
            finally:
                release.set()
            self.assertTrue(self.call("state")["ok"])
        self.assertEqual(results,[])

    def test_metadata_gate_requires_current_policy_and_known_metadata(self):
        self.assertFalse(self.gate())
        self.enable()
        self.assertTrue(self.gate())
        self.assertFalse(self.gate(account="unknown"))
        self.assertFalse(self.gate(dialog=""))
        self.assertFalse(self.gate(category="service"))
        self.assertFalse(self.gate(archived=None))
        self.assertTrue(self.call("settings",{"patch":{"exclude_archived":True,"exclusions":[["a","d"]]}})["ok"])
        self.assertFalse(self.gate())
        self.assertFalse(self.gate(dialog="other",archived=True))
        self.assertTrue(self.gate(dialog="other"))
        self.assertFalse(self.submit())
        self.assertFalse(self.submit(replace(self.snap,dialog="other",archived=True)))
        self.assertTrue(self.submit(replace(self.snap,dialog="other")))

    def test_cold_start_and_logout_without_ui(self):
        self.enable()
        self.ctrl.stop()
        self.assertTrue(self.ctrl.join(3))
        entered,release=threading.Event(),threading.Event()
        def storage():
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test_timeout")
            return Path(self.tmp.name)/"history.sqlite",self.crypto
        self.ctrl=JournalController(storage,lambda:(self.active,self.eligible),self.events.put,capture_status="verified")
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(self.gate())
            self.assertFalse(self.submit())
        finally:
            release.set()
        deadline=time.monotonic()+3
        while not self.gate() and time.monotonic()<deadline:
            time.sleep(0.01)
        self.assertTrue(self.gate())
        self.assertTrue(self.submit())
        self.ctrl.open_session()
        self.assertEqual(self.call("query")["data"]["total"],1)
        self.ctrl.close_session()
        self.active="b"
        self.eligible=("b",)
        self.assertFalse(self.gate())
        self.assertFalse(self.submit())
        self.assertTrue(self.submit(replace(self.snap,account="b")))
        self.ctrl.open_session()
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_pending_enable_cannot_admit_before_commit(self):
        release=self.block_worker()
        try:
            self.ctrl.request("settings",{"patch":{"consent":True,"recording":True,"accounts":["a"]}},lambda _:None)
            self.assertFalse(self.gate())
            self.assertFalse(self.submit())
        finally:
            release.set()
        self.assertTrue(self.call("state")["data"]["policy"]["recording"])
        self.assertEqual(self.call("query")["data"]["total"],0)
        self.assertTrue(self.submit())

    def test_pending_revoke_invalidates_queued_capture(self):
        self.enable()
        release=self.block_worker()
        try:
            self.assertTrue(self.submit())
            self.ctrl.request("settings",{"patch":{"recording":False}},lambda _:None)
            self.assertFalse(self.gate())
            self.assertFalse(self.submit())
        finally:
            release.set()
        self.assertFalse(self.call("state")["data"]["policy"]["recording"])
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_queued_capture_rechecks_account_on_consume(self):
        self.enable()
        release=self.block_worker()
        try:
            self.assertTrue(self.submit())
            self.ctrl.close_session()
            self.active="b"
            self.eligible=("b",)
        finally:
            release.set()
        self.ctrl.open_session()
        self.call("state")
        self.active="a"
        self.eligible=("a","b")
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_capture_status_change_invalidates_queued_event(self):
        self.enable()
        release=self.block_worker()
        try:
            self.assertTrue(self.submit())
            self.ctrl.set_capture_status("blocked_capture_binding")
            self.ctrl.set_capture_status("verified")
        finally:
            release.set()
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_revocation_rolls_back_inflight_capture(self):
        self.enable()
        inserted,release=threading.Event(),threading.Event()
        original=Repository._insert
        def block(repo,*args,**kwargs):
            original(repo,*args,**kwargs)
            inserted.set()
            if not release.wait(3):
                raise RuntimeError("test_timeout")
        with patch.object(Repository,"_insert",block):
            try:
                self.assertTrue(self.submit())
                self.assertTrue(inserted.wait(3))
                self.ctrl.request("settings",{"patch":{"recording":False}},lambda _:None)
                self.assertFalse(self.gate())
            finally:
                release.set()
            state=self.call("state")["data"]
        self.assertFalse(state["policy"]["recording"])
        self.assertIsNone(state["storage_error"])
        self.assertEqual(state["diagnostics"]["excluded"],1)
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_local_policy_lock_covers_actual_sqlite_commit(self):
        """Only synthetic fixture, not a platform publication proof."""
        self.enable()
        committing,release=threading.Event(),threading.Event()
        original=Repository.add
        def guarded_add(repo,*args,**kwargs):
            connection=repo.conn
            class CommitProbe:
                def __getattr__(self,name):
                    return getattr(connection,name)
                def __enter__(self):
                    connection.__enter__()
                    return self
                def __exit__(self,*args):
                    return connection.__exit__(*args)
                def commit(self):
                    committing.set()
                    if not release.wait(3):
                        raise RuntimeError("test_timeout")
                    connection.commit()
            repo.conn=CommitProbe()
            try:
                return original(repo,*args,**kwargs)
            finally:
                repo.conn=connection
        with patch.object(Repository,"add",guarded_add):
            try:
                self.assertTrue(self.submit())
                self.assertTrue(committing.wait(3))
                acquired=self.ctrl._mutex.acquire(blocking=False)
                if acquired:
                    self.ctrl._mutex.release()
                self.assertFalse(acquired,"commit must hold the local policy lock")
            finally:
                release.set()
            self.assertTrue(self.call("settings",{"patch":{"recording":False}})["ok"])
        self.assertFalse(self.submit(replace(self.snap,event="after-stop")))
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_account_provider_failure_fails_closed(self):
        self.enable()
        def unavailable():
            raise RuntimeError("provider_unavailable")
        self.ctrl._account_provider=unavailable
        self.assertFalse(self.gate())
        self.assertFalse(self.submit())
        self.ctrl._account_provider=lambda:(self.active,self.eligible)
        self.assertTrue(self.gate())
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_logout_rolls_back_inflight_capture_without_ui(self):
        self.enable()
        self.ctrl.close_session()
        inserted,release=threading.Event(),threading.Event()
        original=Repository._insert
        def block(repo,*args,**kwargs):
            original(repo,*args,**kwargs)
            inserted.set()
            if not release.wait(3):
                raise RuntimeError("test_timeout")
        with patch.object(Repository,"_insert",block):
            try:
                self.assertTrue(self.submit())
                self.assertTrue(inserted.wait(3))
                self.active="b"
                self.eligible=("b",)
            finally:
                release.set()
            self.ctrl.open_session()
            state=self.call("state")["data"]
        self.assertIsNone(state["storage_error"])
        self.assertEqual(state["diagnostics"]["excluded"],1)
        self.active="a"
        self.eligible=("a","b")
        self.assertEqual(self.call("query")["data"]["total"],0)

    def test_cancelled_nonrevoking_policy_change_reopens_committed_gate(self):
        self.enable()
        release=self.block_worker()
        try:
            self.ctrl.request("settings",{"patch":{"exclude_archived":True}},lambda _:None)
            self.assertFalse(self.gate())
            self.ctrl.close_session()
        finally:
            release.set()
        self.ctrl.open_session()
        self.assertTrue(self.call("state")["data"]["policy"]["recording"])
        self.assertTrue(self.gate())

    def test_confirmed_action_bound_to_account(self):
        self.enable()
        self.submit(replace(self.snap,account="b"))
        self.active="b"
        result=self.call("clear",{"confirmed":True,"expected_account":"a"})
        self.assertEqual(result["error"],"account_scope")
        self.assertEqual(self.call("query")["data"]["total"],1)

    def test_queued_clear_cancelled_after_logout(self):
        self.enable()
        self.submit()
        self.assertEqual(self.call("query")["data"]["total"],1)
        entered=threading.Event()
        release=threading.Event()
        original=self.ctrl._operate
        def block(*args):
            if args[2]=="stats":
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test_timeout")
            return original(*args)
        self.ctrl._operate=block
        self.ctrl.request("stats",{},lambda _:None)
        self.assertTrue(entered.wait(3))
        stale=[]
        self.ctrl.request("clear",{"confirmed":True,"expected_account":"a"},stale.append)
        self.active="b"
        self.eligible=("b",)
        release.set()
        self.call("state")
        self.active="a"
        self.eligible=("a","b")
        self.assertEqual(self.call("query")["data"]["total"],1)
        self.assertEqual(stale,[])


if __name__=="__main__":
    unittest.main()
