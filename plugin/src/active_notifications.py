"""Own-package active-notification observer for the product journal.

The optional notify hook is only a wake-up hint: no arguments or result
are inspected and the hook is never a publication receipt. The worker
reads confirmed active StatusBarNotifications through the public API.
"""
import hashlib
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field

from .capture_adapter import ActivePublicationProof, display_source
from .rewind_core import UNKNOWN_ACCOUNT, ACTIVE_SCAN_SOURCE
from .published_metadata import published_avatar, MESSAGING_STYLE

PACKAGE = "com.exteragram.messenger"
MAX_ACTIVE = 512
POLL_WITH_HOOK = 5.0
POLL_WITHOUT_HOOK = 2.0
MIN_SCAN_INTERVAL = 0.15
MAX_ERROR_INTERVAL = 30.0
MAX_PENDING = 128
MAX_RECENT_REVISIONS = 8
FOLLOWUP_DELAYS = (0.25, 0.6)
STANDARD_TEMPLATES = frozenset((
    "android.app.Notification$MessagingStyle",
    "android.app.Notification$BigTextStyle",
    "android.app.Notification$BigPictureStyle",
    "android.app.Notification$InboxStyle",
    "android.app.Notification$MediaStyle",
    "android.app.Notification$CallStyle",
))


def _bounded_text(value,limit):
    if value is None:
        return ""
    # Do not read expanded text, historic messages, actions or attachments.
    return str(value).encode("utf-8",errors="replace")[:limit].decode("utf-8",errors="ignore")


@dataclass(frozen=True, slots=True, repr=False)
class _Candidate:
    key_digest: str
    post_ms: int
    category: str
    kind: str
    when: int
    number: int
    extras: object  # Used only synchronously within one worker scan.
    notification: object = None  # Same published object, only for optional large icon.
    template: str = ""


class AndroidActiveNotifications:
    def __init__(self, plugin):
        from .android_security import app_context
        from android.os import Build
        self.plugin=plugin
        context=app_context()
        if str(context.getPackageName())!=PACKAGE or int(Build.VERSION.SDK_INT)<23:
            raise RuntimeError("unsupported_notification_environment")
        self.manager=context.getSystemService("notification")
        self._context=context
        self.keyguard=context.getSystemService("keyguard")
        if self.manager is None or self.keyguard is None:
            raise RuntimeError("notification_service_unavailable")

    def unlocked(self):
        # A raw active Notification is not a trusted lock-screen rendering.
        # Do not inspect even its title when the device is locked.
        return not (bool(self.keyguard.isKeyguardLocked()) or bool(self.keyguard.isDeviceLocked()))

    def active(self):
        entries=self.manager.getActiveNotifications()
        if entries is None or len(entries)>MAX_ACTIVE:
            raise RuntimeError("active_query_unavailable")
        return entries

    @staticmethod
    def key_digest(item):
        # Since Android Q a delegate can also see delegated notifications.
        # This pass reads only identity metadata, never Notification.
        raw_package=item.getPackageName()
        if raw_package is None:
            raise ValueError("missing_package")
        package=str(raw_package)
        if not package:
            raise ValueError("missing_package")
        if package!=PACKAGE:
            return None
        raw_key=item.getKey()
        if raw_key is None:
            raise ValueError("missing_key")
        key=str(raw_key)
        if not key or len(key)>4096:
            raise ValueError("invalid_key")
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def candidate(self,item,since_ms,key_digest):
        if str(item.getPackageName())!=PACKAGE:
            return None
        post_ms=int(item.getPostTime())
        if not max(1,since_ms)<=post_ms<=253402300799999:
            return None
        notification=item.getNotification()
        if (notification is None or int(notification.flags)&0x200
                or int(notification.visibility) not in (0,1)):
            return None  # Summary and secret/unknown visibility.
        if any(view is not None for view in (notification.contentView,
                notification.bigContentView,notification.headsUpContentView)):
            return None  # Custom layouts have no proven standard display projection.
        extras=notification.extras
        if extras is None:
            return None
        template=extras.getString("android.template")
        if template is not None and str(template) not in STANDARD_TEMPLATES:
            return None
        category=str(notification.category)
        group,kind={
            "msg":("unknown","message"),
            "reminder":("unknown","reminder"),
            "service":("service","service"),
            "sys":("service","service"),
        }.get(category,("unknown","unknown"))
        when,number=int(notification.when),int(notification.number)
        if not 0<=when<=253402300799999 or not 0<=number<=2**31-1:
            return None
        return _Candidate(key_digest,
                          post_ms,group,kind,when,number,extras,notification,str(template))

    @staticmethod
    def title(candidate):
        return _bounded_text(candidate.extras.getCharSequence("android.title"),4096)

    @staticmethod
    def text(candidate):
        return _bounded_text(candidate.extras.getCharSequence("android.text"),32768)

    def avatar(self,candidate,allowed):
        if (candidate.kind!="message" or candidate.template!=MESSAGING_STYLE):
            return ""
        return published_avatar(candidate.notification,self._context,allowed)

    def install_wake_hook(self,wake,stopping):
        from base_plugin import MethodHook
        from hook_utils import java_class
        from java.lang import Integer
        manager=java_class("android.app.NotificationManager")
        string=java_class("java.lang.String")
        notification=java_class("android.app.Notification")
        if any(cls is None for cls in (manager,string,notification)):
            return None
        method=manager.getDeclaredMethod("notify",string,Integer.TYPE,notification)

        class WakeOnly(MethodHook):
            def after_hooked_method(self,param):
                # Never read param.args, thisObject, the result, or exceptions.
                # Even a failed notify merely requests an active query.
                if not stopping.is_set():
                    wake.set()

        return self.plugin.hook_method(method,WakeOnly())

    def remove_wake_hook(self,handle):
        return self.plugin.unhook_method(handle)


@dataclass(slots=True, repr=False)
class _Seen:
    pending: dict
    committed: list = field(default_factory=list)
    refused: tuple | None = None
    receipt: Future | None = None

    def settle(self):
        for identity,(epoch,receipt) in tuple(self.pending.items()):
            if not receipt.done():
                continue
            self.pending.pop(identity)
            try:
                result=receipt.result()
            except Exception:
                continue
            if result in ("saved","duplicate"):
                if identity not in self.committed:
                    if len(self.committed)>=MAX_RECENT_REVISIONS:
                        del self.committed[0]
                    self.committed.append(identity)
            elif result in ("excluded","capacity"):
                self.refused=(identity,epoch)

    def suppresses(self, identity, epoch):
        return (identity in self.pending or identity in self.committed
                or self.refused==(identity,epoch))

    def track(self,identity,epoch,receipt):
        self.pending[identity]=(epoch,receipt)
        self.receipt=receipt
        self.settle()


class ActiveNotificationCapture:
    """Bounded worker with no wakelock, content callbacks or external I/O."""
    def __init__(self,plugin,submit,capture_ticket,capture_ticket_valid,diagnostic,can_scan,
                 *,boundary_factory=AndroidActiveNotifications):
        self._plugin=plugin
        self._submit=submit
        self._ticket=capture_ticket
        self._valid=capture_ticket_valid
        self._diagnostic=diagnostic
        self._can_scan=can_scan
        self._factory=boundary_factory
        self._lock=threading.RLock()
        self._worker=None
        self._retired_worker=None
        self._boundary=None
        self._binding=None
        self._stopping=threading.Event()
        self._wake=threading.Event()
        self._detach_failed=False
        self._query_failed=False
        self._since_ms=int(time.time()*1000)
        self._retry_soon=False
        # Observer restarts during storage recovery belong to this same
        # enabled-plugin generation. Retain only bounded active identities
        # and receipts; no notification text or native objects are kept.
        self._seen={}

    def _emit(self,code):
        try:
            self._diagnostic(code)
        except Exception:
            pass

    def restart_ready(self):
        with self._lock:
            return self._retired_worker is None or not self._retired_worker.is_alive()

    def request_scan(self):
        # Called after the controller publishes capture authorization. The
        # worker's initial scan may have raced that publication.
        self._wake.set()

    def start(self,*,runtime_evidence=False):
        with self._lock:
            if self._detach_failed:
                return "blocked_capture_detach"
            if not self.restart_ready():
                return "blocked_capture_worker"
            if self._worker is not None:
                if self._worker.is_alive():
                    return "active_capture_running"
                if self.stop()!="stopped":
                    return "blocked_capture_detach"
            if runtime_evidence is not True:
                return "blocked_capture_binding"
            try:
                boundary=self._factory(self._plugin)
            except Exception:
                self._emit("active_start_error")
                return "blocked_capture_binding"
            self._boundary=boundary
            self._stopping=threading.Event()
            self._wake=threading.Event()
            since=self._since_ms
            try:
                self._binding=boundary.install_wake_hook(self._wake,self._stopping)
            except Exception:
                self._binding=None
            if self._binding is None or self._binding is False:
                self._binding=None
                self._emit("active_hook_unavailable")
            interval=POLL_WITH_HOOK if self._binding is not None else POLL_WITHOUT_HOOK
            self._worker=threading.Thread(target=self._run,name="RewindActiveNotifications",
                args=(boundary,since,self._stopping,self._wake,interval),daemon=True)
            try:
                self._worker.start()
            except Exception:
                self._worker=None
                self.stop()
                self._emit("active_start_error")
                return "blocked_capture_detach" if self._detach_failed else "blocked_capture_binding"
            return "active_capture_running"

    def stop(self):
        with self._lock:
            self._stopping.set()
            self._wake.set()
            if self._worker is not None:
                self._retired_worker,self._worker=self._worker,None
            if self._binding is not None:
                try:
                    if self._boundary.remove_wake_hook(self._binding) is False:
                        raise RuntimeError("wake_hook_detach")
                except Exception:
                    self._detach_failed=True
                    self._emit("detach_failed")
                else:
                    self._binding=None
                    self._detach_failed=False
            if self._binding is None:
                self._boundary=None
            return "blocked_capture_detach" if self._detach_failed else "stopped"

    def scan(self,boundary,since_ms,seen,alive):
        """One scan; seen holds digests and bounded write receipts, not text.

        A failed query returns the previous state. A failed item is retried
        in a later scan. Policy tickets fence text materialization and queue
        admission; the journal separately fences its final commit.
        """
        def admitted():
            return alive() and self._can_scan()
        self._query_failed=False
        self._retry_soon=False
        try:
            if not admitted() or not boundary.unlocked():
                return seen
            entries=boundary.active()
            # Inventory the actual own-package keys before materializing
            # any display fields or submitting any writes. If admission
            # closes during inventory, no new receipts have been created.
            inventory=[]
            uncertain=False
            for item in entries:
                if not admitted():
                    return seen
                try:
                    digest=boundary.key_digest(item)
                except Exception:
                    # A failed identity may belong to any previously seen
                    # key. Do not treat it as a removal or a query failure.
                    uncertain=True
                    self._emit("active_item_error")
                    continue
                if digest is not None:
                    inventory.append((item,digest))
            self._emit("active_query_ok")
        except Exception:
            self._query_failed=True
            self._emit("active_query_error")
            return seen
        active_keys={digest for _,digest in inventory}
        # A complete inventory proves absence; an incomplete one does not.
        # Preserve ambiguous receipts until a complete scan can prune them.
        # If all slots are occupied, defer new keys rather than evict a
        # potentially active receipt and duplicate a committed revision.
        next_seen=dict(seen) if uncertain else {
            key:entry for key,entry in seen.items() if key in active_keys}
        for entry in next_seen.values():
            entry.settle()
        pending_count=sum(len(entry.pending) for entry in next_seen.values())
        for item,digest in inventory:
            try:
                if not admitted():
                    return next_seen
                if digest not in next_seen and len(next_seen)>=MAX_ACTIVE:
                    self._emit("active_inventory_full")
                    continue
                candidate=boundary.candidate(item,since_ms,digest)
                if candidate is None:
                    continue
                previous=next_seen.get(candidate.key_digest)
                if previous is not None:
                    next_seen[candidate.key_digest]=previous
                args=(UNKNOWN_ACCOUNT,ACTIVE_SCAN_SOURCE,candidate.category,False)
                preflight=self._ticket(*args)
                if preflight is None or not admitted() or not boundary.unlocked():
                    continue
                title=boundary.title(candidate)
                scope=(UNKNOWN_ACCOUNT,display_source(title),candidate.category,False)
                ticket=self._ticket(*scope)
                if (ticket is None or not admitted() or not boundary.unlocked()
                        or not self._valid(preflight,*args) or not self._valid(ticket,*scope)):
                    continue
                body=boundary.text(candidate)
                if not (title or body):
                    continue
                if (not admitted() or not boundary.unlocked()
                        or not self._valid(ticket,*scope)):
                    continue
                proof=ActivePublicationProof.create(candidate.key_digest,candidate.post_ms,
                    title,body,candidate.category,candidate.kind,candidate.when,candidate.number)
                # Optional category evidence may disappear between polls
                # (channel lookup failure, settings change). It must not
                # manufacture a new notification with identical display fields.
                # Both identifiers are SHA-256 digests; keep their exact
                # binary representation instead of two long Python strings.
                identity=bytes.fromhex(proof.captured.event[5:]+proof.captured.revision)
                epoch=ticket[:2]
                if previous is not None and previous.suppresses(identity,epoch):
                    continue
                if pending_count>=MAX_PENDING:
                    self._retry_soon=True
                    continue
                def image_allowed():
                    return admitted() and boundary.unlocked() and self._valid(ticket,*scope)
                if not image_allowed():
                    continue
                try:
                    avatar=boundary.avatar(candidate,image_allowed)
                except Exception:
                    avatar=""
                if not image_allowed():
                    continue
                if avatar:
                    try:
                        proof=ActivePublicationProof.create(candidate.key_digest,candidate.post_ms,
                            title,body,candidate.category,candidate.kind,candidate.when,candidate.number,
                            avatar_png=avatar)
                    except Exception:
                        # The optional image cannot turn a valid text
                        # observation into a lost notification.
                        pass
                if not image_allowed():
                    continue
                receipt=Future()
                if admitted() and self._submit(proof.captured,proof,ticket,receipt=receipt):
                    entry=previous if previous is not None else _Seen({})
                    entry.track(identity,epoch,receipt)
                    next_seen[candidate.key_digest]=entry
                    pending_count+=int(not receipt.done())
                elif admitted():
                    self._retry_soon=True
            except Exception:
                self._emit("active_item_error")
        return next_seen

    def _run(self,boundary,since,stopping,wake,interval):
        # start() excludes overlapping retired workers; only this worker
        # owns the inventory until it exits. A new plugin instance starts
        # with a fresh inventory and a new publication cutoff.
        seen=self._seen
        delay=interval
        followups=iter(())
        while not stopping.is_set():
            # Clear before the scan, not after waiting: a signal raised
            # during the Binder query stays set for the next iteration.
            if wake.is_set():
                wake.clear()
                followups=iter(FOLLOWUP_DELAYS)
            started=time.monotonic()
            try:
                # Transient service/keyguard errors are recoverable. The
                # fixed fallback interval avoids an unbounded retry loop.
                seen=self.scan(boundary,since,seen,lambda:not stopping.is_set())
                self._seen=seen
                delay=min(MAX_ERROR_INTERVAL,max(interval,delay*2)) if self._query_failed else interval
            except Exception:
                self._query_failed=True
                self._emit("active_query_error")
                delay=min(MAX_ERROR_INTERVAL,max(interval,delay*2))
            remaining=MIN_SCAN_INTERVAL-(time.monotonic()-started)
            if remaining>0 and stopping.wait(remaining):
                break
            if self._query_failed:
                stopping.wait(delay)
                followups=iter(())
            else:
                # Two bounded follow-ups cover delayed visibility and
                # sequential posts; queue pressure also gets a short retry.
                timeout=next(followups,delay)
                if self._retry_soon:
                    timeout=min(timeout,0.5)
                wake.wait(timeout)
