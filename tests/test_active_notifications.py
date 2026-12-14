"""Published-notification boundary: fake only Android, not the journal."""
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from test_core import TestCrypto
from plugin.src.active_notifications import ActiveNotificationCapture, AndroidActiveNotifications
from plugin.src.rewind_core import UNKNOWN_ACCOUNT, UNKNOWN_SOURCE, Repository
from plugin.src.rewind_controller import JournalController
from plugin.src.capture_adapter import observed_snapshot


class Extras:
    def __init__(self, title, text, template="android.app.Notification$MessagingStyle"):
        self.values={"android.title":title,"android.text":text,"android.template":template}
        self.reads=[]

    def getString(self,key):
        assert key=="android.template"
        return self.values[key]

    def getCharSequence(self,key):
        assert key in ("android.title","android.text")
        self.reads.append(key)
        return self.values[key]


class Posted:
    def __init__(self, key="key", post=1000, title="Chat", text="visible",
                 *, package="com.exteragram.messenger", flags=0, visibility=0,
                 when=900, number=1, category="msg", custom=False):
        self.key=key
        self.post=post
        self.package=package
        self.notification=SimpleNamespace(flags=flags,visibility=visibility,
            category=category,when=when,number=number,extras=Extras(title,text),
            contentView=object() if custom else None,bigContentView=None,headsUpContentView=None)
        self.notification_reads=0

    def getPackageName(self): return self.package
    def getPostTime(self): return self.post
    def getKey(self): return self.key
    def getNotification(self):
        self.notification_reads+=1
        return self.notification


class FakeAndroid:
    def __init__(self):
        self.entries=[]
        self.unlocked=True
        self.fail=False
        self.queries=0
        self.manager=SimpleNamespace(getActiveNotifications=self.active)
        self.keyguard=SimpleNamespace(isKeyguardLocked=lambda:not self.unlocked,
                                      isDeviceLocked=lambda:not self.unlocked)
        self.boundary=AndroidActiveNotifications.__new__(AndroidActiveNotifications)
        self.boundary.manager=self.manager
        self.boundary.keyguard=self.keyguard

    def active(self):
        self.queries+=1
        if self.fail: raise RuntimeError("never log private exception text")
        return self.entries


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.android=FakeAndroid()
        self.saved=[]
        self.codes=[]
        self.allowed=True
        def save(snap,proof,ticket,*,receipt):
            self.saved.append((snap,proof,ticket))
            receipt.set_result("saved")
            return True
        self.capture=ActiveNotificationCapture(None,
            save,
            lambda *args:args if self.allowed else None,
            lambda ticket,*args:self.allowed and ticket==args,
            self.codes.append,lambda:self.allowed)
        self.seen={}

    def scan(self,since=1000):
        self.seen=self.capture.scan(self.android.boundary,since,self.seen,lambda:True)

    def test_only_active_display_fields_own_package_and_current_recording(self):
        good=Posted(title="Новое сообщение",text=None)
        rejected=[Posted(key="old",post=999),Posted(key="foreign",package="other.app"),
                  Posted(key="secret",visibility=-1),Posted(key="summary",flags=0x200),
                  Posted(key="custom",custom=True)]
        self.android.entries=[good,*rejected]
        self.scan()
        self.assertEqual(len(self.saved),1)
        row=self.saved[0][0]
        self.assertEqual((row.account,row.message,row.category,row.title,row.text),
                         (UNKNOWN_ACCOUNT,"","unknown","Новое сообщение",""))
        self.assertEqual(good.notification.extras.reads,["android.title","android.text"])
        self.assertTrue(all(not x.notification.extras.reads for x in rejected))
        self.assertEqual(rejected[1].notification_reads,0)
        self.allowed=False
        self.scan()
        self.assertEqual(self.android.queries,1)

    def test_updates_dedup_removal_and_independent_notifications(self):
        first=Posted()
        self.android.entries=[first]
        self.scan()
        self.scan()
        self.android.entries=[Posted(post=1100)]
        self.scan()  # independent publication with identical text
        self.android.entries=[Posted(post=1100,text="changed")]
        self.scan()  # changed revision
        self.android.entries=[Posted(post=1200,text="changed",when=1001)]
        self.scan()  # independent timestamp
        self.android.entries=[]
        self.scan()
        self.android.entries=[Posted(post=1300,text="changed",when=1001)]
        self.scan()
        self.assertEqual(len(self.saved),5)
        self.assertEqual(len({(s.event,s.revision) for s,_,_ in self.saved}),5)

    def test_locked_or_cancelled_never_reads_text_and_errors_recover(self):
        item=Posted()
        self.android.entries=[item]
        self.android.unlocked=False
        self.scan()
        self.assertEqual(item.notification.extras.reads,[])
        self.android.unlocked=True
        self.android.fail=True
        self.scan()
        self.assertIn("active_query_error",self.codes)
        self.android.fail=False
        self.scan()
        self.assertEqual(len(self.saved),1)
        second=Posted(key="second")
        self.android.entries=[second]
        title=second.notification.extras.getCharSequence
        def revoke(key):
            value=title(key)
            self.allowed=False
            return value
        second.notification.extras.getCharSequence=revoke
        self.scan()
        self.assertEqual(second.notification.extras.reads,["android.title"])
        self.assertEqual(len(self.saved),1)

    def test_queue_rejection_retries_and_proof_is_bound(self):
        item=Posted()
        self.android.entries=[item]
        original=self.capture._submit
        self.capture._submit=lambda *args,**kwargs:False
        self.scan()
        self.assertEqual(self.seen,{})
        self.capture._submit=original
        self.scan()
        snap,proof,_=self.saved[0]
        self.assertIs(observed_snapshot(snap,proof),snap)
        from dataclasses import replace
        self.assertIsNone(observed_snapshot(replace(snap,text="different"),proof))
        self.assertIsNone(observed_snapshot(snap,replace(proof,key_digest="0"*64)))
        self.assertIsNone(observed_snapshot(snap,replace(proof,number=7)))

    def test_receipt_pending_and_refusal_do_not_repeat_without_new_epoch(self):
        epoch=[1]
        self.capture._ticket=lambda *args:(epoch[0],0,*args)
        self.capture._valid=lambda ticket,*args:ticket==(epoch[0],0,*args)
        receipts=[]
        def enqueue(*args,receipt):
            receipts.append(receipt)
            return True
        self.capture._submit=enqueue
        self.android.entries=[Posted()]
        self.scan()
        for _ in range(5): self.scan()
        self.assertEqual(len(receipts),1)
        receipts[0].set_result("capacity")
        for _ in range(5): self.scan()
        self.assertEqual(len(receipts),1)
        epoch[0]+=1
        self.scan()
        self.assertEqual(len(receipts),2)
        receipts[1].set_result("saved")
        epoch[0]+=1
        self.scan()
        self.assertEqual(len(receipts),2)
        self.android.entries=[Posted(post=1100,text="update")]
        self.scan()
        self.assertEqual(len(receipts),3)
        receipts[2].set_result("cancelled")
        epoch[0]+=1
        self.android.entries=[Posted(post=1000)]
        self.scan()
        self.assertEqual(len(receipts),3)  # Revert to last committed revision.

    def test_recent_committed_revisions_remain_suppressed_after_aba(self):
        from plugin.src.active_notifications import MAX_RECENT_REVISIONS
        self.android.entries=[Posted(text="A")]
        self.scan()
        self.android.entries=[Posted(text="B")]
        self.scan()
        self.android.entries=[Posted(text="A")]
        self.scan()
        self.assertEqual(len(self.saved),2)
        for i in range(MAX_RECENT_REVISIONS+3):
            self.android.entries=[Posted(text=str(i))]
            self.scan()
        self.assertEqual(len(self.seen),1)
        self.assertEqual(len(next(iter(self.seen.values())).committed),MAX_RECENT_REVISIONS)

    def test_pending_revision_budget_retries_after_drain(self):
        from plugin.src.active_notifications import MAX_PENDING
        receipts=[]
        def enqueue(*args,receipt):
            receipts.append(receipt)
            return True
        self.capture._submit=enqueue
        self.android.entries=[Posted(key=str(i)) for i in range(MAX_PENDING+1)]
        self.scan()
        self.assertEqual(len(receipts),MAX_PENDING)
        self.assertTrue(self.capture._retry_soon)
        for receipt in receipts:
            receipt.set_result("saved")
        self.scan()
        self.assertEqual(len(receipts),MAX_PENDING+1)
        self.assertLessEqual(sum(len(x.pending) for x in self.seen.values()),MAX_PENDING)

    def test_interrupted_scan_retains_receipt_of_already_admitted_item(self):
        self.android.entries=[Posted(key="first"),Posted(key="second")]
        receipts=[]
        def enqueue(*args,receipt):
            receipts.append(receipt)
            self.allowed=False
            return True
        self.capture._submit=enqueue
        self.scan()
        self.assertEqual(len(receipts),1)
        self.allowed=True
        self.scan()
        self.assertEqual(len(receipts),2)  # Only the second key.
        self.assertEqual(len(self.seen),2)

    def test_interrupted_full_inventory_keeps_all_continuously_active_keys(self):
        from plugin.src.active_notifications import MAX_ACTIVE
        half=MAX_ACTIVE//2
        self.android.entries=[Posted(key="old"+str(i)) for i in range(MAX_ACTIVE)]
        self.scan()
        self.assertEqual(len(self.saved),MAX_ACTIVE)
        original=self.capture._submit
        def enqueue(*args,receipt):
            result=original(*args,receipt=receipt)
            if len(self.saved)==MAX_ACTIVE+half:
                self.allowed=False
            return result
        self.capture._submit=enqueue
        self.android.entries=[Posted(key="new"+str(i),post=1100) for i in range(half)]+[
            Posted(key="old"+str(i)) for i in range(half)]
        self.scan()
        self.assertEqual(len(self.seen),MAX_ACTIVE)
        self.allowed=True
        self.scan()
        self.assertEqual(len(self.saved),MAX_ACTIVE+half)

    def test_inventory_errors_are_local_and_receipts_survive_recovery(self):
        class BadString:
            def __str__(self):
                raise RuntimeError("private error")
        for fault in ("getPackageName","getKey","conversion","encoding","missing"):
            with self.subTest(fault=fault):
                self.setUp()
                old=Posted(key="old")
                self.android.entries=[old]
                self.scan()
                digest=self.android.boundary.key_digest(old)
                receipt=self.seen[digest]
                bad=Posted(key="old",post=1100)
                if fault in ("getPackageName","getKey"):
                    setattr(bad,fault,Mock(side_effect=RuntimeError("private error")))
                else:
                    bad.key={"conversion":BadString(),"encoding":"\ud800","missing":None}[fault]
                good=Posted(key="good",post=1100)
                self.android.entries=[bad,good]
                for _ in range(3):
                    self.scan()
                    self.assertFalse(self.capture._query_failed)
                    self.assertIs(self.seen[digest],receipt)
                self.assertEqual(len(self.saved),2)
                self.assertEqual(bad.notification_reads,0)
                self.assertEqual(self.codes.count("active_item_error"),3)
                self.assertNotIn("active_query_error",self.codes)
                self.android.entries=[Posted(key="old"),good]
                self.scan()
                self.assertEqual(len(self.saved),2)
                self.assertIs(self.seen[digest],receipt)
                self.android.entries=[good]
                self.scan()
                self.assertNotIn(digest,self.seen)

    def test_ambiguous_full_inventory_never_evicts_receipts_or_exceeds_bound(self):
        from plugin.src.active_notifications import MAX_ACTIVE
        self.android.entries=[Posted(key=str(i)) for i in range(MAX_ACTIVE)]
        self.scan()
        original=self.seen.copy()
        bad=Posted(key="0")
        bad.getKey=Mock(side_effect=RuntimeError("bad key"))
        changed=Posted(key="1",post=1100,text="changed")
        fresh=Posted(key="fresh",post=1100)
        self.android.entries=[bad,fresh,changed]
        for _ in range(3):
            self.scan()
            self.assertEqual(len(self.seen),MAX_ACTIVE)
            self.assertFalse(self.capture._query_failed)
        self.assertEqual(len(self.saved),MAX_ACTIVE+1)
        self.assertIs(self.seen[self.android.boundary.key_digest(Posted(key="0"))],
                      original[self.android.boundary.key_digest(Posted(key="0"))])
        self.assertIn("active_inventory_full",self.codes)
        self.android.entries=[Posted(key="0"),fresh,changed]
        self.scan()
        self.assertEqual(len(self.seen),3)
        self.assertEqual(len(self.saved),MAX_ACTIVE+2)
        self.scan()
        self.assertEqual(len(self.saved),MAX_ACTIVE+2)

    def test_hook_is_only_a_wakeup_and_detaches(self):
        event,stopping=threading.Event(),threading.Event()
        manager,string,notification=Mock(),Mock(),Mock()
        hook_utils=ModuleType("hook_utils")
        hook_utils.java_class=lambda name:{
            "android.app.NotificationManager":manager,
            "java.lang.String":string,
            "android.app.Notification":notification,
        }[name]
        base=ModuleType("base_plugin")
        base.MethodHook=object
        java_lang=ModuleType("java.lang")
        java_lang.Integer=SimpleNamespace(TYPE=object())
        plugin=Mock()
        self.android.boundary.plugin=plugin
        with patch.dict(sys.modules,{"hook_utils":hook_utils,"base_plugin":base,"java.lang":java_lang}):
            handle=self.android.boundary.install_wake_hook(event,stopping)
        manager.getDeclaredMethod.assert_called_once_with("notify",string,java_lang.Integer.TYPE,notification)
        callback=plugin.hook_method.call_args.args[1]
        class NoAccess:
            def __getattribute__(self,name):
                raise AssertionError("hook must not inspect invocation")
        callback.after_hooked_method(NoAccess())
        self.assertTrue(event.is_set())
        event.clear()
        stopping.set()
        callback.after_hooked_method(NoAccess())
        self.assertFalse(event.is_set())
        self.android.boundary.remove_wake_hook(handle)
        plugin.unhook_method.assert_called_once_with(handle)

    def test_stop_during_query_prevents_reads_and_overlapping_worker(self):
        entered,release=threading.Event(),threading.Event()
        item=Posted(post=int(time.time()*1000)+1000)
        def blocked():
            entered.set()
            if not release.wait(3): raise RuntimeError("test_timeout")
            return [item]
        self.android.boundary.manager.getActiveNotifications=blocked
        self.android.boundary.install_wake_hook=Mock(return_value="hook")
        self.android.boundary.remove_wake_hook=Mock(return_value=True)
        self.capture._factory=lambda _:self.android.boundary
        try:
            self.assertEqual(self.capture.start(runtime_evidence=True),"active_capture_running")
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.capture.stop(),"stopped")
            self.assertFalse(self.capture.restart_ready())
            self.assertEqual(self.capture.start(runtime_evidence=True),"blocked_capture_worker")
            self.assertEqual(self.android.boundary.install_wake_hook.call_count,1)
            self.android.boundary.remove_wake_hook.assert_called_once_with("hook")
        finally:
            release.set()
            worker=self.capture._retired_worker or self.capture._worker
            if worker is not None: worker.join(3)
            self.capture.stop()
        self.assertTrue(self.capture.restart_ready())
        self.assertEqual(item.notification.extras.reads,[])
        self.assertEqual(self.saved,[])

    def test_wakeup_gets_followup_before_fallback_poll(self):
        first,second,recorded=threading.Event(),threading.Event(),threading.Event()
        wake_holder=[]
        item=Posted()
        queries=[]
        def active():
            queries.append(time.monotonic())
            if len(queries)==1:
                first.set()
                return []
            if len(queries)==2:
                second.set()
                return []  # Notify returned but publication is still pending.
            return [item]
        def install(wake,stopping):
            wake_holder.append(wake)
            return "hook"
        def save(*args,receipt):
            self.saved.append(args)
            receipt.set_result("saved")
            recorded.set()
            return True
        self.capture._submit=save
        self.android.boundary.manager.getActiveNotifications=active
        self.android.boundary.install_wake_hook=install
        self.android.boundary.remove_wake_hook=Mock(return_value=True)
        self.capture._factory=lambda _:self.android.boundary
        try:
            self.assertEqual(self.capture.start(runtime_evidence=True),"active_capture_running")
            self.assertTrue(first.wait(2))
            item.post=int(time.time()*1000)
            wake_holder[0].set()
            self.assertTrue(second.wait(2))
            self.assertTrue(recorded.wait(2))
            self.assertLess(queries[2]-queries[1],2)
            self.assertEqual(len(self.saved),1)
        finally:
            self.capture.stop()
            if self.capture._retired_worker is not None:
                self.capture._retired_worker.join(3)


class ProductJournalTests(unittest.TestCase):
    def product_journal(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path=Path(tmp.name)/"history.sqlite"
        crypto=TestCrypto()
        provider=Mock(return_value=("a",("a",)))
        ctrl=JournalController(lambda:(path,crypto),provider,lambda fn:fn(),product_capture=True)
        def cleanup():
            ctrl.stop()
            self.assertTrue(ctrl.join(3))
        self.addCleanup(cleanup)
        source=Mock()
        source.start.return_value="active_capture_running"
        source.stop.return_value="stopped"
        source.restart_ready.return_value=True
        ctrl.defer_product_capture(source)
        ctrl.open_session()
        def call(op,params=None):
            result=queue.Queue()
            ctrl.request(op,params or {},result.put)
            reply=result.get(timeout=3)
            self.assertTrue(reply["ok"],reply)
            return reply["data"]
        call("state")
        android=FakeAndroid()
        capture=ActiveNotificationCapture(None,ctrl.submit,ctrl.capture_ticket,
                    ctrl.capture_ticket_valid,ctrl.capture_diagnostic,ctrl.active_capture_allowed)
        return ctrl,source,provider,call,android,capture,path,crypto

    def test_real_observer_recovers_without_resurrecting_deleted_notifications(self):
        for operation in ("clear","delete"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as tmp:
                import sqlite3
                path=Path(tmp)/"history.sqlite"
                crypto=TestCrypto()
                ctrl=JournalController(lambda:(path,crypto),lambda:("a",("a",)),
                                       lambda fn:fn(),product_capture=True)
                android=FakeAndroid()
                android.boundary.install_wake_hook=Mock(return_value="hook")
                android.boundary.remove_wake_hook=Mock(return_value=True)
                capture=ActiveNotificationCapture(None,ctrl.submit,ctrl.capture_ticket,
                    ctrl.capture_ticket_valid,ctrl.capture_diagnostic,ctrl.active_capture_allowed,
                    boundary_factory=lambda _:android.boundary)
                def call(op,params=None):
                    reply=queue.Queue()
                    ctrl.request(op,params or {},reply.put)
                    result=reply.get(timeout=3)
                    self.assertTrue(result["ok"],result)
                    return result["data"]
                def until(predicate):
                    deadline=time.monotonic()+4
                    while time.monotonic()<deadline:
                        if predicate():
                            return
                        time.sleep(.025)
                    self.fail(f"condition not reached: status={ctrl._capture_status}, full={ctrl._storage_full}, queries={android.queries}, counts={ctrl._counts}, rows={call('query')}")
                try:
                    ctrl.defer_product_capture(capture)
                    ctrl.open_session()
                    until(ctrl.active_capture_allowed)
                    now=int(time.time()*1000)
                    old=Posted(key="old",post=now,text="saved then deleted")
                    keep=Posted(key="keep",post=now,text="retained")
                    android.entries=[old,keep]
                    capture._wake.set()
                    until(lambda:call("query")["total"]==2)
                    old_id=next(r["id"] for r in call("query")["rows"] if r["text"]==old.notification.extras.values["android.text"])
                    failed=Posted(key="failed",post=now+1,text="failed during full")
                    error=sqlite3.OperationalError("database or disk is full")
                    error.sqlite_errorcode=sqlite3.SQLITE_FULL
                    with patch.object(Repository,"add",side_effect=error):
                        android.entries=[old,keep,failed]
                        capture._wake.set()
                        until(lambda:call("state")["storage_full"])
                        until(lambda:capture._worker is None and capture.restart_ready())
                    if operation=="clear":
                        self.assertEqual(call("clear",{"confirmed":True,"expected_count":2})["changed"],2)
                        expected={"failed during full","new publication"}
                    else:
                        self.assertEqual(call("delete",{"confirmed":True,"ids":[old_id]})["changed"],1)
                        expected={"retained","failed during full","new publication"}
                    until(ctrl.active_capture_allowed)
                    # Same key and text with a new publication time is distinct.
                    new=Posted(key="old",post=now+2,text="new publication")
                    until(lambda:any(r["text"]=="failed during full" for r in call("query")["rows"]))
                    self.assertNotIn("saved then deleted",{r["text"] for r in call("query")["rows"]})
                    android.entries=[new,keep,failed]
                    capture._wake.set()
                    until(lambda:any(r["text"]=="new publication" for r in call("query")["rows"]))
                    self.assertEqual({r["text"] for r in call("query")["rows"]},expected)
                    # Force another actual scan, not merely a queue drain.
                    queries=android.queries
                    capture._wake.set()
                    until(lambda:android.queries>queries)
                    self.assertEqual({r["text"] for r in call("query")["rows"]},expected)
                finally:
                    ctrl.stop()
                    self.assertTrue(ctrl.join(3))
                    if capture._retired_worker is not None:
                        capture._retired_worker.join(3)
                    self.assertTrue(capture.restart_ready())

    def test_active_query_failure_is_visible_and_recovers(self):
        ctrl,_,_,call,android,capture,_,_=self.product_journal()
        now=int(time.time()*1000)
        android.fail=True
        capture.scan(android.boundary,now,{},lambda:True)
        state=call("state")
        self.assertEqual(state["capture_status"],"active_query_retry")
        self.assertTrue(ctrl.active_capture_allowed())
        self.assertEqual(ctrl.capture_presentation(ctrl.account_context())[0],"active_query_retry")
        android.fail=False
        android.entries=[Posted(post=now)]
        capture.scan(android.boundary,now,{},lambda:True)
        self.assertEqual(call("state")["capture_status"],"active_capture_running")
        self.assertEqual(call("query")["total"],1)

    def test_pending_revisions_and_hide_text_do_not_cancel_capture(self):
        ctrl,source,_,call,android,capture,_,_=self.product_journal()
        entered,release=threading.Event(),threading.Event()
        original=ctrl._operate
        def blocked(*args):
            if args[2]=="stats":
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test_timeout")
            return original(*args)
        ctrl._operate=blocked
        self.addCleanup(release.set)
        ctrl.request("stats",{},lambda _:None)
        self.assertTrue(entered.wait(2))
        now=int(time.time()*1000)
        android.entries=[Posted(post=now)]
        seen=capture.scan(android.boundary,now,{},lambda:True)
        android.entries=[Posted(post=now+1)]
        seen=capture.scan(android.boundary,now,seen,lambda:True)
        for _ in range(3):
            seen=capture.scan(android.boundary,now,seen,lambda:True)
        reply=queue.Queue()
        ctrl.request("settings",{"patch":{"hide_text":True}},reply.put)
        release.set()
        self.assertTrue(reply.get(timeout=3)["ok"])
        self.assertEqual(call("query")["total"],2)
        source.stop.assert_not_called()

    def test_removed_controls_are_rejected(self):
        ctrl,_,_,call,_,_,_,_=self.product_journal()
        for change in ({"recording":False},{"categories":[]},{"accounts":[]},{"consent":False}):
            reply=queue.Queue()
            ctrl.request("settings",{"patch":change},reply.put)
            self.assertFalse(reply.get(timeout=3)["ok"])
        self.assertTrue(ctrl.active_capture_allowed())
        self.assertNotIn("categories",call("state")["policy"])

    def test_unload_cancels_pending_capture(self):
        ctrl,source,_,call,android,capture,path,crypto=self.product_journal()
        entered,release=threading.Event(),threading.Event()
        original=ctrl._operate
        def blocked(*args):
            if args[2]=="stats":
                entered.set()
                release.wait(3)
            return original(*args)
        ctrl._operate=blocked
        self.addCleanup(release.set)
        ctrl.request("stats",{},lambda _:None)
        self.assertTrue(entered.wait(2))
        now=int(time.time()*1000)
        android.entries=[Posted(post=now)]
        capture.scan(android.boundary,now,{},lambda:True)
        ctrl.stop()
        self.assertFalse(ctrl.active_capture_allowed())
        release.set()
        self.assertTrue(ctrl.join(3))
        repo=Repository(path,crypto)
        try:
            self.assertEqual(repo.count(),0)
        finally:
            repo.close()
        source.stop.assert_called()

    def test_clean_reload_preserves_recording_intent_and_history(self):
        ctrl,_,provider,call,android,capture,path,crypto=self.product_journal()
        now=int(time.time()*1000)
        android.entries=[Posted(post=now)]
        capture.scan(android.boundary,now,{},lambda:True)
        self.assertEqual(call("query")["total"],1)
        ctrl.stop()
        self.assertTrue(ctrl.join(3))
        repo=Repository(path,crypto)
        try:
            self.assertNotIn("capture_session_open",repo.get_settings())
            self.assertNotIn("policy",repo.get_settings())
        finally:
            repo.close()
        restored=JournalController(lambda:(path,crypto),provider,lambda fn:fn(),product_capture=True)
        started=threading.Event()
        def start(**kw):
            started.set()
            return "active_capture_running"
        source=Mock(start=Mock(side_effect=start),stop=Mock(return_value="stopped"))
        try:
            restored.defer_product_capture(source)
            restored.open_session()
            self.assertTrue(started.wait(3))
            reply=queue.Queue()
            restored.request("state",{},reply.put)
            state=reply.get(timeout=3)["data"]
            self.assertNotIn("consent",state["policy"])
            self.assertTrue(state["policy"]["recording"])
            self.assertTrue(restored.active_capture_allowed())
            self.assertEqual(state["count"],1)
        finally:
            restored.stop()
            self.assertTrue(restored.join(3))

    def test_unknown_bucket_is_queryable_without_account_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"history.sqlite"
            crypto=TestCrypto()
            events=queue.Queue()
            provider=Mock(return_value=("a",("a",)))
            ctrl=JournalController(lambda:(path,crypto),provider,events.put,
                                   product_capture=True)
            source=SimpleNamespace(start=lambda **kw:"active_capture_running",
                                   stop=lambda:"stopped",restart_ready=lambda:True)
            def call(op,params=None):
                result=[]
                ctrl.request(op,params or {},result.append)
                until=time.monotonic()+3
                while not result: events.get(timeout=max(.01,until-time.monotonic()))()
                self.assertTrue(result[0]["ok"],result[0])
                return result[0]["data"]
            try:
                ctrl.defer_product_capture(source)
                ctrl.open_session()
                call("state")
                self.assertIsNotNone(ctrl.capture_ticket(UNKNOWN_ACCOUNT,UNKNOWN_SOURCE,"unknown",False))
                android=FakeAndroid()
                now=int(time.time()*1000)
                android.entries=[Posted(post=now)]
                capture=ActiveNotificationCapture(None,ctrl.submit,ctrl.capture_ticket,
                    ctrl.capture_ticket_valid,ctrl.capture_diagnostic,ctrl.active_capture_allowed)
                capture.scan(android.boundary,now,{},lambda:True)
                rows=call("query")["rows"]
                self.assertEqual(len(rows),1)
                self.assertEqual(rows[0]["account"],UNKNOWN_ACCOUNT)
                self.assertEqual(call("query",{"account":"a"})["total"],0)
                self.assertEqual(call("query",{"all_accounts":True,"account":UNKNOWN_ACCOUNT})["total"],1)
                # An untitled published notification is still admissible.
                untitled=Posted(key="untitled",post=now,title=None,text="visible")
                titled=Posted(key="new",post=now,title="Other title",text="admitted")
                android.entries=[untitled,titled]
                capture.scan(android.boundary,now,{},lambda:True)
                self.assertEqual(untitled.notification.extras.reads,["android.title","android.text"])
                self.assertEqual(call("query")["total"],3)
                # Attribution is not a precondition for capture. The unknown
                # bucket remains separate through an account-provider failure.
                provider.side_effect=RuntimeError("account unavailable")
                ctrl.account_context()
                android.entries=[Posted(key="third",post=now,title="Third")]
                capture.scan(android.boundary,now,{},lambda:True)
                provider.side_effect=None
                ctrl.account_context()
                self.assertEqual(call("query")["total"],4)
                self.assertEqual(call("query")["total"],4)
            finally:
                ctrl.stop()
                self.assertTrue(ctrl.join(3))
            repo=Repository(path,crypto)
            try:
                self.assertEqual(repo.query((UNKNOWN_ACCOUNT,))[1],4)
            finally: repo.close()

    def test_source_start_failure_is_retried_only_while_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl=JournalController(lambda:(Path(tmp)/"history.sqlite",TestCrypto()),
                                   lambda:("a",("a",)),lambda fn:fn(),product_capture=True)
            retried=threading.Event()
            source=Mock()
            source.stop.return_value="stopped"
            source.restart_ready.return_value=True
            def start(**kw):
                if source.start.call_count==1: return "blocked_capture_binding"
                retried.set()
                return "active_capture_running"
            source.start.side_effect=start
            def call(op,params=None):
                result=queue.Queue()
                ctrl.request(op,params or {},result.put)
                return result.get(timeout=3)
            try:
                ctrl.defer_product_capture(source)
                ctrl.open_session()
                self.assertTrue(call("state")["ok"])
                result=call("state")
                self.assertTrue(result["ok"])
                self.assertEqual(result["data"]["capture_status"],"active_capture_retry")
                self.assertTrue(retried.wait(3))
                result=call("state")
                self.assertEqual(result["data"]["capture_status"],"active_capture_running")
                ctrl.stop()
                self.assertFalse(ctrl.active_capture_allowed())
                self.assertEqual(source.start.call_count,2)
            finally:
                ctrl.stop()
                self.assertTrue(ctrl.join(3))
