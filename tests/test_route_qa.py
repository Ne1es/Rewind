"""Metadata-only probe contract; fake boundary, not Android proof."""
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from plugin.src.route_qa import AndroidRouteBoundary, RouteProbe


class Boundary:
    def __init__(self):
        self.scope=(0,101)
        self.callbacks=[]
        self.removed=[]
        self.compatible=True
        self.classify=Mock(return_value="allowed_route")
        self.remove_ok=True

    def receiver(self): return self.scope
    def prepare(self): return self.compatible
    def install(self,callback):
        self.callbacks.append(callback)
        return len(self.callbacks)
    def remove(self,handle):
        self.removed.append(handle)
        return self.remove_ok


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.boundary=Boundary()
        self.now=100.0
        self.scheduled=[]
        self.probe=RouteProbe(self.boundary,lambda cb,ms:self.scheduled.append((cb,ms)),clock=lambda:self.now)
        self.addCleanup(self.probe.stop)

    def report(self): return json.loads(self.probe.report())

    def test_idle_invalid_and_explicit_start(self):
        self.assertEqual(self.boundary.callbacks,[])
        for invalid in ("", "101", "0", "1.5", " 202", "２０２", "9223372036854775808", "0202"):
            self.assertFalse(self.probe.start(invalid,confirmed=True))
        self.assertFalse(self.probe.start("202",confirmed=False))
        self.assertEqual(self.boundary.callbacks,[])
        self.assertTrue(self.probe.start("202",confirmed=True))
        self.assertFalse(self.probe.start("303",confirmed=True))
        self.assertEqual(len(self.boundary.callbacks),1)
        self.assertEqual(self.scheduled[0][1],120000)
        self.assertEqual(self.report()["state"],"running")

    def test_counts_only_and_stop_inert(self):
        self.assertTrue(self.probe.start("202",confirmed=True))
        cb=self.boundary.callbacks[-1]
        self.boundary.classify.side_effect=["allowed_route","foreign_dialog","foreign_account","unsupported_route"]
        for _ in range(4): cb(object())
        report=self.report()
        self.assertEqual(report["counters"]["observed"],4)
        for code in ("allowed_route","foreign_dialog","foreign_account","unsupported_route"):
            self.assertEqual(report["counters"][code],1)
        self.assertNotIn("202",self.probe.report())
        self.probe.stop()
        cb(object())
        self.assertEqual(self.boundary.classify.call_count,4)
        self.assertEqual(self.boundary.removed,[1])
        self.assertEqual(self.report()["state"],"stopped")

    def test_inflight_observation_discarded_after_stop(self):
        self.assertTrue(self.probe.start("202",confirmed=True))
        entered,release=threading.Event(),threading.Event()
        def delayed(*args):
            entered.set()
            if not release.wait(2): raise AssertionError("test timeout")
            return "allowed_route"
        self.boundary.classify.side_effect=delayed
        thread=threading.Thread(target=self.boundary.callbacks[-1],args=(object(),))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.probe.stop()
            self.assertEqual(self.report()["state"],"stopped")
            self.assertTrue(self.report()["draining"])
            self.assertFalse(self.probe.start("303",confirmed=True))
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.report()["counters"]["observed"],0)
        self.assertFalse(self.report()["draining"])
        self.assertTrue(self.probe.start("303",confirmed=True))

    def test_stale_callback_and_timeout_cannot_touch_new_session(self):
        self.assertTrue(self.probe.start("202",confirmed=True))
        old=self.boundary.callbacks[-1]
        timeout=self.scheduled[-1][0]
        self.probe.stop()
        self.assertTrue(self.probe.start("303",confirmed=True))
        old(object())
        timeout()
        self.assertEqual(self.boundary.classify.call_count,0)
        self.assertEqual(self.report()["state"],"running")
        self.boundary.callbacks[-1](object())
        self.assertEqual(self.report()["counters"]["allowed_route"],1)

    def test_expired_session_does_not_read_metadata_even_if_timer_delayed(self):
        self.assertTrue(self.probe.start("202",confirmed=True))
        self.now+=120
        self.boundary.callbacks[-1](object())
        self.boundary.classify.assert_not_called()
        self.assertEqual(self.report()["state"],"expired")

    def test_scope_change_and_exception_fail_closed_without_details(self):
        self.assertTrue(self.probe.start("202",confirmed=True))
        self.boundary.classify.return_value="scope_changed"
        cb=self.boundary.callbacks[-1]
        cb(object())
        cb(object())
        self.assertEqual(self.boundary.classify.call_count,1)
        self.assertEqual(self.report()["state"],"scope_changed")
        self.probe.stop()
        self.assertTrue(self.probe.start("202",confirmed=True))
        self.boundary.classify.side_effect=RuntimeError("PRIVATE_MESSAGE")
        self.boundary.callbacks[-1](object())
        self.assertEqual(self.report()["state"],"failed")
        self.assertNotIn("PRIVATE_MESSAGE",self.probe.report())

    def test_failed_detach_never_rearms(self):
        self.assertTrue(self.probe.start("202",confirmed=True))
        self.boundary.remove_ok=False
        self.probe.stop()
        self.assertFalse(self.probe.start("303",confirmed=True))
        self.boundary.callbacks[-1](object())
        self.boundary.classify.assert_not_called()
        self.assertEqual(self.report()["state"],"detach_failed")

    def test_no_hook_when_preflight_unavailable(self):
        self.boundary.compatible=False
        self.assertFalse(self.probe.start("202",confirmed=True))
        self.assertFalse(self.boundary.callbacks)

    def test_stop_invalidates_consent_not_yet_used_and_close_is_permanent(self):
        epoch=self.probe.consent_epoch()
        self.probe.stop()
        self.assertFalse(self.probe.start("202",confirmed=True,expected_epoch=epoch))
        self.assertTrue(self.probe.start("202",confirmed=True,expected_epoch=self.probe.consent_epoch()))
        self.probe.close()
        self.assertFalse(self.probe.start("202",confirmed=True))
        self.assertEqual(self.report()["hook_state"],"not_installed")

    def test_stop_during_install_discards_handle_and_never_arms(self):
        entered,release=threading.Event(),threading.Event()
        result=[]
        original=self.boundary.install
        def delayed(callback):
            handle=original(callback)
            entered.set()
            if not release.wait(2): raise AssertionError("test timeout")
            return handle
        self.boundary.install=delayed
        thread=threading.Thread(target=lambda:result.append(self.probe.start("202",confirmed=True)))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.probe.stop()
            self.boundary.callbacks[-1](object())
            self.assertFalse(self.probe.start("303",confirmed=True))
            self.boundary.classify.assert_not_called()
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result,[False])
        self.assertEqual(self.boundary.removed,[1])
        self.assertEqual(self.report()["hook_state"],"not_installed")
        self.boundary.install=original
        self.assertTrue(self.probe.start("303",confirmed=True))

    def test_expiry_discards_inflight_result(self):
        self.assertTrue(self.probe.start("202",confirmed=True))
        def delayed(*_):
            self.now+=120
            return "allowed_route"
        self.boundary.classify.side_effect=delayed
        self.boundary.callbacks[-1](object())
        self.assertEqual(self.report()["state"],"expired")
        self.assertEqual(self.report()["counters"]["observed"],0)

    def test_timer_failure_detaches_and_stays_inert(self):
        self.probe._schedule=Mock(side_effect=RuntimeError("PRIVATE_TIMER"))
        self.assertFalse(self.probe.start("202",confirmed=True))
        self.boundary.callbacks[-1](object())
        self.boundary.classify.assert_not_called()
        self.assertEqual(self.boundary.removed,[1])
        self.assertEqual(self.report()["failure"],"timer_failed")


class StrictJavaRouteTests(unittest.TestCase):
    def test_preflight_requires_exact_void_holder_method_and_fields(self):
        import sys
        from types import ModuleType
        import importlib
        qa_diagnostics=importlib.import_module("plugin.src.qa_diagnostics")
        accesses=[]
        controller="org.telegram.messenger.NotificationsController"
        holder_name=controller+"$1NotificationHolder"
        base_name="org.telegram.messenger.BaseController"
        types={"this$0":controller,"dialogId":"long","topicId":"long","story":"boolean","currentAccount":"int"}
        class Field:
            def __init__(self,name): self.name=name
            def getType(self): return SimpleNamespace(getName=lambda:types[self.name])
            def setAccessible(self,value): self.accessible=value
        method=SimpleNamespace(getParameterCount=lambda:0,getReturnType=lambda:SimpleNamespace(getName=lambda:"void"),
                               setAccessible=Mock())
        class Owner:
            def __init__(self,name): self.name=name
            def getDeclaredMethod(self,name,*args):
                accesses.append((self.name,name,args))
                if self.name!=holder_name or name!="call" or args:
                    raise AssertionError("unexpected method")
                return method
            def getDeclaredField(self,name):
                accesses.append((self.name,name))
                if (self.name,name) not in ((holder_name,"this$0"),(holder_name,"dialogId"),
                    (holder_name,"topicId"),(holder_name,"story"),(base_name,"currentAccount")):
                    raise AssertionError("unexpected field")
                return Field(name)
        hook_utils=ModuleType("hook_utils")
        hook_utils.java_class=lambda name:Owner(name) if name in (holder_name,base_name) else None
        with patch.dict(sys.modules,{"hook_utils":hook_utils}),patch.object(
                qa_diagnostics,"runtime_environment",return_value={}),patch.object(
                qa_diagnostics,"compatible_environment",return_value=True):
            boundary=AndroidRouteBoundary(None)
            self.assertTrue(boundary.prepare())
            self.assertEqual(accesses,[(holder_name,"call",()),(holder_name,"this$0"),
                (holder_name,"dialogId"),(holder_name,"topicId"),(holder_name,"story"),
                (base_name,"currentAccount")])
            self.assertIs(boundary._method,method)
            types["dialogId"]="java.lang.String"
            self.assertFalse(AndroidRouteBoundary(None).prepare())
            types["dialogId"]="long"
            method.getParameterCount=lambda:1
            self.assertFalse(AndroidRouteBoundary(None).prepare())

    def test_only_allowed_metadata_is_read_and_foreign_is_rejected_first(self):
        boundary=AndroidRouteBoundary(None)
        boundary.receiver=lambda:(0,101)
        accesses=[]
        holder,controller=object(),object()
        values={"this$0":controller,"currentAccount":0,"dialogId":202,"story":False,"topicId":0}
        class Field:
            def __init__(self,name,method,receiver):
                self.name,self.method,self.owner=name,method,receiver
            def __getattr__(self,name):
                if name!=self.method: raise AssertionError("unexpected reflection method")
                def read(receiver):
                    if receiver is not self.owner: raise AssertionError("wrong receiver")
                    accesses.append(self.name)
                    return values[self.name]
                return read
        boundary._fields={name:Field(name,method,controller if name=="currentAccount" else holder)
                          for name,method in (("this$0","get"),("currentAccount","getInt"),
                            ("dialogId","getLong"),("story","getBoolean"),("topicId","getLong"))}
        class Param:
            @property
            def thisObject(self): return holder
            def __getattr__(self,name): raise AssertionError("notification args/result must not be read")
        param=Param()
        pair=(0,101,202)
        self.assertEqual(boundary.classify(param,pair),"allowed_route")
        self.assertEqual(accesses,["this$0","currentAccount","dialogId","story","topicId"])
        accesses.clear()
        values["story"]=True
        self.assertEqual(boundary.classify(param,pair),"unsupported_route")
        self.assertEqual(accesses,["this$0","currentAccount","dialogId","story"])
        accesses.clear()
        values["story"]=False
        values["topicId"]=4
        self.assertEqual(boundary.classify(param,pair),"unsupported_route")
        self.assertEqual(accesses,["this$0","currentAccount","dialogId","story","topicId"])
        accesses.clear()
        values["topicId"]=0
        values["dialogId"]=303
        self.assertEqual(boundary.classify(param,pair),"foreign_dialog")
        self.assertEqual(accesses,["this$0","currentAccount","dialogId"])
        accesses.clear()
        values["currentAccount"]=1
        self.assertEqual(boundary.classify(param,pair),"foreign_account")
        self.assertEqual(accesses,["this$0","currentAccount"])
        accesses.clear()
        boundary.receiver=lambda:(0,999)
        self.assertEqual(boundary.classify(param,pair),"scope_changed")
        self.assertEqual(accesses,[])

    def test_receiver_never_reads_foreign_account_identity(self):
        import sys
        from types import ModuleType
        identity=Mock(return_value=101)
        foreign_identity=Mock(side_effect=AssertionError("foreign identity"))
        one=SimpleNamespace(isClientActivated=lambda:True,getClientUserId=identity)
        other=SimpleNamespace(isClientActivated=lambda:False,getClientUserId=foreign_identity)
        config=SimpleNamespace(selectedAccount=0,MAX_ACCOUNT_COUNT=2,
                               getInstance=lambda slot:(one,other)[slot])
        messenger=ModuleType("org.telegram.messenger")
        messenger.UserConfig=config
        boundary=AndroidRouteBoundary(None)
        with patch.dict(sys.modules,{"org.telegram.messenger":messenger}):
            self.assertEqual(boundary.receiver(),(0,101))
            other.isClientActivated=lambda:True
            self.assertIsNone(boundary.receiver())
        identity.assert_called_once_with()
        foreign_identity.assert_not_called()
