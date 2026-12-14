"""Synthetic SDK boundary. No Android, real notification or account data."""
import unittest
import sys
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from plugin.src.capture_adapter import CaptureAdapter
from plugin.src.android_capture import ActivePost, AndroidBoundary, Holder, Metadata, Payload, MAX_PENDING


class Param:
    def __init__(self, obj, *args, failed=False):
        self.thisObject = obj
        self.args = args
        self.failed = failed
    def hasThrowable(self):
        return self.failed
    def getResult(self):
        raise AssertionError("prepublication formatter result must never be read")


class FakeBoundary:
    def __init__(self):
        self.hooks = {}
        self.removed = []
        self.fail_install = None
        self.fail_remove = False
        self.supported = True
        self.meta = Metadata(101, 202, 303, 1000, False)
        self.controller = object()
        self.message = object()
        self.token = object()
        self.holder = Holder(404, self.token)
        self.payload_reads = []
        self.notification = SimpleNamespace(
            token=self.token, summary=False, side_channel=False,
            payload=Payload("synthetic title", "synthetic sender", "displayed", 1000))
        self.current = None
        self.time = 2000
        self.safe = True
        self.active_script = []
        self.active_gate = None
        self.active_calls = 0

    def compatible(self):
        return self.supported
    def install(self, name, before, after):
        if name == self.fail_install:
            return None
        self.hooks[name] = (before, after)
        return name
    def remove(self, name):
        self.removed.append(name)
        if self.fail_remove:
            raise RuntimeError("unhook")
        self.hooks.pop(name, None)
    def now_ms(self):
        return self.time
    def same(self, a, b):
        return a is b
    def candidate(self, controller, message):
        return self.meta if self.safe and controller is self.controller and message is self.message else None
    def holder_for(self, controller, holder, metadata):
        return holder if controller is self.controller and holder is self.holder else None
    def peer_allowed(self, metadata):
        return self.safe and metadata == self.meta
    def matches_local(self, notification, holder, metadata):
        return (notification.token is holder.token and not notification.summary
                and not notification.side_channel)
    def matches(self, notification, holder, metadata):
        if threading.get_ident() == self.hook_thread:
            raise AssertionError("channel query in hook callback")
        return self.matches_local(notification, holder, metadata)
    def active(self, notification_id):
        if threading.get_ident() == self.hook_thread:
            raise AssertionError("active notification query in hook callback")
        assert notification_id == self.holder.notification_id
        self.active_calls += 1
        if self.active_gate:
            entered, release = self.active_gate
            entered.set()
            if not release.wait(2):
                raise AssertionError("test gate timeout")
        if self.active_script:
            return self.active_script.pop(0)
        return self.current
    def payload(self, notification, metadata):
        self.payload_reads.append(notification)
        return notification.payload

    def event(self, *, publish=True, post_ms=None, failed=False, preview=True,
              duplicate_formatter=False, duplicate_post=False, cancel=False,
              change_metadata=False, no_holder=False, tag=None, after_post=None):
        self.hook_thread = threading.get_ident()
        before, after = self.hooks["scope"]
        # Only arg 2 (dialog), 3 (topic), 11 (silent/disabled) are used.
        args = (None, None, self.meta.dialog, 0, None, None, 0, None, 0, False, False, False, 0)
        scope = Param(self.controller, *args)
        before(scope)
        f, g = self.hooks["formatter"]
        fmt = Param(self.controller, self.message, [None], [preview])
        f(fmt)
        g(fmt)
        if duplicate_formatter:
            f(fmt)
            g(fmt)
        h, i = self.hooks["holder"]
        holder = Param(self.holder)
        if not no_holder:
            h(holder)
        p, q = self.hooks["post"]
        post = Param(object(), tag, self.holder.notification_id, self.notification, failed=failed)
        p(post)
        self.time += 1
        if publish:
            self.current = ActivePost("own-key", self.time if post_ms is None else post_ms,
                                      self.notification)
        q(post)
        if duplicate_post:
            p(post)
            q(post)
        if not no_holder:
            i(holder)
        if cancel:
            self.current = None
        if change_metadata:
            self.meta = replace(self.meta, account=999)
        if after_post:
            after_post()
        after(scope)


class ExperimentalCaptureTests(unittest.TestCase):
    def setUp(self):
        self.boundary = FakeBoundary()
        self.accepted = []
        self.policy = True
        self.generation = 1
        self.adapter = CaptureAdapter(None, self.submit,
                                      lambda *args: (self.generation, *args) if self.policy else None,
                                      lambda ticket, *args: self.policy and ticket == (self.generation, *args))

    def submit(self, snapshot, proof, ticket=None):
        self.accepted.append((snapshot, proof, ticket))

    def drain(self):
        # Wait for the actual verifier, with a finite failure deadline.
        binding = self.adapter._binding
        if binding is not None:
            worker = threading.Thread(target=binding._pending.join, daemon=True)
            worker.start()
            worker.join(2)
            self.assertFalse(worker.is_alive(), "verifier did not drain")

    def start(self):
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "experimental_capture_binding")

    def tearDown(self):
        self.adapter.stop()

    def test_default_and_incompatible_are_closed(self):
        self.assertEqual(self.adapter.start(boundary=self.boundary), "blocked_capture_binding")
        self.assertFalse(self.boundary.hooks)
        self.boundary.supported = False
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "blocked_capture_binding")
        self.assertFalse(self.boundary.hooks)

    def test_fresh_published_item_only(self):
        self.start()
        self.boundary.event()
        self.drain()
        self.assertEqual(len(self.accepted), 1)
        snapshot, proof, ticket = self.accepted[0]
        self.assertTrue(proof.permits())
        self.assertEqual(ticket, (1, "101", "202", "personal", False))
        self.assertEqual((snapshot.account, snapshot.dialog, snapshot.message, snapshot.text,
                          snapshot.published_ms, snapshot.revision),
                         ("101", "202", "303", "displayed", 2001, "original"))
        self.assertEqual(self.boundary.payload_reads, [self.boundary.notification])
        self.boundary.event()
        self.drain()
        self.assertEqual(self.accepted[1][0].event, snapshot.event)

    def test_manual_diagnostics_distinguish_publication_and_admission(self):
        codes,metrics=[],[]
        self.adapter._diagnostic=codes.append
        self.adapter._measure=lambda key,ms:metrics.append((key,ms))
        self.adapter._submit=lambda *a,**kw:True
        self.start()
        self.boundary.event()
        self.drain()
        self.assertEqual(codes.count("candidate_detected"),1)
        self.assertEqual(codes.count("publication_confirmed"),1)
        self.assertEqual(codes.count("candidate_submitted"),1)
        self.assertEqual(codes.count("candidate_rejected"),0)
        for hook in ("scope","formatter","holder","post"):
            self.assertEqual(codes.count("hook_"+hook+"_registered"),1)
        self.assertTrue(any(key=="hook_callback_ms" and ms>=0 for key,ms in metrics))
        self.assertTrue(any(key=="verification_ms" and ms>=0 for key,ms in metrics))
        self.policy=False
        self.boundary.event()
        self.drain()
        self.assertEqual(codes.count("candidate_rejected"),1)
        self.assertEqual(codes.count("rejected_policy"),1)
        self.assertEqual(codes.count("publication_confirmed"),1)
        self.assertNotIn("displayed",repr(codes))

    def test_no_fresh_post_no_payload(self):
        self.start()
        self.boundary.current = ActivePost("own-key", 1999, self.boundary.notification)
        self.boundary.event(publish=False)
        self.drain()
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])

    def test_ambiguous_or_failed_events_never_read_payload(self):
        self.start()
        for kwargs in ({"preview": False}, {"failed": True}, {"duplicate_formatter": True},
                       {"duplicate_post": True}, {"cancel": True}, {"no_holder": True},
                       {"tag": "unrelated"}, {"post_ms": 1999}, {"post_ms": 9999}):
            with self.subTest(kwargs=kwargs):
                self.boundary.current = None
                self.boundary.event(**kwargs)
                self.drain()
                self.assertEqual(self.accepted, [])
                self.assertEqual(self.boundary.payload_reads, [])

    def test_summary_side_channel_and_policy(self):
        self.start()
        for key in ("summary", "side_channel"):
            setattr(self.boundary.notification, key, True)
            self.boundary.event()
            self.drain()
            setattr(self.boundary.notification, key, False)
        self.boundary.current = None
        self.policy = False
        self.boundary.event()
        self.drain()
        self.policy = True
        self.boundary.current = None
        self.boundary.event(after_post=lambda: setattr(self, "policy", False))
        self.drain()
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])

    def test_identity_change_and_stop_in_flight(self):
        self.start()
        self.boundary.event(change_metadata=True)
        self.drain()
        self.assertEqual(self.boundary.payload_reads, [])
        self.boundary.current = None
        self.boundary.event(after_post=self.adapter.stop)
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])
        self.assertFalse(self.boundary.hooks)

    def test_stop_from_another_thread_releases_scope(self):
        self.start()
        binding = self.adapter._binding
        self.boundary.event(after_post=lambda: self._stop_on_other_thread())
        self.assertIsNone(binding._current_scope)
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])

    def _stop_on_other_thread(self):
        thread = threading.Thread(target=self.adapter.stop)
        thread.start()
        thread.join()

    def test_mismatched_active_key_or_token(self):
        self.start()
        self.boundary.current = ActivePost("prior-key", self.boundary.time, self.boundary.notification)
        self.boundary.event(publish=False)
        self.drain()
        self.boundary.event(after_post=lambda: setattr(
            self.boundary, "current", ActivePost("own-key", self.boundary.time,
            SimpleNamespace(token=object(), summary=False, side_channel=False))))
        self.drain()
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])

    def test_invalid_publication_identity_is_rejected_before_payload(self):
        self.start()
        self.boundary.time=253402300799999
        self.boundary.event()
        self.drain()
        self.assertEqual(self.boundary.payload_reads, [])
        self.assertEqual(self.accepted, [])
        self.boundary.time=2000
        self.boundary.event(after_post=lambda: setattr(
            self.boundary,"current",ActivePost(123,self.boundary.time,self.boundary.notification)))
        self.drain()
        self.assertEqual(self.boundary.payload_reads, [])
        self.assertEqual(self.accepted, [])

    def test_delayed_active_update_and_same_millisecond_stale(self):
        self.start()
        old = ActivePost("own-key", self.boundary.time, self.boundary.notification)
        fresh = ActivePost("own-key", self.boundary.time + 1, self.boundary.notification)
        self.boundary.active_script = [old, old, fresh]
        self.boundary.event(publish=False)
        self.drain()
        self.assertEqual(len(self.accepted), 1)
        self.assertEqual(self.accepted[0][0].published_ms, fresh.published_ms)
        self.assertEqual(self.boundary.active_calls, 3)
        self.assertEqual(len(self.boundary.payload_reads), 1)

    def test_policy_generation_revoked_while_active_query_is_inflight(self):
        self.start()
        entered, release = threading.Event(), threading.Event()
        self.boundary.active_gate = (entered, release)
        self.boundary.event()
        self.assertTrue(entered.wait(1))
        self.generation += 1
        release.set()
        self.drain()
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])

    def test_stop_cancels_queued_and_inflight_candidates(self):
        self.start()
        binding = self.adapter._binding
        entered, release = threading.Event(), threading.Event()
        self.boundary.active_gate = (entered, release)
        self.boundary.event()
        self.assertTrue(entered.wait(1))
        self.boundary.event()
        self.assertEqual(binding._pending.qsize(), 1)
        self.adapter.stop()
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "blocked_capture_worker")
        release.set()
        binding._worker.join(2)
        self.assertFalse(binding._worker.is_alive())
        self.assertEqual(binding._pending.qsize(), 0)
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])

    def test_queue_bound_and_metadata_only(self):
        diagnostics=[]
        self.adapter._diagnostic=diagnostics.append
        self.start()
        binding = self.adapter._binding
        entered, release = threading.Event(), threading.Event()
        self.boundary.active_gate = (entered, release)
        self.boundary.event()
        self.assertTrue(entered.wait(1))
        for _ in range(MAX_PENDING + 5):
            self.boundary.event()
        self.assertEqual(binding._pending.qsize(), MAX_PENDING)
        self.assertEqual(diagnostics.count("verifier_queue_full"),5)
        self.assertEqual(diagnostics.count("candidate_detected"),MAX_PENDING+6)
        with binding._pending.mutex:
            for pending in binding._pending.queue:
                self.assertEqual(set(pending.__slots__),
                                 {"metadata", "ticket", "holder", "before_ms", "deadline"})
                self.assertIsInstance(pending.metadata, Metadata)
                self.assertIs(pending.holder.token, self.boundary.token)
        self.adapter.stop()
        release.set()
        binding._worker.join(2)
        self.assertFalse(binding._worker.is_alive())
        self.assertEqual(self.boundary.payload_reads, [])

    def test_expiry_during_slow_active_query(self):
        with patch("plugin.src.android_capture.VERIFY_WINDOW_MS", 100):
            self.start()
            entered, release = threading.Event(), threading.Event()
            self.boundary.active_gate = (entered, release)
            self.boundary.event()
            self.assertTrue(entered.wait(1))
            # Simulate a blocking platform query exceeding the verification deadline.
            threading.Event().wait(0.12)
            release.set()
            self.drain()
            self.assertEqual(self.accepted, [])
            self.assertEqual(self.boundary.payload_reads, [])

    def test_peer_protection_changes_after_scope(self):
        self.start()
        entered, release = threading.Event(), threading.Event()
        self.boundary.active_gate = (entered, release)
        self.boundary.event()
        self.assertTrue(entered.wait(1))
        self.boundary.safe = False
        release.set()
        self.drain()
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])

    def test_partial_install_failed_detach_blocks_retry(self):
        self.boundary.fail_install = "holder"
        self.boundary.fail_remove = True
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "blocked_capture_detach")
        self.boundary.fail_remove = False
        self.boundary.fail_install = None
        self.assertEqual(self.adapter.stop(), "blocked_capture_detach")
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "blocked_capture_detach")

    def test_partial_install_rolls_back_and_stale_hooks_are_inert(self):
        self.boundary.fail_install = "holder"
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "blocked_capture_binding")
        self.assertEqual(set(self.boundary.removed), {"scope", "formatter"})
        self.assertFalse(self.boundary.hooks)
        self.boundary.fail_install = None
        self.start()
        self.boundary.fail_remove = True
        self.assertEqual(self.adapter.stop(), "blocked_capture_detach")
        self.assertEqual(self.adapter.start(runtime_evidence=True, boundary=self.boundary),
                         "blocked_capture_detach")
        self.boundary.event()
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.boundary.payload_reads, [])


class AndroidMetadataTests(unittest.TestCase):
    """Exercise the real allowlist with synthetic Java-shaped objects."""
    @staticmethod
    def clazz(name):
        return lambda: SimpleNamespace(getName=lambda: name)

    def setUp(self):
        self.boundary = AndroidBoundary.__new__(AndroidBoundary)
        self.boundary._unlocked = lambda: True
        self.boundary.fields = {"currentAccount": SimpleNamespace(getInt=lambda _: 0)}
        self.owner = SimpleNamespace(
            getClass=self.clazz("org.telegram.tgnet.TLRPC$TL_message"),
            id=303, dialog_id=202, peer_id=SimpleNamespace(user_id=101),
            noforwards=False, out=False, from_scheduled=False, mentioned=False,
            reply_to=None, fwd_from=None, post=False, guestchat_via_from=None,
            saved_peer_id=None, quick_reply_shortcut_id=0, action=None, rich_message=None,
            edit_date=0, ttl=0, ttl_period=0, expire_date=0, grouped_id=0,
            via_bot_id=0, via_business_bot_id=0, media=None, date=1)
        self.message = SimpleNamespace(messageOwner=self.owner, currentAccount=0,
            getId=lambda: 303, getSenderId=lambda: 202,
            **{name: False for name in ("isReactionPush","isStoryPush","isStoryMentionPush",
               "isStoryReactionPush","isStoryPushHidden","isLiveStoryPush","isOauthPush","scheduled")},
            **{name: (lambda: False) for name in ("isFcmMessage","isSecret","isSecretMedia",
               "isEphemeral","isVoiceOnce","isPaid","isPaidSuggestedPostProtected","isOut")})
        self.user = SimpleNamespace(min=False, id=202)
        self.full = SimpleNamespace(id=202, noforwards_my_enabled=False,
            noforwards_peer_enabled=False, ttl_period=0,
            getClass=self.clazz("org.telegram.tgnet.TLRPC$TL_userFull"))
        self.dialog = SimpleNamespace(id=202, folder_id=0)
        self.muted = False
        self.preview = True
        self.mc = SimpleNamespace(getUser=lambda _:self.user,
            getUserFull=lambda _:self.full,getDialog=lambda _:self.dialog,
            isDialogMuted=lambda *_:self.muted)
        self.config = SimpleNamespace(getClientUserId=lambda:101, isClientActivated=lambda:True)
        messenger = SimpleNamespace(
            UserConfig=SimpleNamespace(MAX_ACCOUNT_COUNT=4,getInstance=lambda _:self.config),
            DialogObject=SimpleNamespace(isUserDialog=lambda _:True,isEncryptedDialog=lambda _:False),
            UserObject=SimpleNamespace(isReplyUser=lambda _:False,isService=lambda _:False,
                isBot=lambda _:False,OAUTH=888,VERIFY=999),
            MessagesController=SimpleNamespace(getInstance=lambda _:self.mc,
                getNotificationsSettings=lambda _:SimpleNamespace(getBoolean=lambda *_:self.preview)))
        self.modules = patch.dict(sys.modules, {"java.lang":SimpleNamespace(Long=int),
                                               "org.telegram.messenger": messenger})
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def candidate(self):
        return self.boundary.candidate(object(), self.message)

    def test_positive_metadata_and_archive(self):
        self.assertEqual(self.candidate(), Metadata(101,202,303,1000,False))
        self.assertTrue(self.boundary.peer_allowed(Metadata(101,202,303,1000,False)))
        self.dialog.folder_id = 1
        self.assertEqual(self.candidate(), Metadata(101,202,303,1000,True))
        self.assertFalse(self.boundary.peer_allowed(Metadata(101,202,303,1000,False)))
        self.config.getClientUserId = lambda:999
        self.assertFalse(self.boundary.peer_allowed(Metadata(101,202,303,1000,True)))

    def test_no_forwards_and_ephemeral_or_edited(self):
        for obj, field, value in (
            (self.full,"noforwards_peer_enabled",True),
            (self.full,"noforwards_my_enabled",True),
            (self.full,"ttl_period",5), (self.owner,"noforwards",True),
            (self.owner,"ttl",1), (self.owner,"ttl_period",1), (self.owner,"expire_date",1),
            (self.owner,"edit_date",2), (self.owner,"media",SimpleNamespace(
                getClass=self.clazz("org.telegram.tgnet.TLRPC$TL_messageMediaPhoto"))),
            (self.message,"isEphemeral",lambda:True),
            (self.message,"isFcmMessage",lambda:True),
            (self.message,"isSecret",lambda:True),
            (self.full,"getClass",self.clazz("org.telegram.tgnet.TLRPC$TL_userFull_layer150")),
            (self.dialog,"folder_id",2), (self.user,"min",True),
        ):
            with self.subTest(field=field):
                old = getattr(obj, field)
                setattr(obj,field,value)
                self.assertIsNone(self.candidate())
                setattr(obj,field,old)

    def test_unknown_peer_muted_hidden_and_locked(self):
        for field, value in (("full",None),("user",None),("dialog",None),
                             ("muted",True),("preview",False)):
            with self.subTest(field=field):
                old = getattr(self,field)
                setattr(self,field,value)
                self.assertIsNone(self.candidate())
                setattr(self,field,old)
        self.boundary._unlocked = lambda:False
        self.assertIsNone(self.candidate())


class AndroidPayloadTests(unittest.TestCase):
    def test_shape_and_timestamp_checked_before_any_text_access(self):
        boundary = AndroidBoundary.__new__(AndroidBoundary)
        metadata = Metadata(101,202,303,1000,False)
        reads = []

        class Bundle:
            def __init__(self, values):
                self.values = values
            def getString(self, key):
                return self.values.get(key)
            def getParcelableArray(self, key):
                return self.values.get(key)
            def getLong(self, key, default):
                return self.values.get(key, default)
            def containsKey(self, key):
                return key in self.values
            def getCharSequence(self, key):
                reads.append(key)
                return self.values.get(key)

        item = Bundle({"time":999, "text":"REWIND_QA_synthetic", "sender":"synthetic sender"})
        extras = Bundle({"android.template":"android.app.Notification$MessagingStyle",
                         "android.title":"synthetic title", "android.messages":[item]})
        notification = SimpleNamespace(extras=extras)
        self.assertIsNone(boundary.payload(notification, metadata))
        self.assertEqual(reads, [])
        item.values["time"] = 1000
        item.values["uri"] = "synthetic URI"
        self.assertIsNone(boundary.payload(notification, metadata))
        self.assertEqual(reads, [])
        del item.values["uri"]
        extras.values["android.messages"] = [item, item]
        self.assertIsNone(boundary.payload(notification, metadata))
        self.assertEqual(reads, [])
        extras.values["android.messages"] = [item]
        self.assertEqual(boundary.payload(notification, metadata),
                         Payload("synthetic title","synthetic sender","REWIND_QA_synthetic",1000))


if __name__ == "__main__":
    unittest.main()
