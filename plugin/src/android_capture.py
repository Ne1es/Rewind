"""Experimental 13.2.2 binding. Never enabled implicitly.

Evidence: exact APK (73039) and source b4d852f48f2734a0bee1a74a0939be621612262a,
NotificationsController.java:1912–1920, 5050–5122, 5480–5719,
5804–5818, 5978. Holder.call catches errors and may retry; only the
framework tagged notify and a fresh active notification prove a candidate
post. No raw message text, formatter result text or attachment is read.

Deliberately narrow: one original incoming plain personal message in the
entire showExtra scope. No stories, service, bots, edits, groups, media,
multi-message, locked device, unknown full peer, ambiguous publication.
An immediate active query can miss asynchronous posts (observed on API35).
Only a bounded verifier thread queries active notifications; never poll or
wait in a hook. A uniquely generated child content PendingIntent, strictly
newer postTime and bounded wall/monotonic window replace a synchronous
before-post active query. This is an experiment, not proof of SDK support,
notification presentation, cache freshness or callback cost.
The peer state is rechecked against the current client cache; server-side
freshness is not established. Initial/final preflight still includes local
Java and keyguard checks; no hook latency budget is claimed. Stop cancels
pending work and submission, but cannot interrupt an already running
platform call; no new verifier is started by the same adapter while the
previous thread is still exiting.
"""
from dataclasses import dataclass
import hashlib
import queue
import threading
import time

from .capture_adapter import PublicationIdentity, PublicationProof

PACKAGE = "com.exteragram.messenger"
VERSION = "13.2.2"
VERSION_CODE = 73039
SIGNER_SHA256 = "f1a56d605801a6a73d7270f7ce5a9b126e6669955d2536011dfb20f5f15bf754"
MAX_ACTIVE = 128
MAX_PENDING = 16
VERIFY_WINDOW_MS = 250
VERIFY_INTERVAL_S = 0.02
SUMMARY_FLAG = 0x200


class _MarkerRejected(Exception):
    """Fixed internal rejection; never carries notification content."""


@dataclass(frozen=True, slots=True)
class Metadata:
    account: int
    dialog: int
    message: int
    date_ms: int
    archived: bool
    slot: int = 0

    def valid(self):
        return (all(type(v) is int and v > 0 for v in
                    (self.account, self.dialog, self.message, self.date_ms))
                and self.account != self.dialog and type(self.archived) is bool
                and type(self.slot) is int and 0 <= self.slot < 64)


@dataclass(frozen=True, slots=True)
class Holder:
    notification_id: int
    token: object


@dataclass(frozen=True, slots=True)
class ActivePost:
    key: str
    published_ms: int
    notification: object


@dataclass(frozen=True, slots=True)
class Payload:
    title: str
    sender: str
    text: str
    date_ms: int

    def valid(self, metadata):
        return (self.date_ms == metadata.date_ms and
                all(type(v) is str and bool(v) and len(v.encode("utf-8")) <= size
                    for v, size in ((self.title, 4096), (self.sender, 4096),
                                    (self.text, 32768))))


@dataclass(slots=True)
class _Scope:
    controller: object
    dialog: int
    depth: int = 1
    invalid: bool = False
    reason: str = "rejected_shape"
    formatter_count: int = 0
    formatter_done: bool = False
    metadata: Metadata | None = None
    ticket: tuple | None = None
    message: object = None
    holder_count: int = 0
    holder_open: bool = False
    holder: Holder | None = None
    post_count: int = 0
    post_done: bool = False
    before_ms: int = 0
    before_monotonic: float = 0


@dataclass(frozen=True, slots=True)
class _Pending:
    """Only primitive metadata, opaque controller ticket and PendingIntent."""
    metadata: Metadata
    ticket: tuple
    holder: Holder
    before_ms: int
    deadline: float


class PublicationBinding:
    """Correlate the call scope, then verify publication asynchronously."""
    def __init__(self, boundary, submit, capture_ticket, capture_ticket_valid, diagnostic=None, measure=None):
        self._boundary = boundary
        self._submit = submit
        self._capture_ticket = capture_ticket
        self._capture_ticket_valid = capture_ticket_valid
        self._diagnostic=diagnostic
        self._measure=measure
        # The exact client uses one notifications queue. One global scope,
        # rather than per-thread caches, lets unload release all retained
        # Java references even if an in-flight after-hook is never called.
        self._owner_thread = None
        self._current_scope = None
        self._lock = threading.RLock()
        self._enabled = False
        self._handles = []
        self._pending = queue.Queue(maxsize=MAX_PENDING)
        self._stopping = threading.Event()
        self._worker = None
        self.detach_failed = False

    def _emit(self, code):
        if self._diagnostic is not None:
            try:
                self._diagnostic(code)
            except Exception:
                pass

    def _timing(self, name, start):
        if self._measure is not None:
            try:
                self._measure(name, (time.monotonic()-start)*1000)
            except Exception:
                pass

    def _reject(self, reason):
        self._emit("candidate_rejected")
        self._emit(reason)

    def start(self):
        if self.detach_failed or self._stopping.is_set():
            return False
        try:
            try:
                compatible = self._boundary.compatible()
            except Exception:
                self._emit("binding_preflight_exception")
                raise
            if not compatible:
                self._emit("binding_incompatible")
                return False
            for name, before, after in (
                ("scope", self._enter, self._exit),
                ("formatter", self._format_before, self._format_after),
                ("holder", self._holder_before, self._holder_after),
                ("post", self._post_before, self._post_after),
            ):
                try:
                    handle = self._boundary.install(name, self._guard(name,"before",before), self._guard(name,"after",after))
                    if handle is None:
                        raise RuntimeError("hook_unavailable")
                except Exception:
                    self._emit("hook_"+name+"_failed")
                    raise
                self._handles.append(handle)
                self._emit("hook_"+name+"_registered")
            with self._lock:
                self._worker = threading.Thread(target=self._run, name="RewindPublication",
                                                daemon=True)
                self._worker.start()
                self._enabled = True
            self._emit("binding_started")
            return True
        except Exception:
            self._emit("binding_exception")
            self.stop()
            return False

    def stop(self):
        # In-flight or unsuccessfully removed callbacks become inert before unhook.
        with self._lock:
            was_enabled = self._enabled
            self._enabled = False
            self._stopping.set()
            self._owner_thread = None
            self._current_scope = None
            while True:
                try:
                    self._pending.get_nowait()
                except queue.Empty:
                    break
                self._pending.task_done()
                self._reject("rejected_cancelled")
        if was_enabled:
            self._emit("binding_stopped")
        handles, self._handles = self._handles, []
        for handle in reversed(handles):
            try:
                if self._boundary.remove(handle) is False:
                    raise RuntimeError("unhook_failed")
            except Exception:
                self.detach_failed = True
                self._emit("detach_failed")
                self._handles.append(handle)
        return not self.detach_failed

    def _guard(self, name, phase, callback):
        def guarded(param):
            if not self._enabled:
                return
            start=time.monotonic() if self._measure is not None else 0
            try:
                self._emit("hook_"+name+"_"+phase)
                callback(param)
            except Exception:
                self._emit("hook_exception")
                scope = self._scope()
                if scope is not None:
                    scope.invalid = True
            finally:
                self._timing("hook_callback_ms",start)
        return guarded

    def _scope(self):
        with self._lock:
            if self._owner_thread == threading.get_ident():
                return self._current_scope
            return None

    @staticmethod
    def _policy_args(metadata):
        return (str(metadata.account), str(metadata.dialog), "personal", metadata.archived)

    def _ticket_valid(self, metadata, ticket):
        return (type(ticket) is tuple and isinstance(metadata, Metadata) and metadata.valid()
                and self._capture_ticket_valid(ticket, *self._policy_args(metadata)) is True)

    def _revalidate(self, scope):
        return (self._ticket_valid(scope.metadata, scope.ticket) and
                self._boundary.candidate(scope.controller, scope.message) == scope.metadata)

    def _pending_live(self, pending):
        return (self._enabled and not self._stopping.is_set()
                and time.monotonic() < pending.deadline
                and self._ticket_valid(pending.metadata, pending.ticket)
                and time.monotonic() < pending.deadline
                and not self._stopping.is_set())

    def _pending_valid(self, pending):
        return (self._pending_live(pending)
                and self._boundary.peer_allowed(pending.metadata) is True
                and self._pending_live(pending))

    def _run(self):
        while not self._stopping.is_set():
            try:
                pending = self._pending.get(timeout=VERIFY_INTERVAL_S)
            except queue.Empty:
                continue
            started=time.monotonic()
            try:
                self._emit("verification_started")
                self._verify(pending)
            except Exception:
                # Never log Java exception messages or notification content.
                self._reject("verifier_exception")
            finally:
                self._timing("verification_ms",started)
                self._pending.task_done()
                pending = None

    def _verify(self, pending):
        while self._pending_live(pending):
            started=time.monotonic() if self._measure is not None else 0
            try:
                current = self._boundary.active(pending.holder.notification_id)
            finally:
                self._timing("active_query_ms",started)
            now = self._boundary.now_ms()
            if now < pending.before_ms:
                self._emit("active_clock_rollback")
                self._reject("rejected_publication")
                return  # Wall clock moved backwards.
            if current is None:
                self._emit("active_not_found")
            elif (type(current) is not ActivePost or type(current.key) is not str
                  or not current.key or type(current.published_ms) is not int):
                self._emit("active_invalid")
            elif not pending.before_ms < current.published_ms <= min(now, pending.before_ms + VERIFY_WINDOW_MS):
                self._emit("active_time_mismatch")
            elif not self._boundary.matches_local(current.notification, pending.holder, pending.metadata):
                self._emit("active_identity_mismatch")
            else:
                self._emit("active_match")
                if (not self._pending_valid(pending) or
                        not self._boundary.matches(current.notification, pending.holder, pending.metadata)):
                    self._reject("rejected_policy")
                    return  # A matching post with unknown/denied privacy is never retried.
                # No active object is kept in the queue. Do not read any
                # content before fresh identity, privacy and ticket checks.
                if not self._pending_valid(pending):
                    self._reject("rejected_cancelled")
                    return
                m = pending.metadata
                identity = PublicationIdentity(str(m.account), str(m.dialog), str(m.message),
                                               "message:" + str(m.message), "personal", "message",
                                               current.published_ms, "original", m.archived)
                # This proof is only for the existing controlled experiment.
                # Bind it to the confirmed identity before materializing text.
                proof = PublicationProof(True, True, True, True, True,
                                         False, False, False, False, True, identity)
                if not proof.permits():
                    self._reject("rejected_proof")
                    return
                self._emit("publication_confirmed")
                try:
                    payload = self._boundary.payload(current.notification, pending.metadata)
                except _MarkerRejected:
                    self._reject("rejected_marker")
                    return
                if not isinstance(payload, Payload) or not payload.valid(pending.metadata):
                    self._reject("rejected_shape")
                    return
                proof = proof.materialize(payload.title, payload.sender, payload.text)
                if proof is None:
                    self._reject("rejected_shape")
                    return
                snapshot = proof.captured
                if not self._pending_valid(pending):
                    self._reject("rejected_cancelled")
                    return
                # No Android/Binder calls under this lock. stop() linearizes
                # against bounded controller submission, never against polling.
                with self._lock:
                    if (self._enabled and time.monotonic() < pending.deadline and
                            self._ticket_valid(m, pending.ticket) and
                            time.monotonic() < pending.deadline):
                        accepted=self._submit(snapshot, proof, ticket=pending.ticket)
                        if accepted is True:
                            self._emit("candidate_submitted")
                        else:
                            self._reject("rejected_submit")
                    else:
                        self._reject("rejected_cancelled")
                return
            current = None  # Do not retain an unrelated/stale active object while waiting.
            self._stopping.wait(min(VERIFY_INTERVAL_S, max(0, pending.deadline-time.monotonic())))
        self._reject("rejected_expired" if time.monotonic()>=pending.deadline else "rejected_cancelled")

    def _enter(self, param):
        with self._lock:
            if not self._enabled:
                return
            current = self._current_scope
            if current is not None:
                current.invalid = True
                if self._owner_thread == threading.get_ident():
                    current.depth += 1
                return
            scope = _Scope(param.thisObject, 0, invalid=True)
            self._current_scope = scope
            self._owner_thread = threading.get_ident()
        self._emit("candidate_detected")
        # showExtraNotifications args: builder, summary, dialog, topic, title,
        # vibration, LED, sound, importance, default, in-app, silent, chatType.
        scope.dialog = int(param.args[2])
        scope.invalid = (scope.dialog <= 0 or int(param.args[3]) != 0 or
                         bool(param.args[11]))

    def _exit(self, param):
        scope = self._scope()
        if scope is None:
            return
        scope.depth -= 1
        if scope.depth:
            return
        with self._lock:
            if self._current_scope is not scope:
                return
            self._current_scope = None
            self._owner_thread = None
        try:
            rejected=(not self._enabled or scope.invalid or param.hasThrowable() or
                      not self._boundary.same(param.thisObject, scope.controller) or
                      not scope.formatter_done or scope.holder_count != 1 or scope.holder_open or
                      scope.post_count != 1 or not scope.post_done or not self._revalidate(scope))
        except Exception:
            # The scope has already been detached. The outer hook guard cannot
            # attribute this failure to its candidate any more.
            self._emit("scope_exit_exception")
            self._reject("hook_exception")
            return
        if rejected:
            self._reject(scope.reason if scope.invalid else "rejected_publication")
            return
        pending = _Pending(scope.metadata, scope.ticket, scope.holder,
                           scope.before_ms, scope.before_monotonic + VERIFY_WINDOW_MS / 1000)
        with self._lock:
            if not self._enabled or time.monotonic() >= pending.deadline:
                self._reject("rejected_expired" if self._enabled else "rejected_cancelled")
                return
            try:
                self._pending.put_nowait(pending)
                self._emit("verification_queued")
            except queue.Full:
                # Fail closed, and retain only a bounded aggregate diagnostic.
                self._reject("verifier_queue_full")

    def _format_before(self, param):
        scope = self._scope()
        if scope is None:
            return
        scope.formatter_count += 1
        if (not self._enabled or scope.invalid or scope.formatter_count != 1 or
                not self._boundary.same(param.thisObject, scope.controller)):
            scope.invalid = True
            return
        message = param.args[0]
        meta = self._boundary.candidate(scope.controller, message)
        if not isinstance(meta, Metadata) or not meta.valid() or meta.dialog != scope.dialog:
            scope.invalid = True
            scope.reason = "rejected_metadata"
            return
        ticket = self._capture_ticket(*self._policy_args(meta))
        if not self._ticket_valid(meta, ticket):
            scope.invalid = True
            scope.reason = "rejected_policy"
            return
        scope.ticket = ticket
        scope.metadata, scope.message = meta, message

    def _format_after(self, param):
        scope = self._scope()
        if scope is None or scope.invalid:
            return
        # The Java formatter may return early on passcode before updating preview.
        # Independent lock/settings and full peer checks are in candidate().
        # Do not call getResult even for a null check: the bridge may
        # automatically materialize the returned Java String as Python text.
        # A null/skipped formatter cannot produce the required single item.
        if (param.hasThrowable() or
                not bool(param.args[2][0]) or
                not self._boundary.same(param.args[0], scope.message) or
                not self._ticket_valid(scope.metadata, scope.ticket)):
            scope.invalid = True
            return
        scope.formatter_done = True

    def _holder_before(self, param):
        scope = self._scope()
        if scope is None:
            return
        scope.holder_count += 1
        if (scope.invalid or scope.holder_count != 1 or not scope.formatter_done or
                not self._ticket_valid(scope.metadata, scope.ticket)):
            scope.invalid = True
            return
        holder = self._boundary.holder_for(scope.controller, param.thisObject, scope.metadata)
        if not isinstance(holder, Holder):
            scope.invalid = True
            return
        scope.holder, scope.holder_open = holder, True

    def _holder_after(self, param):
        scope = self._scope()
        if scope is None:
            return
        scope.holder_open = False
        if param.hasThrowable() or scope.post_count != 1 or not scope.post_done:
            scope.invalid = True

    def _post_before(self, param):
        scope = self._scope()
        if scope is None:
            return
        # Summary is posted outside holder; ignore it without inspecting extras.
        if not scope.holder_open:
            return
        scope.post_count += 1
        if (scope.invalid or scope.post_count != 1 or
                not self._ticket_valid(scope.metadata, scope.ticket) or
                param.args[0] is not None or int(param.args[1]) != scope.holder.notification_id or
                not self._boundary.matches_local(param.args[2], scope.holder, scope.metadata)):
            scope.invalid = True
            return
        scope.before_ms = self._boundary.now_ms()
        scope.before_monotonic = time.monotonic()

    def _post_after(self, param):
        scope = self._scope()
        if scope is None or not scope.holder_open or scope.invalid:
            return
        if (scope.before_ms <= 0 or param.hasThrowable() or
                param.args[0] is not None or int(param.args[1]) != scope.holder.notification_id or
                not self._boundary.matches_local(param.args[2], scope.holder, scope.metadata)):
            scope.invalid = True
            return
        scope.post_done = True


class AndroidBoundary:
    """Exact-version Java integration. Imports only on explicitly gated start."""
    def __init__(self, plugin):
        self.plugin = plugin
        from .android_security import app_context
        from java import jclass
        self.context = app_context()
        self.jclass = jclass
        self.manager = self.context.getSystemService("notification")
        self.keyguard = self.context.getSystemService("keyguard")
        self.methods = {}
        self.fields = {}

    def _class(self, name):
        # Exact SDK's java_class resolves java.lang.Class, whereas find_class
        # exposes a Chaquopy wrapper. Reflection needs actual Class objects.
        from hook_utils import java_class
        result = java_class(name)
        if result is None:
            raise RuntimeError("class_missing")
        return result

    def _method(self, owner, name, *types):
        method = self._class(owner).getDeclaredMethod(name, *types)
        method.setAccessible(True)
        return method

    def _field(self, owner, name):
        field = self._class(owner).getDeclaredField(name)
        field.setAccessible(True)
        return field

    def compatible(self):
        from android.os import Build
        from java.lang import Boolean, Integer, Long
        if int(Build.VERSION.SDK_INT) < 28 or str(self.context.getPackageName()) != PACKAGE:
            return False
        info = self.context.getPackageManager().getPackageInfo(PACKAGE, 0x08000000)
        if str(info.versionName) != VERSION or int(info.getLongVersionCode()) != VERSION_CODE:
            return False
        signatures = info.signingInfo.getApkContentsSigners()
        if len(signatures) != 1:
            return False
        cert = bytes(int(v) & 255 for v in signatures[0].toByteArray())
        if hashlib.sha256(cert).hexdigest() != SIGNER_SHA256:
            return False
        cls = self._class
        controller = "org.telegram.messenger.NotificationsController"
        holder = controller + "$1NotificationHolder"
        self.methods = {
            "scope": self._method(controller, "showExtraNotifications",
                cls("androidx.core.app.NotificationCompat$Builder"), cls("java.lang.String"),
                Long.TYPE, Long.TYPE, cls("java.lang.String"), cls("[J"), Integer.TYPE,
                cls("android.net.Uri"), Integer.TYPE, Boolean.TYPE, Boolean.TYPE,
                Boolean.TYPE, Integer.TYPE),
            "formatter": self._method(controller, "getShortStringForMessage",
                cls("org.telegram.messenger.MessageObject"), cls("[Ljava.lang.String;"), cls("[Z")),
            "holder": self._method(holder, "call"),
            "post": self._method("android.app.NotificationManager", "notify",
                cls("java.lang.String"), Integer.TYPE, cls("android.app.Notification")),
        }
        for name in ("this$0", "dialogId", "topicId", "id", "story", "notification"):
            self.fields[name] = self._field(holder, name)
        self.fields["mContentIntent"] = self._field("androidx.core.app.NotificationCompat$Builder",
                                                      "mContentIntent")
        self.fields["currentAccount"] = self._field("org.telegram.messenger.BaseController",
                                                      "currentAccount")
        return self.manager is not None and self.keyguard is not None

    def install(self, name, before, after):
        from base_plugin import MethodHook
        class Observer(MethodHook):
            def before_hooked_method(self, param):
                before(param)
            def after_hooked_method(self, param):
                after(param)
        return self.plugin.hook_method(self.methods[name], Observer())

    def remove(self, handle):
        return self.plugin.unhook_method(handle)

    @staticmethod
    def now_ms():
        return time.time_ns() // 1000000

    @staticmethod
    def same(a, b):
        return a is not None and b is not None and bool(a.equals(b))

    def _unlocked(self):
        from org.telegram.messenger import AndroidUtilities, SharedConfig
        return (not bool(SharedConfig.appLocked) and not bool(SharedConfig.isWaitingForPasscodeEnter)
                and not bool(AndroidUtilities.needShowPasscode(False))
                and not bool(self.keyguard.isKeyguardLocked()) and
                not bool(self.keyguard.isDeviceLocked()))

    def candidate(self, controller, message):
        """Read only exact allowlisted metadata; missing fields/objects fail closed."""
        from org.telegram.messenger import DialogObject, UserConfig, UserObject
        if not self._unlocked() or message is None:
            return None
        slot = int(self.fields["currentAccount"].getInt(controller))
        if not 0 <= slot < int(UserConfig.MAX_ACCOUNT_COUNT) or int(message.currentAccount) != slot:
            return None
        cfg = UserConfig.getInstance(slot)
        account = int(cfg.getClientUserId())
        if account <= 0 or not bool(cfg.isClientActivated()):
            return None
        owner = message.messageOwner
        if owner is None or str(owner.getClass().getName()) != "org.telegram.tgnet.TLRPC$TL_message":
            return None
        # Do not call getDialogId(): the implementation initializes the
        # mutable message.dialog_id on a cache miss. Unknown is rejected.
        dialog = int(owner.dialog_id)
        mid = int(message.getId())
        if (dialog <= 0 or dialog == account or mid <= 0 or
                not bool(DialogObject.isUserDialog(dialog)) or bool(DialogObject.isEncryptedDialog(dialog)) or
                bool(UserObject.isReplyUser(dialog)) or bool(UserObject.isService(dialog)) or
                dialog in (777000, int(UserObject.OAUTH), int(UserObject.VERIFY)) or
                int(owner.id) != mid or
                owner.peer_id is None or int(owner.peer_id.user_id) != account or
                int(message.getSenderId()) != dialog):
            return None
        if (bool(message.isFcmMessage()) or bool(message.isSecret()) or
                bool(message.isSecretMedia()) or bool(message.isEphemeral()) or
                bool(message.isVoiceOnce()) or bool(message.isPaid()) or
                bool(message.isPaidSuggestedPostProtected()) or bool(message.isOut()) or
                bool(message.isReactionPush) or bool(message.isStoryPush) or
                bool(message.isStoryMentionPush) or bool(message.isStoryReactionPush) or
                bool(message.isStoryPushHidden) or bool(message.isLiveStoryPush) or
                bool(message.isOauthPush) or bool(message.scheduled) or
                bool(owner.noforwards) or bool(owner.out) or bool(owner.from_scheduled) or
                bool(owner.mentioned) or owner.reply_to is not None or owner.fwd_from is not None or
                bool(owner.post) or owner.guestchat_via_from is not None or
                owner.saved_peer_id is not None or int(owner.quick_reply_shortcut_id) != 0 or
                owner.action is not None or owner.rich_message is not None or
                int(owner.edit_date) != 0 or int(owner.ttl) != 0 or int(owner.ttl_period) != 0 or
                int(owner.expire_date) != 0 or int(owner.grouped_id) != 0 or
                int(owner.via_bot_id) != 0 or int(owner.via_business_bot_id) != 0):
            return None
        # Null or explicit empty media only; no attachments/URLs/paid previews.
        media = owner.media
        if media is not None and (str(media.getClass().getName()) !=
                "org.telegram.tgnet.TLRPC$TL_messageMediaEmpty" or int(media.ttl_seconds) != 0):
            return None
        # Keep only primitive peer/message metadata after this scope.
        archived = self._peer_state(slot, account, dialog)
        if archived is None:
            return None
        date_ms = int(owner.date) * 1000
        return Metadata(account, dialog, mid, date_ms, archived, slot)

    def _peer_state(self, slot, account, dialog):
        """Recheck the current local peer/slot without accessing message data."""
        from java.lang import Long
        from org.telegram.messenger import DialogObject, MessagesController, UserConfig, UserObject
        if (not self._unlocked() or not 0 <= slot < int(UserConfig.MAX_ACCOUNT_COUNT)
                or account <= 0 or dialog <= 0 or dialog == account
                or not bool(DialogObject.isUserDialog(dialog)) or bool(DialogObject.isEncryptedDialog(dialog))
                or bool(UserObject.isReplyUser(dialog)) or bool(UserObject.isService(dialog))
                or dialog in (777000, int(UserObject.OAUTH), int(UserObject.VERIFY))):
            return None
        cfg = UserConfig.getInstance(slot)
        if not bool(cfg.isClientActivated()) or int(cfg.getClientUserId()) != account:
            return None
        mc = MessagesController.getInstance(slot)
        user = mc.getUser(Long(dialog))
        full = mc.getUserFull(dialog)
        item = mc.getDialog(dialog)
        if (user is None or bool(user.min) or bool(UserObject.isBot(user)) or
                int(user.id) != dialog or full is None or int(full.id) != dialog or
                str(full.getClass().getName()) != "org.telegram.tgnet.TLRPC$TL_userFull" or
                bool(full.noforwards_my_enabled) or bool(full.noforwards_peer_enabled) or
                int(full.ttl_period) != 0 or item is None or int(item.id) != dialog or
                int(item.folder_id) not in (0, 1) or bool(mc.isDialogMuted(dialog, 0))):
            return None
        preferences = MessagesController.getNotificationsSettings(slot)
        if not (bool(preferences.getBoolean("content_preview_" + str(dialog), True)) and
                bool(preferences.getBoolean("EnablePreviewAll", True))):
            return None
        return int(item.folder_id) == 1

    def peer_allowed(self, metadata):
        return self._peer_state(metadata.slot, metadata.account, metadata.dialog) is metadata.archived

    def holder_for(self, controller, holder, metadata):
        f = self.fields
        if (not self.same(f["this$0"].get(holder), controller) or
                f["dialogId"].getLong(holder) != metadata.dialog or
                f["topicId"].getLong(holder) != 0 or f["story"].getBoolean(holder)):
            return None
        builder = f["notification"].get(holder)
        token = f["mContentIntent"].get(builder)
        if token is None or str(token.getCreatorPackage()) != PACKAGE:
            return None
        return Holder(int(f["id"].getInt(holder)), token)

    def matches_local(self, notification, holder, metadata):
        # No Binder calls, text extraction or active query in the notify hook.
        return (notification is not None and
                not (int(notification.flags) & SUMMARY_FLAG) and
                notification.extras is not None and
                not bool(notification.extras.getBoolean("android.support.useSideChannel", False)) and
                str(notification.category) == "msg" and int(notification.number) == 1 and
                int(notification.when) == metadata.date_ms and
                self.same(notification.contentIntent, holder.token) and
                notification.getChannelId() is not None)

    def matches(self, notification, holder, metadata):
        # Worker only. Channel/permission lookups may be slow Binder calls.
        if (not self.matches_local(notification, holder, metadata) or not self._unlocked() or
                not bool(self.manager.areNotificationsEnabled())):
            return False
        channel_id = notification.getChannelId()
        if channel_id is None:
            return False
        channel = self.manager.getNotificationChannel(channel_id)
        if channel is None or int(channel.getImportance()) <= 0:
            return False
        group = channel.getGroup()
        if group is not None:
            group_info = self.manager.getNotificationChannelGroup(group)
            if group_info is None or bool(group_info.isBlocked()):
                return False
        return True

    def active(self, notification_id):
        # Android public API is own-app only. Other own-app entries are never
        # inspected for text/content; only exact null-tag ID metadata is matched.
        entries = self.manager.getActiveNotifications()
        if entries is None or len(entries) > MAX_ACTIVE:
            raise RuntimeError("active_unavailable")
        result = None
        for item in entries:
            if str(item.getPackageName()) != PACKAGE:
                raise RuntimeError("unexpected_package")
            if int(item.getId()) != notification_id or item.getTag() is not None:
                continue
            if result is not None:
                raise RuntimeError("ambiguous_active")
            result = ActivePost(str(item.getKey()), int(item.getPostTime()), item.getNotification())
        return result

    def payload(self, notification, metadata):
        extras = notification.extras
        if extras is None or str(extras.getString("android.template")) != "android.app.Notification$MessagingStyle":
            return None
        items = extras.getParcelableArray("android.messages")
        if items is None or len(items) != 1:
            return None
        item = items[0]
        # Validate shape and timestamp before asking Java to materialize
        # any displayed title, sender or message as Python text.
        if (item is None or item.containsKey("uri") or item.containsKey("type")
                or not item.containsKey("time") or int(item.getLong("time", 0)) != metadata.date_ms
                or not item.containsKey("text") or not extras.containsKey("android.title")
                or not (item.containsKey("sender") or item.containsKey("sender_person"))):
            return None
        # This boundary is experimental QA only. Check the displayed marker
        # before materializing any title or sender. The controller independently
        # checks the marker again before enqueueing or persisting a snapshot.
        text = item.getCharSequence("text")
        if text is None:
            return None
        text = str(text)
        if not text.startswith("REWIND_QA_"):
            raise _MarkerRejected()
        if len(text.encode("utf-8")) > 32768:
            return None
        title = extras.getCharSequence("android.title")
        sender = item.getCharSequence("sender")
        if item.containsKey("sender_person"):
            person = item.getParcelable("sender_person")
            if person is None:
                return None
            person_name = person.getName()
            if sender is not None and str(sender) != str(person_name):
                return None
            sender = person_name
        if title is None or sender is None:
            return None
        return Payload(str(title), str(sender), text, metadata.date_ms)
