"""Metadata-only, explicitly armed route observation. No journal or payload API.

The pinned holder.call() has no arguments and returns void. Its receiver is
an opaque Java reference; only the declared routing fields below are read.
An observed holder is NOT evidence that Android posted a notification.
"""
import json
import threading
import time


WINDOW_SECONDS = 120
_OUTCOMES = frozenset(("allowed_route", "foreign_dialog", "foreign_account",
                       "unsupported_route", "scope_changed", "metadata_error"))


def _peer_id(value):
    if (type(value) is not str or not 1 <= len(value) <= 19 or
            not value.isascii() or not value.isdecimal() or value[0] == "0"):
        return None
    result = int(value)
    return result if 0 < result < 2**63 else None


class RouteProbe:
    """Keep one volatile pair and fixed aggregate counters; no event queue."""
    def __init__(self, boundary, schedule, *, clock=time.monotonic):
        self._boundary = boundary
        self._schedule = schedule
        self._clock = clock
        self._lock = threading.RLock()
        self._token = self._pair = self._handle = None
        self._deadline = 0
        self._busy = 0
        self._inflight = 0
        self._blocked = False
        self._closed = False
        self._epoch = 0
        self._pair_configured = False
        self._failure = None
        self._state = "idle"
        self._counts = self._new_counts()

    @staticmethod
    def _new_counts():
        return dict.fromkeys(_OUTCOMES | {"observed"}, 0)

    def _end_locked(self, state):
        self._state = state
        self._pair = None

    def _live_locked(self, token):
        if self._closed or token is not self._token or self._state != "running":
            return False
        if self._clock() >= self._deadline:
            self._end_locked("expired")
            return False
        return True

    def consent_epoch(self):
        with self._lock:
            return self._epoch

    def start(self, sender, *, confirmed=False, expected_epoch=None):
        peer = _peer_id(sender)
        if confirmed is not True or peer is None:
            return False
        token = object()
        with self._lock:
            if (self._closed or self._busy or self._inflight or self._blocked or self._token is not None or
                    (expected_epoch is not None and expected_epoch != self._epoch)):
                return False
            self._busy += 1
            self._token = token
            self._state = "starting"
            self._failure = None
            self._counts = self._new_counts()
            self._pair_configured = False
        attempted = False
        handle = None
        failure = "environment_incompatible"
        try:
            if self._boundary.prepare() is not True:
                raise RuntimeError("environment")
            failure = "account_scope_unavailable"
            receiver = self._boundary.receiver()
            if (type(receiver) is not tuple or len(receiver) != 2 or
                    any(type(v) is not int for v in receiver) or
                    not 0 <= receiver[0] < 64 or not 0 < receiver[1] < 2**63 or
                    receiver[1] == peer):
                raise ValueError("scope")
            with self._lock:
                if self._token is not token:
                    return False
                self._pair = (*receiver, peer)
            attempted = True
            failure = "hook_install_failed"
            handle = self._boundary.install(lambda param: self._observe(token, param))
            if handle is None or handle is False:
                raise RuntimeError("install")
            with self._lock:
                if self._token is not token:
                    return False
                self._handle = handle
                handle = None
                self._pair_configured = True
                self._deadline = self._clock() + WINDOW_SECONDS
                self._state = "running"
            try:
                self._schedule(lambda: self.stop(token, expired=True), WINDOW_SECONDS * 1000)
            except Exception:
                with self._lock:
                    if self._token is token:
                        self._failure = "timer_failed"
                self.stop(token, failed=True)
                return False
            with self._lock:
                return self._live_locked(token)
        except Exception:
            with self._lock:
                if self._token is token:
                    self._token = None
                    self._failure = failure
                    self._end_locked("failed")
                if attempted:
                    # A failed registration can leave an unknown handle. Never
                    # rearm this instance; any residual callback is inert.
                    self._blocked = True
                    self._failure = failure
                    self._end_locked("failed")
            return False
        finally:
            if handle is not None and handle is not False:
                self._remove(handle)
            with self._lock:
                self._busy -= 1

    def _observe(self, token, param):
        with self._lock:
            if not self._live_locked(token):
                return
            pair = self._pair
            self._inflight += 1
        try:
            try:
                outcome = self._boundary.classify(param, pair)
                if type(outcome) is not str or outcome not in _OUTCOMES:
                    outcome = "metadata_error"
            except Exception:
                outcome = "metadata_error"
            # A stop/deadline/scope transition while a platform read is in flight
            # discards its result. No text, notification object or event is queued.
            with self._lock:
                if not self._live_locked(token):
                    return
                for key in ("observed", outcome):
                    self._counts[key] = min(2**31 - 1, self._counts[key] + 1)
                if outcome in ("scope_changed", "metadata_error"):
                    self._failure = outcome
                    self._end_locked("scope_changed" if outcome == "scope_changed" else "failed")
        finally:
            with self._lock:
                self._inflight -= 1

    def _remove(self, handle):
        try:
            if self._boundary.remove(handle) is False:
                raise RuntimeError("detach")
        except Exception:
            with self._lock:
                self._blocked = True
                self._failure = "hook_detach_failed"
                self._end_locked("detach_failed")

    def stop(self, token=None, *, expired=False, failed=False):
        with self._lock:
            if token is not None and token is not self._token:
                return
            self._epoch += 1
            self._token = None
            if self._state in ("starting", "running"):
                self._end_locked("failed" if failed else "expired" if expired else "stopped")
            else:
                self._pair = None
            handle, self._handle = self._handle, None
            if handle is not None:
                self._busy += 1
        if handle is not None:
            try:
                self._remove(handle)
            finally:
                with self._lock:
                    self._busy -= 1

    def report(self):
        with self._lock:
            if self._state == "running":
                self._live_locked(self._token)
            return json.dumps({
                "schema": 1, "build": "Rewind route QA 2", "release": False,
                "state": self._state, "window_seconds": WINDOW_SECONDS,
                "configured_pair_count": int(self._pair_configured),
                "failure": self._failure,
                "draining": self._state != "running" and self._inflight != 0,
                "hook_state": ("unknown" if self._blocked else
                               "transition" if self._busy else
                               "installed" if self._handle is not None and self._state == "running" else
                               "inert_pending_detach" if self._handle is not None else "not_installed"),
                "counters": self._counts, "recording": "unavailable",
                "content_access": "not_implemented", "storage": "not_implemented",
                "evidence": "holder_route_attempts_not_publication_or_capture",
            }, sort_keys=True, indent=2)

    def close(self):
        with self._lock:
            self._closed = True
        self.stop()


class AndroidRouteBoundary:
    """Read only allowlisted metadata; do not import the capture adapter."""
    def __init__(self, plugin):
        self.plugin = plugin
        self._method = None
        self._fields = {}

    def prepare(self):
        from .qa_diagnostics import runtime_environment, compatible_environment
        if not compatible_environment(runtime_environment()):
            return False
        from hook_utils import java_class
        controller = "org.telegram.messenger.NotificationsController"
        holder = java_class(controller + "$1NotificationHolder")
        base = java_class("org.telegram.messenger.BaseController")
        if holder is None or base is None:
            return False
        method = holder.getDeclaredMethod("call")
        if (int(method.getParameterCount()) != 0 or
                str(method.getReturnType().getName()) != "void"):
            return False
        method.setAccessible(True)
        fields = {}
        for owner, name, kind in (
                (holder, "this$0", controller), (holder, "dialogId", "long"),
                (holder, "topicId", "long"), (holder, "story", "boolean"),
                (base, "currentAccount", "int")):
            field = owner.getDeclaredField(name)
            if str(field.getType().getName()) != kind:
                return False
            field.setAccessible(True)
            fields[name] = field
        self._method, self._fields = method, fields
        return True

    def receiver(self):
        from org.telegram.messenger import UserConfig
        selected = int(UserConfig.selectedAccount)
        count = int(UserConfig.MAX_ACCOUNT_COUNT)
        if not 1 <= count <= 64 or not 0 <= selected < count:
            return None
        active = [slot for slot in range(count) if UserConfig.getInstance(slot).isClientActivated()]
        if active != [selected]:
            return None
        cfg = UserConfig.getInstance(selected)
        identity = int(cfg.getClientUserId())
        if (not 0 < identity < 2**63 or not cfg.isClientActivated() or
                int(UserConfig.selectedAccount) != selected or
                int(UserConfig.MAX_ACCOUNT_COUNT) != count):
            return None
        # A second sampled pass narrows, but cannot eliminate, host-side ABA.
        if ([slot for slot in range(count) if UserConfig.getInstance(slot).isClientActivated()] != [selected]
                or int(UserConfig.selectedAccount) != selected
                or int(UserConfig.MAX_ACCOUNT_COUNT) != count):
            return None
        return selected, identity

    def classify(self, param, pair):
        slot, receiver, peer = pair
        if self.receiver() != (slot, receiver):
            return "scope_changed"
        holder = param.thisObject
        fields = self._fields
        controller = fields["this$0"].get(holder)
        if int(fields["currentAccount"].getInt(controller)) != slot:
            return "foreign_account"
        if int(fields["dialogId"].getLong(holder)) != peer:
            return "foreign_dialog"
        if fields["story"].getBoolean(holder) or int(fields["topicId"].getLong(holder)) != 0:
            return "unsupported_route"
        return "allowed_route" if self.receiver() == (slot, receiver) else "scope_changed"

    def install(self, callback):
        from base_plugin import MethodHook
        class RouteOnlyHook(MethodHook):
            def before_hooked_method(self, param):
                callback(param)
        return self.plugin.hook_method(self._method, RouteOnlyHook())

    def remove(self, handle):
        return self.plugin.unhook_method(handle)
