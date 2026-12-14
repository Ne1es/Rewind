"""Owner specification: unbounded storage and automatic product recording."""
import errno
import queue
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_core import TestCrypto
from plugin.src.rewind_core import Policy, ProductPolicy, Repository, Snapshot, UNKNOWN_ACCOUNT, CATEGORIES
from plugin.src.rewind_controller import JournalController
from plugin.src.capture_adapter import ActivePublicationProof, display_source


class UnlimitedProductTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"history.sqlite"
        self.crypto=TestCrypto()
        self.snap=Snapshot(UNKNOWN_ACCOUNT,display_source("Old"),"","old-event","unknown",
                           "message","Old","","Old visible message",1000,"1")
        self.legacy=Policy(consent=True,recording=True,accounts=frozenset({UNKNOWN_ACCOUNT}),
                           retention_days=None,limit=5000)
        self.product=ProductPolicy(recording=True)

    def start(self):
        ctrl=JournalController(lambda:(self.path,self.crypto),lambda:("a",("a","b")),
                               lambda fn:fn(),product_capture=True)
        self.addCleanup(lambda:(ctrl.stop(),ctrl.join(3)))
        source=Mock(start=Mock(return_value="active_capture_running"),
                    stop=Mock(return_value="stopped"),restart_ready=Mock(return_value=True))
        ctrl.defer_product_capture(source)
        ctrl.open_session()
        def request(op,params=None):
            reply=queue.Queue()
            ctrl.request(op,params or {},reply.put)
            return reply.get(timeout=5)
        return ctrl,request

    def test_migration_preserves_old_flags_and_history_without_prune(self):
        repo=Repository(self.path,self.crypto)
        self.assertEqual(repo.add(self.snap,self.legacy),"saved")
        self.assertEqual(repo.add(replace(self.snap,event="next",published_ms=2000),self.legacy),"saved")
        rows,total=repo.query((UNKNOWN_ACCOUNT,))
        repo.set_favorite([rows[0]["id"]],True,(UNKNOWN_ACCOUNT,))
        repo.mark_viewed(rows[0]["id"],(UNKNOWN_ACCOUNT,))
        before=list(repo.conn.execute("SELECT id,payload,viewed,favorite FROM notifications ORDER BY id"))
        repo.set_settings({"policy":replace(self.legacy,recording=False,categories=frozenset(),retention_days=7,limit=1).to_dict(),
                           "options":{"hide_text":True,"lock_enabled":True},"capture_session_open":False})
        repo.close()
        ctrl,request=self.start()
        state=request("state")["data"]
        self.assertEqual(state["count"],2)
        self.assertTrue(state["policy"]["recording"])
        self.assertEqual(state["options"],{"hide_text":True})
        rows=request("query")["data"]["rows"]
        self.assertEqual(len(rows),2)
        self.assertTrue(all("favorite" not in row and "viewed" not in row for row in rows))
        detail=request("detail",{"id":rows[1]["id"]})["data"]
        self.assertNotIn("viewed",detail)
        for op in ("favorite","backup_export","backup_import","lock","clear_inactive","navigate"):
            self.assertEqual(request(op)["error"],"unsupported_operation")
        for key,value in (("consent",True),("limit",10),("retention_days",7),("lock_enabled",True),("exclusions",[]),
                          ("recording",False),("categories",[]),("accounts",[])):
            self.assertEqual(request("settings",{"patch":{key:value}})["error"],"invalid_settings")
        self.assertTrue(request("settings",{"patch":{"reset":True}})["ok"])
        self.assertTrue(request("state")["data"]["policy"]["recording"])
        self.assertEqual(request("query")["data"]["total"],2)
        ctrl.stop(); self.assertTrue(ctrl.join(3))
        repo=Repository(self.path,self.crypto)
        self.assertEqual(before,list(repo.conn.execute("SELECT id,payload,viewed,favorite FROM notifications ORDER BY id")))
        self.assertEqual(repo.get_settings(),{"options":{"hide_text":False}})
        repo.close()

    def test_legacy_category_preferences_cannot_exclude_product_notifications(self):
        policy=ProductPolicy.from_dict({"recording":True,"categories":[],"accounts":[]})
        self.assertEqual(policy.categories,CATEGORIES)
        repo=Repository(self.path,self.crypto)
        try:
            for i,category in enumerate(sorted(CATEGORIES)):
                self.assertEqual(repo.add(replace(self.snap,event=str(i),category=category),policy),"saved")
            self.assertEqual(repo.count(),len(CATEGORIES))
            self.assertEqual(repo.conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='rewind_category_index'").fetchone()[0],0)
        finally:
            repo.close()

    def test_product_add_never_prunes_and_large_offset_is_valid(self):
        repo=Repository(self.path,self.crypto)
        try:
            with patch.object(repo,"_prune",side_effect=AssertionError("automatic pruning")), patch.object(repo,"count",side_effect=AssertionError("per-insert count")):
                self.assertEqual(repo.add(self.snap,self.product),"saved")
                self.assertEqual(repo.add(self.snap,self.product),"duplicate")
                for i,category in enumerate(sorted(CATEGORIES)):
                    snap=replace(self.snap,event="new"+str(i),category=category)
                    self.assertEqual(repo.add(snap,self.product),"saved")
                repo.configure({"policy":self.product.to_dict()},self.product)
            self.assertEqual(repo.count(),1+len(CATEGORIES))
            self.assertEqual(repo.query((UNKNOWN_ACCOUNT,),offset=100001)[0],[])
            self.assertEqual(repo.query((UNKNOWN_ACCOUNT,),category="bot",search="visible")[1],1)
        finally:
            repo.close()

    def test_partial_category_index_survives_reload_and_repairs_invalid_projection(self):
        repo=Repository(self.path,self.crypto)
        for i in range(260):
            row=replace(self.snap,event=str(i),category="group" if i%2 else "unknown",published_ms=1000+i)
            self.assertEqual(repo.add(row,self.product),"saved")
        repo.enable_product_index()
        self.assertFalse(repo._category_index_complete)
        self.assertEqual(repo.query((UNKNOWN_ACCOUNT,),category="group")[1],130)
        repo.close()
        repo=Repository(self.path,self.crypto)
        with repo.conn:
            repo.conn.execute("UPDATE rewind_category_index SET sort_ms=-1 WHERE notification_id=(SELECT notification_id FROM rewind_category_index LIMIT 1)")
        repo.enable_product_index()
        while not repo._category_index_complete:
            repo.backfill_product_index(128)
        rows,total=repo.query((UNKNOWN_ACCOUNT,),category="group")
        self.assertEqual(total,130)
        self.assertTrue(all(r["category"]=="group" for r in rows))
        group_id=rows[0]["id"]
        repo.delete([group_id],(UNKNOWN_ACCOUNT,))
        self.assertEqual(repo.query((UNKNOWN_ACCOUNT,),category="group")[1],129)
        unknown_id=repo.query((UNKNOWN_ACCOUNT,),category="unknown")[0][0]["id"]
        with repo.conn:
            repo.conn.execute("UPDATE rewind_category_index SET token=? WHERE notification_id=?",(repo._category_tokens["group"],unknown_id))
        self.assertEqual(repo.query((UNKNOWN_ACCOUNT,),category="group")[1],129)
        self.assertFalse(repo._product_index)
        self.assertEqual(repo.count(),259)
        repo.close()

    def test_optional_category_does_not_duplicate_a_previously_saved_event(self):
        repo=Repository(self.path,self.crypto)
        args=("a"*64,1000,"Source","Visible")
        first=ActivePublicationProof.create(*args,"unknown","message",1000,1).captured
        self.assertEqual(repo.add(first,self.product),"saved")
        repo.close()
        repo=Repository(self.path,self.crypto)
        for category in ("group","channel","personal","bot"):
            enriched=ActivePublicationProof.create(*args,category,"message",1000,1).captured
            self.assertEqual(repo.add(enriched,self.product),"duplicate")
        self.assertEqual(repo.count(),1)
        repo.close()

    def test_automatic_capture_disk_full_pauses_without_destroying_history(self):
        ctrl,request=self.start()
        state=request("state")["data"]
        self.assertTrue(state["policy"]["recording"])
        self.assertTrue(ctrl.active_capture_allowed())
        def post(stamp):
            proof=ActivePublicationProof.create("a"*64,stamp,"Source","Published","unknown","message",stamp,1)
            row=proof.captured
            ticket=ctrl.capture_ticket(row.account,row.dialog,row.category,row.archived)
            self.assertIsNotNone(ticket)
            from concurrent.futures import Future
            receipt=Future()
            self.assertTrue(ctrl.submit(row,proof,ticket,receipt=receipt))
            return receipt.result(timeout=3)
        now=int(time.time()*1000)
        self.assertEqual(post(now),"saved")
        error=sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode=sqlite3.SQLITE_FULL
        with patch.object(Repository,"add",side_effect=error):
            self.assertEqual(post(now+100),"storage_full")
        state=request("state")["data"]
        self.assertTrue(state["storage_full"])
        self.assertFalse(state["policy"]["recording"])
        self.assertEqual(state["capture_status"],"storage_full")
        self.assertFalse(ctrl.active_capture_allowed())
        self.assertEqual(request("query")["data"]["total"],1)
        self.assertEqual(request("settings",{"patch":{"recording":True}})["error"],"invalid_settings")
        self.assertEqual(request("clear",{"confirmed":False})["error"],"confirmation_required")
        self.assertEqual(request("query")["data"]["total"],1)
        self.assertEqual(request("clear",{"confirmed":True,"expected_count":2})["error"],"history_changed")
        self.assertEqual(request("query")["data"]["total"],1)
        self.assertEqual(request("clear",{"confirmed":True,"expected_count":1})["data"]["changed"],1)
        deadline=time.monotonic()+5
        while not ctrl.active_capture_allowed() and time.monotonic()<deadline:
            time.sleep(.025)
        self.assertFalse(request("state")["data"]["storage_full"])
        self.assertTrue(ctrl.active_capture_allowed())
        self.assertEqual(post(now+200),"saved")
        self.assertEqual(request("query")["data"]["total"],1)

    def test_periodic_recovery_crypto_error_does_not_kill_writer(self):
        from concurrent.futures import Future
        from plugin.src.android_security import SecurityUnavailable
        import threading
        attempted=threading.Event()
        attempts=[]
        original_seal=self.crypto.seal
        failing=True
        def seal(data,aad):
            if aad==b"rewind:settings:1" and failing:
                attempts.append(time.monotonic())
                attempted.set()
                raise SecurityUnavailable("private exception text")
            return original_seal(data,aad)
        with patch.object(JournalController,"PRODUCT_STORAGE_RETRY_SECONDS",.25):
            ctrl,request=self.start()
            self.assertTrue(request("state")["ok"])
            now=int(time.time()*1000)
            def post(stamp):
                proof=ActivePublicationProof.create("a"*64,stamp,"Source","Published","unknown","message",stamp,1)
                row=proof.captured
                ticket=ctrl.capture_ticket(row.account,row.dialog,row.category,row.archived)
                self.assertIsNotNone(ticket)
                receipt=Future()
                self.assertTrue(ctrl.submit(row,proof,ticket,receipt=receipt))
                return receipt.result(timeout=3)
            self.assertEqual(post(now),"saved")
            error=sqlite3.OperationalError("database or disk is full")
            error.sqlite_errorcode=sqlite3.SQLITE_FULL
            with patch.object(self.crypto,"seal",side_effect=seal):
                with patch.object(Repository,"add",side_effect=error):
                    self.assertEqual(post(now+1),"storage_full")
                self.assertTrue(attempted.wait(3))
                state=request("state")["data"]
                self.assertTrue(ctrl._thread.is_alive())
                self.assertFalse(state["policy"]["recording"])
                self.assertEqual(state["capture_status"],"storage_recovery_error")
                self.assertEqual(request("query")["data"]["total"],1)
                # Repeated failure is bounded by the retry interval, not a spin.
                deadline=time.monotonic()+3
                while len(attempts)<2 and time.monotonic()<deadline:
                    time.sleep(.025)
                self.assertGreaterEqual(len(attempts),2)
                self.assertGreaterEqual(attempts[1]-attempts[0],.20)
                failing=False
                deadline=time.monotonic()+4
                while not ctrl.active_capture_allowed() and time.monotonic()<deadline:
                    time.sleep(.025)
                self.assertTrue(ctrl.active_capture_allowed())
                self.assertEqual(post(now+2),"saved")
                self.assertEqual(request("query")["data"]["total"],2)

    def test_legacy_schema_full_at_start_can_be_cleared_and_recovered(self):
        repo=Repository(self.path,self.crypto)
        self.assertEqual(repo.add(self.snap,self.product),"saved")
        # Reconstruct the genuine pre-avatar v2 shape without changing the
        # authenticated notification, just as an old installed build wrote it.
        with repo.conn:
            repo.conn.execute("DROP TRIGGER rewind_avatar_unlink")
            repo.conn.execute("DROP TRIGGER rewind_avatar_gc")
            repo.conn.execute("DROP TABLE rewind_avatar_links")
            repo.conn.execute("DROP TABLE rewind_avatars")
        before=repo.conn.execute("SELECT payload FROM notifications").fetchone()[0]
        repo.close()
        full=sqlite3.OperationalError("database or disk is full")
        full.sqlite_errorcode=sqlite3.SQLITE_FULL
        original=Repository._create_avatar_schema
        failing=True
        def migrate(repo):
            if failing:
                raise full
            return original(repo)
        with patch.object(Repository,"_create_avatar_schema",migrate):
            ctrl,request=self.start()
            state=request("state")["data"]
            self.assertTrue(state["storage_full"])
            self.assertEqual(state["count"],1)
            self.assertFalse(ctrl.active_capture_allowed())
            self.assertEqual(request("query")["data"]["rows"][0]["text"],self.snap.text)
            with sqlite3.connect(self.path) as reader:
                self.assertEqual(reader.execute("SELECT payload FROM notifications").fetchone()[0],before)
            # Even a failed forced recovery must not turn a committed
            # deletion into a misleading failed UI operation.
            self.assertEqual(request("clear",{"confirmed":True,"expected_count":1})["data"]["changed"],1)
            self.assertTrue(request("state")["data"]["storage_full"])
            self.assertEqual(request("query")["data"]["total"],0)
            failing=False
            ctrl._storage_retry_at=0
            deadline=time.monotonic()+4
            while not ctrl.active_capture_allowed() and time.monotonic()<deadline:
                time.sleep(.025)
            self.assertTrue(ctrl.active_capture_allowed())
            self.assertEqual(request("query")["data"]["total"],0)
            ctrl.stop()
            self.assertTrue(ctrl.join(3))
        repo=Repository(self.path,self.crypto)
        try:
            self.assertTrue(repo.avatar_schema_ready)
            self.assertEqual(repo.count(),0)
        finally:
            repo.close()

    def test_failed_initial_storage_open_recovers_in_session(self):
        from plugin.src.android_security import SecurityUnavailable
        repo=Repository(self.path,self.crypto)
        self.assertEqual(repo.add(self.snap,self.product),"saved")
        repo.close()
        attempts=[]
        failing=True
        def storage():
            attempts.append(time.monotonic())
            if failing:
                raise SecurityUnavailable("unavailable")
            return self.path,self.crypto
        with patch.object(JournalController,"PRODUCT_STORAGE_RETRY_SECONDS",.25):
            ctrl=JournalController(storage,lambda:("a",("a",)),lambda fn:fn(),product_capture=True)
            source=Mock(start=Mock(return_value="active_capture_running"),
                        stop=Mock(return_value="stopped"),restart_ready=Mock(return_value=True))
            try:
                ctrl.defer_product_capture(source)
                ctrl.open_session()
                def call(op):
                    reply=queue.Queue()
                    ctrl.request(op,{},reply.put)
                    return reply.get(timeout=3)
                self.assertEqual(call("state")["data"]["storage_error"],"storage_unavailable")
                self.assertFalse(ctrl.active_capture_allowed())
                self.assertFalse(call("query")["ok"])
                self.assertTrue(ctrl._thread.is_alive())
                failing=False
                deadline=time.monotonic()+4
                while not ctrl.active_capture_allowed() and time.monotonic()<deadline:
                    time.sleep(.025)
                self.assertTrue(ctrl.active_capture_allowed())
                self.assertIsNone(call("state")["data"]["storage_error"])
                self.assertEqual(call("query")["data"]["total"],1)
                self.assertGreaterEqual(attempts[1]-attempts[0],.20)
            finally:
                ctrl.stop()
                self.assertTrue(ctrl.join(3))

    def test_clear_all_local_count_includes_inactive_history(self):
        repo=Repository(self.path,self.crypto)
        policy=ProductPolicy(True,frozenset(("old",UNKNOWN_ACCOUNT)))
        for account in policy.accounts:
            repo.add(replace(self.snap,account=account,event=account),policy)
        repo.close()
        ctrl,request=self.start()
        self.assertEqual(request("query")["data"]["total"],1)
        self.assertEqual(request("clear_preview")["data"]["total"],2)
        self.assertEqual(request("clear",{"confirmed":True,"all_local":True,"expected_count":1})["error"],"history_changed")
        self.assertEqual(request("clear",{"confirmed":True,"all_local":True,"expected_count":2})["data"]["changed"],2)
        self.assertEqual(request("clear_preview")["data"]["total"],0)

    def test_all_accounts_scope_includes_unknown_without_guessing(self):
        repo=Repository(self.path,self.crypto)
        try:
            policy=ProductPolicy(True,frozenset(("a","b",UNKNOWN_ACCOUNT)))
            for account in policy.accounts:
                self.assertEqual(repo.add(replace(self.snap,account=account,event=account),policy),"saved")
            repo.set_settings({"policy":policy.to_dict(),"options":{},"capture_session_open":False})
        finally: repo.close()
        ctrl,request=self.start()
        self.assertEqual(request("query")["data"]["total"],3)
        self.assertEqual(request("query",{"account":"a"})["data"]["total"],1)
        self.assertEqual(request("query",{"account":"b"})["data"]["total"],1)
        self.assertEqual(request("query",{"account":"x"})["error"],"account_scope")
        stats=request("stats")["data"]
        self.assertEqual(stats["total"],3)
        self.assertFalse({"viewed","favorites","categories"} & set(stats))

if __name__=="__main__":
    unittest.main()
