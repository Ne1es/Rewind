"""Host integration of the controlled pipeline, not Android publication proof."""
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from dataclasses import replace
from unittest.mock import Mock

from plugin.src.android_capture import Metadata, Payload
from plugin.src.capture_adapter import CaptureAdapter
from plugin.src.qa_diagnostics import Diagnostics
from plugin.src.rewind_controller import JournalController
from plugin.src.rewind_core import Repository
from test_android_capture import FakeBoundary
from test_core import TestCrypto


class ControlledChainTests(unittest.TestCase):
    def test_synthetic_publication_to_encrypted_history_and_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"journal.sqlite"
            crypto=TestCrypto()
            diagnostics=Diagnostics({},1)
            callbacks=queue.Queue()
            controller=JournalController(lambda:(path,crypto),lambda:("101",("101",)),
                callbacks.put,allow_experimental_capture=True,
                qa_pairs=(("101","202"),),qa_diagnostics=diagnostics)
            adapter=CaptureAdapter(None,controller.submit,controller.capture_ticket,
                controller.capture_ticket_valid,diagnostics.count,diagnostics.measure)
            boundary=FakeBoundary()
            now=int(time.time()*1000)
            marker="REWIND_QA_SYNTHETIC_CHAIN_001"
            boundary.time=now
            boundary.meta=Metadata(101,202,303,now//1000*1000,False)
            boundary.notification.payload=Payload("synthetic title","synthetic sender",marker,boundary.meta.date_ms)

            def call(op,params=None):
                result=[]
                controller.request(op,params or {},result.append)
                deadline=time.monotonic()+3
                while not result:
                    callbacks.get(timeout=max(.01,deadline-time.monotonic()))()
                self.assertTrue(result[0]["ok"],result[0])
                return result[0]["data"]

            def drain():
                worker=threading.Thread(target=adapter._binding._pending.join,daemon=True)
                worker.start()
                worker.join(2)
                self.assertFalse(worker.is_alive())

            try:
                controller.open_session()
                source=Mock()
                source.start.side_effect=lambda **kw:adapter.start(boundary=boundary,**kw)
                source.stop.side_effect=adapter.stop
                controller.defer_experimental_capture(source)
                self.assertEqual(call("state")["capture_status"],"experimental_capture_ready")
                source.start.assert_not_called()
                self.assertFalse(boundary.hooks)
                self.assertEqual(call("query")["total"],0)
                self.assertFalse(boundary.payload_reads)
                call("settings",{"patch":{"consent":True,"recording":False,"accounts":["101"]}})
                source.start.assert_not_called()
                self.assertFalse(boundary.hooks)
                self.assertEqual(call("query")["total"],0)
                state=call("settings",{"patch":{"recording":True}})
                self.assertEqual(state["capture_status"],"experimental_capture_binding")
                self.assertTrue(state["policy"]["recording"])
                source.start.assert_called_once_with(runtime_evidence=True)
                self.assertTrue(boundary.hooks)
                allowed_meta=boundary.meta
                boundary.meta=replace(allowed_meta,dialog=999)
                boundary.event()
                drain()
                self.assertFalse(boundary.payload_reads)
                self.assertEqual(call("query")["total"],0)
                boundary.meta=allowed_meta
                boundary.current=None
                boundary.event(publish=False)
                drain()
                self.assertEqual(call("query")["total"],0)
                boundary.event()
                drain()
                boundary.event()
                drain()
                result=call("query",{"search":marker})
                self.assertEqual(result["total"],1)
                row=result["rows"][0]
                self.assertEqual((row["account"],row["dialog"],row["message"],row["text"]),
                    ("101","202","303",marker))
                self.assertEqual(call("detail",{"id":row["id"]})["text"],marker)
                call("settings",{"patch":{"recording":False}})
                self.assertFalse(boundary.hooks)
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                source.stop.assert_called_once_with()
                self.assertEqual(call("query")["total"],1)
                report=controller.qa_report()
                counters=json.loads(report)["counters"]
                self.assertEqual(counters["saved"],1)
                self.assertEqual(counters["duplicate"],1)
                self.assertEqual(counters["publication_confirmed"],2)
                self.assertEqual(counters["recording_stop_committed"],2)
                self.assertNotIn(marker,report)
                for file in path.parent.glob("journal.sqlite*"):
                    self.assertNotIn(marker.encode(),file.read_bytes())
            finally:
                controller.stop()
                self.assertTrue(controller.join(3))

    def test_scope_loss_detaches_and_does_not_resume_automatically(self):
        with tempfile.TemporaryDirectory() as tmp:
            scope=["101",("101",)]
            path=Path(tmp)/"journal.sqlite"
            crypto=TestCrypto()
            callbacks=queue.Queue()
            controller=JournalController(lambda:(path,crypto),
                lambda:tuple(scope),callbacks.put,allow_experimental_capture=True,
                qa_pairs=(("101","202"),))
            adapter=CaptureAdapter(None,controller.submit,controller.capture_ticket,controller.capture_ticket_valid)
            boundary=FakeBoundary()
            source=Mock()
            source.start.side_effect=lambda **kw:adapter.start(boundary=boundary,**kw)
            source.restart_ready.side_effect=adapter.restart_ready
            detached=threading.Event()
            def stop():
                result=adapter.stop()
                detached.set()
                return result
            source.stop.side_effect=stop
            def call(op,params=None):
                result=[]
                controller.request(op,params or {},result.append)
                deadline=time.monotonic()+3
                while not result:
                    callbacks.get(timeout=max(.01,deadline-time.monotonic()))()
                self.assertTrue(result[0]["ok"])
                return result[0]["data"]
            try:
                controller.defer_experimental_capture(source)
                controller.open_session()
                call("state")
                state=call("settings",{"patch":{"consent":True,"recording":True,"accounts":["101"]}})
                self.assertTrue(state["policy"]["recording"])
                # Exclude the journal loop from observing either transition.
                # The actual admission path must latch the violation itself.
                with controller._mutex:
                    old=controller.capture_ticket("101","202","personal",False)
                    self.assertIsNotNone(old)
                    scope[1]=("101","999")
                    self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                    scope[1]=("101",)
                    controller.account_context()
                    self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                    self.assertFalse(controller.capture_ticket_valid(old,"101","202","personal",False))
                    self.assertFalse(detached.is_set())
                    # The hooks are still installed, but must not authorize
                    # a post after the observed scope violation.
                    boundary.event()
                    self.assertFalse(boundary.payload_reads)
                    self.assertEqual(boundary.active_calls,0)
                self.assertTrue(detached.wait(3))
                self.assertFalse(boundary.hooks)
                state=call("state")
                self.assertEqual(state["capture_status"],"manual_account_blocked")
                self.assertFalse(state["policy"]["recording"])
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                source.start.assert_called_once()
                self.assertEqual(call("query")["total"],0)
            finally:
                controller.stop()
                self.assertTrue(controller.join(3))
            repo=Repository(path,crypto)
            try:
                self.assertFalse(repo.get_settings()["policy"]["recording"])
            finally:
                repo.close()

    def test_inflight_stop_restart_and_account_reselection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"journal.sqlite"
            crypto=TestCrypto()
            callbacks=queue.Queue()
            controller=JournalController(lambda:(path,crypto),lambda:("101",("101",)),
                callbacks.put,allow_experimental_capture=True,qa_pairs=(("101","202"),))
            adapter=CaptureAdapter(None,controller.submit,controller.capture_ticket,controller.capture_ticket_valid)
            boundary=FakeBoundary()
            now=int(time.time()*1000)
            boundary.time=now
            boundary.meta=Metadata(101,202,303,now//1000*1000,False)
            marker="REWIND_QA_RESTART"
            boundary.notification.payload=Payload("synthetic title","synthetic sender",marker,boundary.meta.date_ms)
            source=Mock()
            source.start.side_effect=lambda **kw:adapter.start(boundary=boundary,**kw)
            source.stop.side_effect=adapter.stop
            source.restart_ready.side_effect=adapter.restart_ready
            entered,release=threading.Event(),threading.Event()
            def call(op,params=None):
                result=[]
                controller.request(op,params or {},result.append)
                deadline=time.monotonic()+3
                while not result:
                    callbacks.get(timeout=max(.01,deadline-time.monotonic()))()
                self.assertTrue(result[0]["ok"],result[0])
                return result[0]["data"]
            try:
                controller.defer_experimental_capture(source)
                controller.open_session()
                call("state")
                state=call("settings",{"patch":{"consent":True,"recording":True,"accounts":["101"]}})
                self.assertEqual(state["capture_status"],"experimental_capture_binding")
                old=adapter._binding._worker
                boundary.active_gate=(entered,release)
                boundary.event()
                self.assertTrue(entered.wait(1))
                state=call("settings",{"patch":{"recording":False}})
                self.assertFalse(state["policy"]["recording"])
                self.assertFalse(boundary.hooks)
                self.assertTrue(old.is_alive())
                state=call("settings",{"patch":{"recording":True}})
                self.assertEqual(state["capture_status"],"blocked_capture_worker")
                self.assertTrue(state["policy"]["recording"])
                self.assertFalse(boundary.hooks)
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                for _ in range(3):
                    self.assertEqual(call("state")["capture_status"],"blocked_capture_worker")
                self.assertEqual(source.start.call_count,2)
                release.set()
                old.join(2)
                self.assertFalse(old.is_alive())
                self.assertFalse(boundary.payload_reads)
                boundary.active_gate=None
                deadline=time.monotonic()+3
                while call("state")["capture_status"]!="experimental_capture_binding":
                    self.assertLess(time.monotonic(),deadline)
                self.assertIsNot(adapter._binding._worker,old)
                self.assertTrue(adapter._binding._worker.is_alive())
                self.assertEqual(source.start.call_count,3)
                boundary.event()
                drained=threading.Event()
                binding=adapter._binding
                def drain():
                    binding._pending.join()
                    drained.set()
                threading.Thread(target=drain,daemon=True).start()
                self.assertTrue(drained.wait(2))
                self.assertEqual(call("query",{"search":marker})["total"],1)
                state=call("settings",{"patch":{"accounts":[]}})
                self.assertFalse(state["policy"]["recording"])
                self.assertFalse(boundary.hooks)
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                state=call("settings",{"patch":{"accounts":["101"]}})
                self.assertFalse(state["policy"]["recording"])
                self.assertFalse(boundary.hooks)
                self.assertEqual(source.start.call_count,3)
                self.assertEqual(call("query")["total"],1)
            finally:
                release.set()
                controller.stop()
                self.assertTrue(controller.join(3))
            repo=Repository(path,crypto)
            try:
                self.assertFalse(repo.get_settings()["policy"]["recording"])
                self.assertEqual(repo.count(),1)
            finally:
                repo.close()

    def test_unload_during_start_closes_admission_without_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller=JournalController(lambda:(Path(tmp)/"journal.sqlite",TestCrypto()),
                lambda:("101",("101",)),lambda fn:fn(),allow_experimental_capture=True,
                qa_pairs=(("101","202"),))
            entered,release,returned,detached=threading.Event(),threading.Event(),threading.Event(),threading.Event()
            source=Mock()
            def start(**_):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test_timeout")
                return "experimental_capture_binding"
            def stop():
                detached.set()
                return "stopped"
            source.start.side_effect=start
            source.stop.side_effect=stop
            def unload():
                controller.stop()
                returned.set()
            try:
                controller.defer_experimental_capture(source)
                controller.open_session()
                controller.request("settings",{"patch":{"consent":True,"recording":True,"accounts":["101"]}},lambda _:None)
                self.assertTrue(entered.wait(3))
                worker=threading.Thread(target=unload,daemon=True)
                worker.start()
                self.assertTrue(returned.wait(1))
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                release.set()
                self.assertTrue(detached.wait(3))
                self.assertTrue(controller.join(3))
                self.assertEqual(controller._capture_status,"stopped")
            finally:
                release.set()
                controller.stop()
                self.assertTrue(controller.join(3))

    def test_revocation_during_start_never_publishes_live_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            callbacks=queue.Queue()
            controller=JournalController(lambda:(Path(tmp)/"journal.sqlite",TestCrypto()),
                lambda:("101",("101",)),callbacks.put,allow_experimental_capture=True,
                qa_pairs=(("101","202"),))
            entered,release,detached=threading.Event(),threading.Event(),threading.Event()
            source=Mock()
            def start(**_):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test_timeout")
                return "experimental_capture_binding"
            def stop():
                detached.set()
                return "stopped"
            source.start.side_effect=start
            source.stop.side_effect=stop
            def call(op,params=None):
                result=[]
                controller.request(op,params or {},result.append)
                deadline=time.monotonic()+3
                while not result:
                    callbacks.get(timeout=max(.01,deadline-time.monotonic()))()
                return result[0]
            try:
                controller.defer_experimental_capture(source)
                controller.open_session()
                self.assertTrue(call("state")["ok"])
                controller.request("settings",{"patch":{"consent":True,"recording":True,"accounts":["101"]}},lambda _:None)
                self.assertTrue(entered.wait(3))
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                controller.request("settings",{"patch":{"consent":False,"recording":False}},lambda _:None)
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                release.set()
                self.assertTrue(detached.wait(3))
                state=call("state")["data"]
                self.assertEqual(state["capture_status"],"experimental_capture_ready")
                self.assertFalse(state["policy"]["recording"])
                self.assertFalse(state["policy"]["consent"])
                self.assertIsNone(controller.capture_ticket("101","202","personal",False))
                source.start.assert_called_once()
            finally:
                release.set()
                controller.stop()
                self.assertTrue(controller.join(3))


if __name__=="__main__":
    unittest.main()
