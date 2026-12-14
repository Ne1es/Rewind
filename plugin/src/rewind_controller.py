"""Single-writer service and session authority, independent of Android UI."""
from __future__ import annotations

import queue
import sqlite3
import errno
import threading
import time
import secrets
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path

from .rewind_core import (Policy, ProductPolicy, Repository, QueryCancelled, StorageBusy, Snapshot, HistoryChanged,
                          CATEGORIES, KINDS, UNKNOWN_ACCOUNT, ACTIVE_SCAN_SOURCE)
from .capture_adapter import verified_snapshot, observed_snapshot


def encode(*args,**kwargs):
    from .rewind_backup import encode as backup_encode
    return backup_encode(*args,**kwargs)


def decode(*args,**kwargs):
    from .rewind_backup import decode as backup_decode
    return backup_decode(*args,**kwargs)


class OperationError(ValueError):
    pass


class JournalController:
    PRODUCT_STORAGE_RETRY_SECONDS = 30.0

    def __init__(self, storage, account_provider, dispatch, locale_provider=lambda:"en",
                 *, backup_backend=None, file_reader=None, file_writer=None,
                 capture_status="blocked_capture_binding", allow_experimental_capture=False, qa_pairs=(), qa_diagnostics=None,
                 product_capture=False):
        self._storage = storage
        self._account_provider = account_provider
        self._dispatch = dispatch
        self._locale_provider = locale_provider
        self._backup_backend = backup_backend
        self._file_reader = file_reader
        self._file_writer = file_writer
        self._capture_status = capture_status
        self._capture_source = None
        self._capture_source_lock = threading.RLock()
        self._scope_lost = False
        self._product_capture = product_capture is True
        self._backup_error = OperationError
        if not self._product_capture:
            from .rewind_backup import BackupError
            self._backup_error = BackupError
        if self._product_capture and allow_experimental_capture:
            raise ValueError("mixed_capture_modes")
        self._ready_status = "active_capture_ready" if self._product_capture else "experimental_capture_ready"
        self._running_status = "active_capture_running" if self._product_capture else "experimental_capture_binding"
        self._source_retry_at = 0.0
        self._source_retry_delay = 1.0
        self._active_query_degraded = False
        self._allow_experimental_capture = allow_experimental_capture is True
        self._qa_pairs = frozenset(tuple(pair) for pair in qa_pairs) if self._allow_experimental_capture else frozenset()
        self._qa_diagnostics = qa_diagnostics if self._allow_experimental_capture else None
        self._qa_participants = frozenset(value for pair in self._qa_pairs for value in pair)
        self._qa_receivers = frozenset(account for account, _ in self._qa_pairs)
        self._emergency_revoke = None
        self._storage_full = False
        self._storage_recovery_error = False
        self._storage_retry_at = 0.0
        self._mutex = threading.RLock()
        self._queue = queue.Queue(maxsize=128)
        self._stopping = threading.Event()
        self._active = None
        self._eligible = ()
        self._account_state_known = False
        self._account_revision = 0
        self._account_epoch = 0
        self._policy_epoch = 0
        self._admission_policy = None
        self._pending_policy_changes = 0
        self._open = False
        self._protected = True  # Unknown configuration fails closed.
        self._unlocked = False
        self._generation = 0
        self._query_generation = 0
        self._auth = None
        self._counts = {"saved":0,"duplicate":0,"excluded":0,"capacity":0,"queue_full":0,"verifier_queue_full":0,"errors":0}
        self._last_saved_ms = None
        self._thread = threading.Thread(target=self._run,name="RewindJournal",daemon=True)
        self._thread.start()

    def locale(self):
        try:
            return "ru" if self._locale_provider()=="ru" else "en"
        except Exception:
            return "en"

    def _refresh_accounts(self):
        # Serialize provider reads with admission so an earlier concurrent read
        # cannot overwrite a newer account state. The final journal commit
        # also holds this lock to order local authorization and persistence.
        with self._mutex:
            try:
                active,eligible = self._account_provider()
                eligible = tuple(eligible)
                if any(type(x) is not str or not x for x in eligible):
                    raise ValueError("invalid_accounts")
                eligible = tuple(dict.fromkeys(eligible))
                if active is not None and (type(active) is not str or active not in eligible):
                    raise ValueError("invalid_active_account")
                if active not in eligible:
                    active = None
                known = True
            except Exception:
                active,eligible = None,()
                known = False
            if active != self._active or eligible != self._eligible or known != self._account_state_known:
                if (frozenset(eligible) != frozenset(self._eligible) or known != self._account_state_known
                        or (self._qa_diagnostics is not None and (active is None)!=(self._active is None))):
                    self._account_epoch += 1
                self._active,self._eligible = active,eligible
                self._account_state_known=known
                self._account_revision += 1
                self._generation += 1
                self._unlocked = False
                self._auth = None
            # Latch an observed violation before releasing the account mutex.
            # Returning to the previous account set cannot authorize a new
            # ticket, even if the journal has not yet detached the source.
            if (not self._product_capture and self._capture_source is not None and not self._scope_lost
                    and not self._deferred_scope_allowed()):
                self._scope_lost=True
                self._policy_epoch+=1
            policy=self._admission_policy
            if (self._capture_source is not None and policy is not None and policy.recording
                    and (self._scope_lost or not self._has_selected_receiver(policy,self._eligible))
                    and self._emergency_revoke is None):
                self._emergency_revoke=False
                self._policy_epoch+=1
            if self._qa_diagnostics is not None:
                self._qa_state("account_scope", "unbound" if not self._qa_pairs else
                               "test_only" if self._qa_accounts_allowed() else "blocked")
            return self._active,self._eligible

    def account(self):
        return self._refresh_accounts()[0]

    def account_context(self):
        """UI observation, including unknown/empty and sampled ABA transitions."""
        with self._mutex:
            active,eligible=self._refresh_accounts()
            return active,eligible,self._account_state_known,self._account_revision

    def open_session(self):
        self._refresh_accounts()
        with self._mutex:
            self._open = True
            self._unlocked = False
            self._generation += 1
            self._auth = None

    def suspend(self):
        """Invalidate visible results on any background transition."""
        with self._mutex:
            self._generation += 1
            self._unlocked = False

    def cancel_ui_operations(self):
        """Cancel queued/in-flight UI work without changing recording or lock."""
        with self._mutex:
            self._generation+=1

    def cancel_queries(self):
        """Invalidate only search/statistics work while input is being edited."""
        with self._mutex:
            self._query_generation+=1

    def close_session(self):
        with self._mutex:
            self._open = False
            self._generation += 1
            self._unlocked = False
            self._auth = None

    def begin_auth(self, enable=False, *, cleanup=False, expected_context=None):
        with self._mutex:
            context=self.account_context()
            active,eligible=context[:2]
            if expected_context is not None and expected_context!=context:
                raise OperationError("account_scope")
            if (not self._open or self._stopping.is_set() or
                    (cleanup is True and (not self._account_state_known or active is not None or eligible or enable)) or
                    (cleanup is not True and not active)):
                raise OperationError("session_closed")
            if self._auth is not None and self._auth[3]>=time.monotonic():
                raise OperationError("auth_pending")
            token = secrets.token_hex(16)
            self._auth = (token,active,bool(enable),time.monotonic()+120,cleanup is True)
            return token

    def cancel_auth(self, token):
        with self._mutex:
            if self._auth is not None and self._auth[0]==token:
                self._auth=None

    def complete_auth(self, token, success, callback):
        with self._mutex:
            active,eligible=self._refresh_accounts()
            pending=self._auth
            if pending is not None and pending[0]==token:
                self._auth=None
            if (not pending or pending[0]!=token or pending[1]!=active or pending[3]<time.monotonic()
                    or success is not True or not self._open or self._stopping.is_set()
                    or (pending[4] and (eligible or not self._account_state_known))):
                self._dispatch(lambda:callback({"ok":False,"error":"auth_denied"}))
                return
            self._generation += 1
            self._unlocked = not pending[4]
            enable = pending[2]
            cleanup = pending[4]
            self._enqueue("auth_clear_inactive" if cleanup else "auth_enable" if enable else "state",{},callback)

    def request(self, op, params, callback):
        patch=params.get("patch")
        if self._product_capture and op=="settings" and (
                type(patch) is not dict or set(patch)-{"hide_text","reset"}):
            self._dispatch(lambda:callback({"ok":False,"error":"invalid_settings"}))
            return
        if self._product_capture and op not in ("state","query","detail","delete","clear","clear_preview","stats","settings"):
            self._dispatch(lambda:callback({"ok":False,"error":"unsupported_operation"}))
            return
        if op == "lock":
            self.suspend()
            op = "state"
        if op not in ("state","query","detail","favorite","delete","clear","clear_preview","stats","settings","navigate","backup_export","backup_import","clear_inactive"):
            self._dispatch(lambda:callback({"ok":False,"error":"unsupported_operation"}))
            return
        self._enqueue(op,dict(params),callback)

    def _enqueue(self, op, params, callback):
        with self._mutex:
            active,eligible = self._refresh_accounts()
            if not self._open or self._stopping.is_set():
                return
            if op=="auth_clear_inactive" and (not self._account_state_known or active is not None or eligible):
                self._dispatch(lambda:callback({"ok":False,"error":"account_scope"}))
                return
            if op in ("query","stats"):
                self._query_generation += 1
            tag = (self._generation,self._query_generation if op in ("query","stats") else None)
            if "expected_context" in params and params.pop("expected_context")!=(active,eligible,self._account_state_known,self._account_revision):
                self._deliver(callback,tag,{"ok":False,"error":"account_scope"})
                return
            if "expected_account" in params and params.pop("expected_account")!=active:
                self._deliver(callback,tag,{"ok":False,"error":"account_scope"})
                return
            patch = params.get("patch")
            if op=="settings" and isinstance(patch,dict):
                # Bind the policy keys to the queued request, not a mutable
                # dictionary owned by the caller.
                patch=params["patch"]=dict(patch)
            policy_change = (not self._product_capture and op=="settings" and
                             isinstance(patch,dict) and bool(set(patch)&Policy.__dataclass_fields__.keys()))
            revoke = policy_change and (patch.get("recording") is False or patch.get("consent") is False)
            if revoke:
                # Revocation is an independent fail-closed intent, not a UI
                # request that may vanish when the fragment/account changes.
                self._emergency_revoke = bool(patch.get("consent") is False or self._emergency_revoke)
                self.capture_diagnostic("recording_stop_requested")
                self._policy_epoch += 1
                self._generation += 1
                tag=(self._generation,None)
                patch["recording"]=False
            elif policy_change and self._emergency_revoke is not None and (patch.get("recording") is True or patch.get("consent") is True):
                self._deliver(callback,tag,{"ok":False,"error":"revocation_pending"})
                return
            try:
                self._queue.put_nowait((op,params,callback,tag,active,eligible,policy_change))
                if policy_change:
                    # Stop admitting and invalidate queued snapshots as soon as
                    # a policy mutation is accepted, not when the writer catches up.
                    self._pending_policy_changes += 1
                    self._policy_epoch += 1
            except queue.Full:
                self._counts["queue_full"] += 1
                if revoke:
                    self._deliver(callback,tag,{"ok":False,"error":"queue_full_recording_paused"})
                    return
                self._deliver(callback,tag,{"ok":False,"error":"queue_full"})

    def _valid(self, tag):
        with self._mutex:
            return (self._open and not self._stopping.is_set()
                    and tag[0]==self._generation and (tag[1] is None or tag[1]==self._query_generation))

    def _deliver(self, callback, tag, result):
        def guarded():
            try:
                self._refresh_accounts()
                if self._valid(tag):
                    callback(result)
            except Exception as exc:
                self.qa_ui_failure("callback", exc)
        try:
            self._dispatch(guarded)
        except Exception as exc:
            self.qa_ui_failure("callback", exc)

    def set_capture_status(self, status):
        """Publish adapter availability; this is never per-event proof."""
        with self._mutex:
            if status != self._capture_status:
                self._capture_status = status
                self._policy_epoch += 1
            if self._qa_diagnostics is not None:
                self._qa_diagnostics.state("capture","stopped" if status=="experimental_capture_ready" else status)

    def capture_status(self):
        with self._mutex:
            return self._capture_status

    def history_revision(self, context):
        """Cheap committed-capture revision; never reads storage or account providers."""
        with self._mutex:
            if (context!=(self._active,self._eligible,self._account_state_known,self._account_revision)
                    or not self._open or self._stopping.is_set() or not self._account_state_known
                    or not self._active or (self._protected and not self._unlocked)):
                return None
            return self._counts["saved"]

    def capture_presentation(self, context):
        """Small, read-only UI snapshot; no journal work or new account reads."""
        with self._mutex:
            policy=self._admission_policy
            if (context!=(self._active,self._eligible,self._account_state_known,self._account_revision)
                    or not self._open or self._stopping.is_set() or not self._account_state_known
                    or not self._active or (self._protected and not self._unlocked)
                    or policy is None):
                return None
            available=self._capture_available()
            return (self._presented_capture_status(), available,
                    bool((self._product_capture or available) and self._emergency_revoke is None and policy.recording and not self._storage_full),
                    self._has_selected_receiver(policy,self._eligible))

    def defer_experimental_capture(self, source):
        """Register a dormant QA source, not a live publication binding."""
        with self._capture_source_lock, self._mutex:
            if (self._stopping.is_set() or not self._allow_experimental_capture
                    or not self._qa_pairs or self._capture_source is not None):
                raise OperationError("capture_unavailable")
            self._capture_source=source
            self.set_capture_status("experimental_capture_ready")

    def defer_product_capture(self, source):
        """Register the own-package observer for the enabled plugin lifecycle."""
        with self._capture_source_lock, self._mutex:
            if (self._stopping.is_set() or not self._product_capture or self._capture_source is not None):
                raise OperationError("capture_unavailable")
            self._capture_source=source
            self.set_capture_status(self._ready_status)
            try:
                self._queue.put_nowait(("source_ready",None,None,None,None,None,False))
            except queue.Full:
                pass

    def active_capture_allowed(self):
        with self._mutex:
            return (self._product_capture and self._capture_ready()
                    and UNKNOWN_ACCOUNT in self._admission_policy.accounts)

    def _source_wanted(self):
        policy=self._admission_policy
        return (not self._stopping.is_set() and self._capture_source is not None
                and self._capture_status in (self._ready_status,self._running_status,"blocked_capture_worker",
                                              "active_capture_retry" if self._product_capture else self._ready_status)
                and not self._scope_lost
                and self._emergency_revoke is None
                and policy is not None and (self._product_capture or policy.consent) and policy.recording
                and not self._storage_full
                and self._deferred_scope_allowed()
                and self._has_selected_receiver(policy,self._eligible))

    def _has_selected_receiver(self, policy, eligible):
        if self._product_capture:
            # Unattributed published notifications remain in the common history.
            # Do not assign an arbitrary Telegram account.
            return UNKNOWN_ACCOUNT in policy.accounts
        selected=policy.accounts.intersection(eligible)
        # A QA peer may be logged in as part of the isolated environment,
        # but only configured recipients can have capture tickets.
        if self._capture_source is not None:
            selected=selected.intersection(self._qa_receivers)
        return bool(selected)

    def _deferred_scope_allowed(self):
        if self._product_capture:
            return True
        return (self._account_state_known and self._active in self._eligible
                and bool(self._eligible) and set(self._eligible)<=self._qa_participants)

    def _stop_capture_source(self, source):
        try:
            return "stopped" if source.stop()=="stopped" else "blocked_capture_detach"
        except Exception:
            self.capture_diagnostic("detach_failed")
            return "blocked_capture_detach"

    def _detach_capture_source(self, *, blocking=True):
        if not self._capture_source_lock.acquire(blocking=blocking):
            return
        try:
            with self._mutex:
                source=self._capture_source
                if source is None:
                    return
                self.set_capture_status("stopped")
            result=self._stop_capture_source(source)
            with self._mutex:
                if result=="stopped":
                    self._capture_source=None
                else:
                    self.set_capture_status(result)
        finally:
            self._capture_source_lock.release()

    def _sync_capture_source(self):
        # Only the journal worker starts the deferred source. Start and stop
        # run outside the policy mutex: a hook may call back into capture_ticket.
        with self._capture_source_lock:
            with self._mutex:
                source=self._capture_source
                if source is None or self._stopping.is_set():
                    return
                policy=self._admission_policy
                if not self._product_capture and policy is not None and policy.recording:
                    self._refresh_accounts()
                wanted=self._source_wanted()
                status=self._capture_status
                if self._product_capture and status=="active_capture_retry":
                    if not wanted:
                        self._source_retry_delay=1.0
                        self.set_capture_status(self._ready_status)
                    elif time.monotonic()>=self._source_retry_at and self._pending_policy_changes==0:
                        self.set_capture_status(self._ready_status)
                    return
                if status==self._running_status and not wanted:
                    self.set_capture_status("manual_account_blocked" if self._scope_lost else self._ready_status)
                elif status in (self._ready_status,"blocked_capture_worker") and self._scope_lost:
                    self.set_capture_status("manual_account_blocked")
                    return
                elif status=="blocked_capture_worker":
                    # Check the retired thread, never repeatedly install hooks.
                    pass
                elif not (status==self._ready_status and wanted and self._pending_policy_changes==0):
                    return
                epoch=self._capture_epochs()
            if status==self._running_status:
                result=self._stop_capture_source(source)
                if result!="stopped":
                    self.set_capture_status(result)
                return
            if status=="blocked_capture_worker":
                if not source.restart_ready():
                    return
                with self._mutex:
                    if self._scope_lost:
                        self.set_capture_status("manual_account_blocked")
                        return
                    if self._stopping.is_set() or self._capture_status!=status:
                        return
                    self.set_capture_status(self._ready_status)
                # The next journal iteration reevaluates consent and policy.
                return
            try:
                result=source.start(runtime_evidence=True)
            except Exception:
                self.capture_diagnostic("binding_exception")
                result="blocked_capture_binding"
            if result not in (self._running_status,"blocked_capture_binding",
                              "blocked_capture_detach","blocked_capture_worker"):
                result="blocked_capture_binding"
            with self._mutex:
                # A revocation or account change while installing must not
                # publish a live binding or authorize any content.
                if not self._product_capture:
                    self._refresh_accounts()
                if (self._source_wanted() and self._pending_policy_changes==0
                        and epoch==self._capture_epochs()
                        and self._capture_status==self._ready_status):
                    if self._product_capture and result=="blocked_capture_binding":
                        self._source_retry_at=time.monotonic()+self._source_retry_delay
                        self._source_retry_delay=min(30.0,self._source_retry_delay*2)
                        self.set_capture_status("active_capture_retry")
                    else:
                        self.set_capture_status(result)
                        if self._product_capture and result==self._running_status:
                            self._source_retry_delay=1.0
                            self._active_query_degraded=False
                            # The new thread may have scanned before the
                            # controller published the running state.
                            wake=getattr(source,"request_scan",None)
                            if wake is not None:
                                wake()
                    if result in (self._running_status,"blocked_capture_worker"):
                        return
                elif self._capture_status==self._ready_status and self._scope_lost:
                    self.set_capture_status("manual_account_blocked")
            # Also clean up failed or invalidated starts; never leave an
            # adapter installed after its authorization epoch has expired.
            stopped=self._stop_capture_source(source)
            if stopped!="stopped":
                self.set_capture_status(stopped)

    def capture_diagnostic(self, code):
        if code=="verifier_queue_full":
            with self._mutex:
                self._counts[code]=min(self._counts[code]+1,2**31-1)
        if self._product_capture and code in ("active_query_ok","active_query_error","active_item_error","active_inventory_full",
                "active_start_error","active_hook_unavailable","detach_failed",
                "drawer_native_inserted","drawer_native_error","drawer_native_binding_error",
                "storage_recovery_error","storage_full","storage_recovered","storage_error"):
            with self._mutex:
                self._counts[code]=min(self._counts.get(code,0)+1,2**31-1)
                if code in ("active_query_error","active_query_ok"):
                    self._active_query_degraded=code=="active_query_error"
        if self._qa_diagnostics is not None:
            self._qa_diagnostics.count(code)

    def qa_report(self):
        if self._qa_diagnostics is None:
            return None
        with self._mutex:
            self._refresh_accounts()
            self._qa_state("recording", "on" if self._capture_ready() else "off")
            return self._qa_diagnostics.report()

    def _qa_measure(self, key, start):
        if self._qa_diagnostics is not None:
            self._qa_diagnostics.measure(key,(time.monotonic()-start)*1000)

    def qa_measure(self, key, start):
        self._qa_measure(key,start)

    def qa_ui_stage(self, stage, status="started", exc=None):
        if self._qa_diagnostics is not None:
            self._qa_diagnostics.ui_stage(stage, status, exc)

    def qa_ui_failure(self, stage, exc=None):
        if self._qa_diagnostics is not None:
            self._qa_diagnostics.ui_failure(stage, exc)

    def qa_ui_insets(self, status, top=None, bottom=None):
        if self._qa_diagnostics is not None:
            self._qa_diagnostics.ui_insets(status, top, bottom)

    def _qa_state(self, key, value):
        if self._qa_diagnostics is not None:
            self._qa_diagnostics.state(key,value)

    def _qa_accounts_allowed(self):
        return (not self._scope_lost and (self._qa_diagnostics is None or
                (self._account_state_known and bool(self._eligible) and self._active in self._eligible and
                 set(self._eligible)<=self._qa_participants)))

    def _publish_policy(self, policy):
        with self._mutex:
            if policy != self._admission_policy:
                self._admission_policy = policy
                self._policy_epoch += 1
            if (self._capture_source is not None and policy is not None and policy.recording
                    and (self._scope_lost or not self._has_selected_receiver(policy,self._eligible))
                    and self._emergency_revoke is None):
                self._emergency_revoke=False

    def _finish_policy_change(self, pending):
        if pending:
            with self._mutex:
                self._pending_policy_changes -= 1

    def _capture_available(self):
        if self._capture_source is not None:
            return (not self._scope_lost and self._deferred_scope_allowed()
                    and self._capture_status in (self._ready_status,self._running_status,"blocked_capture_worker",
                                                  "active_capture_retry" if self._product_capture else self._ready_status))
        if self._product_capture:
            return False
        if self._qa_diagnostics is not None:
            return (bool(self._qa_pairs) and self._capture_status in ("experimental_capture_ready","experimental_capture_binding")
                    and self._qa_accounts_allowed())
        return (self._capture_status=="verified" or
                (self._allow_experimental_capture and bool(self._qa_pairs) and
                 self._capture_status in ("experimental_capture_ready","experimental_capture_binding") and self._qa_accounts_allowed()))

    def _capture_ready(self):
        policy = self._admission_policy
        return (not self._stopping.is_set() and self._capture_available()
                and self._capture_status not in (self._ready_status,"blocked_capture_worker","active_capture_retry")
                and self._pending_policy_changes==0 and self._emergency_revoke is None and policy is not None
                and (self._product_capture or policy.consent) and policy.recording and not self._storage_full)

    def _allows_metadata(self, account, dialog, category, archived):
        policy = self._admission_policy
        try:
            valid_ids=all(type(value) is str and 0<len(value.encode("utf-8"))<=256 for value in (account,dialog))
        except UnicodeError:
            valid_ids=False
        eligible = (account==UNKNOWN_ACCOUNT and category in CATEGORIES
                    and archived is False) if self._product_capture else account in self._eligible
        return (self._capture_ready() and valid_ids and type(category) is str
                and type(archived) is bool and eligible
                and (not self._allow_experimental_capture or (account,dialog) in self._qa_pairs)
                and account in policy.accounts and (self._product_capture or category in policy.categories)
                and (self._product_capture or ((account,dialog) not in policy.exclusions
                     and not (policy.exclude_archived and archived))))

    def allows_capture(self, account, dialog, category, archived):
        """Check metadata before formatting any notification text."""
        with self._mutex:
            if self._product_capture:
                return self._allows_metadata(account,dialog,category,archived)
            if (self._qa_diagnostics is not None and not self._stopping.is_set()
                    and self._capture_status=="experimental_capture_binding"
                    and self._admission_policy is not None and self._admission_policy.recording):
                # Refresh even if a previously observed foreign account blocked
                # admission. Never rely on stale account membership to resume.
                self._refresh_accounts()
                return self._allows_metadata(account,dialog,category,archived)
            if not self._capture_ready():
                return False
            self._refresh_accounts()
            return self._allows_metadata(account,dialog,category,archived)

    def _capture_epochs(self):
        return (self._policy_epoch,0 if self._product_capture else self._account_epoch)

    def capture_ticket(self, account, dialog, category, archived):
        """Bind the earliest permitted observation to policy/account epochs."""
        with self._mutex:
            if not self.allows_capture(account,dialog,category,archived):
                return None
            return (*self._capture_epochs(),account,dialog,category,archived)

    def capture_ticket_valid(self, ticket, account, dialog, category, archived):
        with self._mutex:
            current=self.capture_ticket(account,dialog,category,archived)
            return current is not None and type(ticket) is tuple and ticket==current

    def submit(self, snapshot, proof=None, ticket=None, *, receipt=None):
        """Admission is not a commit; product receipts resolve on writer outcome."""
        if receipt is not None and (not self._product_capture or type(receipt) is not Future or receipt.done()):
            return False
        verify=observed_snapshot if self._product_capture else verified_snapshot
        if verify(snapshot,proof) is None:
            self.capture_diagnostic("rejected_proof")
            return False
        with self._mutex:
            if receipt is not None and (receipt.running() or receipt.done()):
                return False
            if not self.capture_ticket_valid(ticket,snapshot.account,snapshot.dialog,snapshot.category,snapshot.archived):
                self.capture_diagnostic("rejected_ticket")
                return False
            # The separate experimental package stores only controlled synthetic
            # messages, never ordinary account traffic. This is not a release
            # capture filter and does not imply complete coverage.
            if self._allow_experimental_capture and self._capture_status=="experimental_capture_binding" and not snapshot.text.startswith("REWIND_QA_"):
                self.capture_diagnostic("rejected_marker")
                return False
            if self._qa_diagnostics is not None:
                self.capture_diagnostic("marker_verified")
            try:
                if receipt is not None and not receipt.set_running_or_notify_cancel():
                    return False
                self._queue.put_nowait(("capture",snapshot,receipt,self._capture_epochs(),None,None,False))
                return True
            except queue.Full:
                if receipt is not None:
                    receipt.set_result("queue_full")
                self._counts["queue_full"] += 1
                self.capture_diagnostic("queue_full")
                return False

    def _capture_cancelled(self, snapshot, tag):
        with self._mutex:
            if not self._product_capture:
                self._refresh_accounts()
            return (tag!=self._capture_epochs()
                    or not self._allows_metadata(snapshot.account,snapshot.dialog,snapshot.category,snapshot.archived))

    def stop(self):
        with self._mutex:
            self.close_session()
            self._stopping.set()
            self._publish_policy(None)
        # Do not wait on a source installation during unload. Admission is
        # already closed; the worker's finally block owns eventual cleanup.
        self._detach_capture_source(blocking=False)
        # Wake the worker; it owns and closes its repository.
        try:
            self._queue.put_nowait(("stop",None,None,None,None,None,False))
        except queue.Full:
            pass

    def join(self,timeout=1):
        self._thread.join(timeout)
        return not self._thread.is_alive()

    @staticmethod
    def _configuration(data):
        if not data:
            return Policy(),{"hide_text":False,"lock_enabled":False}
        policy=Policy.from_dict(data.get("policy",{}))
        options=data.get("options",{})
        if type(options) is not dict or set(options)-{"hide_text","lock_enabled"} or any(type(v) is not bool for v in options.values()):
            raise OperationError("invalid_configuration")
        return policy,{"hide_text":options.get("hide_text",False),"lock_enabled":options.get("lock_enabled",False)}

    def _open_storage(self):
        # A rapid reload can overlap the old writer's asynchronous shutdown.
        # Retry only its exclusive lease, never corrupt data or missing keys.
        deadline=time.monotonic()+2.0
        while not self._stopping.is_set():
            try:
                return self._storage()
            except StorageBusy:
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    raise
                if self._stopping.wait(min(0.05,remaining)):
                    break
        raise QueryCancelled("cancelled")

    def _settings_data(self,policy,options):
        if self._product_capture:
            return {"options":{"hide_text":options["hide_text"]}}
        return {"policy":policy.to_dict(),"options":options}

    def _persist_revocation(self,repo,policy,options,revoke):
        next_policy=(replace(policy,recording=False) if self._product_capture else
                     replace(policy,recording=False,consent=False if revoke else policy.consent))
        data=self._settings_data(next_policy,options)
        if self._product_capture:
            # A stop/revoke changes no retention or limit. Never make this
            # monotone permission reduction depend on pruning/capacity.
            repo.set_settings(data)
        else:
            repo.configure(data,next_policy)
        with self._mutex:
            self._publish_policy(next_policy)
            if self._emergency_revoke is revoke:
                self._emergency_revoke=None
                self.capture_diagnostic("recording_stop_committed")
        return next_policy

    def _pause_for_disk_full(self,repo,policy,options):
        return self._pause_for_storage_error(policy,disk_full=True)

    def _pause_for_storage_error(self,policy,*,disk_full=False):
        policy=replace(policy,recording=False)
        with self._mutex:
            self._storage_full=True
            self._storage_recovery_error=not disk_full
            self._storage_retry_at=time.monotonic()+self.PRODUCT_STORAGE_RETRY_SECONDS
            self._publish_policy(policy)
            self._emergency_revoke=None
        self.capture_diagnostic(self._product_storage_status())
        return policy

    def _presented_capture_status(self):
        if self._product_capture:
            if self._storage_full:
                return self._product_storage_status()
            if self._capture_status==self._running_status and self._active_query_degraded:
                return "active_query_retry"
        return self._capture_status

    def _product_storage_status(self):
        return "storage_recovery_error" if self._storage_recovery_error else "storage_full"

    def _retry_product_storage(self,repo,policy,options,*,force=False):
        if (not self._product_capture or not self._storage_full or
                self._stopping.is_set() or
                (not force and time.monotonic()<self._storage_retry_at)):
            return policy
        # A successful encrypted settings transaction is a bounded write probe,
        # not a promise that every subsequent (larger) insert will succeed.
        try:
            repo.ensure_avatar_schema()
            repo.set_settings(self._settings_data(policy,options))
        except Exception as exc:
            # Keystore/JNI failures can be transient or permanent. Keep the
            # writer and repository alive for UI reads and later recovery;
            # never expose exception contents or enable unencrypted writes.
            with self._mutex:
                self._storage_recovery_error=not self._disk_full(exc)
            self.capture_diagnostic(self._product_storage_status())
            return policy
        finally:
            # Schedule after the attempt, even if a slow native crypto
            # call fails, so a persistent failure cannot cause a tight loop.
            self._storage_retry_at=time.monotonic()+self.PRODUCT_STORAGE_RETRY_SECONDS
        with self._mutex:
            if self._stopping.is_set():
                return policy
            policy=replace(policy,recording=True)
            self._storage_full=False
            self._storage_recovery_error=False
            self._publish_policy(policy)
        self.capture_diagnostic("storage_recovered")
        return policy

    def _capture_control(self,policy):
        with self._mutex:
            revoke=self._emergency_revoke
            result={"recording":bool(policy.recording and revoke is None and not self._storage_full),
                    "pending":revoke is not None}
            if not self._product_capture:
                result["consent"]=bool(policy.consent and revoke is not True)
            return result

    def _initialize_storage(self):
        repo=crypto=None
        try:
            started=time.monotonic()
            path,crypto=self._open_storage()
            self._qa_state("keystore","self_test_passed")
            if self._stopping.is_set():
                raise QueryCancelled("cancelled")
            repo=Repository(path,crypto)
            data=repo.get_settings()
            if self._product_capture:
                # The enabled plugin is the sole recording preference.
                # Legacy recording, account/category selections and dirty
                # session markers do not control the new product.
                policy=ProductPolicy(recording=True)
                with self._mutex:
                    self._storage_full=False
                    self._storage_recovery_error=False
                old_options=data.get("options",{})
                if not isinstance(old_options,dict) or type(old_options.get("hide_text",False)) is not bool:
                    raise OperationError("invalid_configuration")
                options={"hide_text":old_options.get("hide_text",False),"lock_enabled":False}
            else:
                policy,options=self._configuration(data)
            if self._allow_experimental_capture and (policy.recording or policy.consent):
                # Every QA process/loader activation requires fresh consent.
                # A crash before a queued revoke is persisted must not
                # reactivate capture, including after a changed QA pair.
                policy=replace(policy,recording=False,consent=False)
                repo.configure({"policy":policy.to_dict(),"options":options},policy)
            else:
                if self._product_capture:
                    # Rewrite legacy settings once without modifying
                    # authenticated history rows. Fresh defaults need no
                    # storage write just to start the observer.
                    try:
                        next_data=self._settings_data(policy,options)
                        if not repo.avatar_schema_ready:
                            # The old encrypted v2 history is readable, but
                            # additive migration needs free database pages.
                            policy=self._pause_for_disk_full(repo,policy,options)
                        elif data and data!=next_data:
                            repo.set_settings(next_data)
                    except Exception as exc:
                        policy=self._pause_for_storage_error(policy,disk_full=self._disk_full(exc))
                else:
                    repo.prune(policy)
            with self._mutex:
                self._protected=options["lock_enabled"]
                self._publish_policy(policy)
            self._qa_state("storage","ready")
            self._qa_measure("storage_open_ms",started)
            return repo,crypto,policy,options
        except BaseException:
            self._close_storage(repo,crypto)
            raise

    @staticmethod
    def _close_storage(repo,crypto):
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass
        if crypto is not None and hasattr(crypto,"close"):
            try:
                crypto.close()
            except Exception:
                pass

    def _run(self):
        repo=crypto=None
        storage_error="storage_unavailable"
        policy,options=(ProductPolicy() if self._product_capture else Policy()),{"hide_text":False,"lock_enabled":True}
        next_open_at=0.0
        attempted_open=False
        last_prune=time.monotonic()
        filter_generation=None
        try:
            while True:
                if (repo is None and not self._stopping.is_set() and
                        (not attempted_open or (self._product_capture and time.monotonic()>=next_open_at))):
                    attempted_open=True
                    # A failed open must release its Keystore/lease before
                    # another attempt; never regenerate keys or clear data.
                    self._close_storage(None,crypto)
                    crypto=None
                    try:
                        repo,crypto,policy,options=self._initialize_storage()
                        storage_error=None
                        filter_generation=None
                    except Exception:
                        storage_error="storage_unavailable"
                        self._qa_state("storage","unavailable")
                        self._qa_state("keystore","not_confirmed")
                        self.capture_diagnostic("storage_error")
                        self._publish_policy(None)
                        next_open_at=time.monotonic()+self.PRODUCT_STORAGE_RETRY_SECONDS
                with self._mutex:
                    revoke = self._emergency_revoke
                    generation = self._generation
                    if self._stopping.is_set() and (revoke is None or repo is None):
                        break
                if repo is not None:
                    if generation != filter_generation:
                        repo.clear_search_filter()
                        filter_generation=generation
                    repo.expire_search_filter()
                if revoke is not None and repo is not None:
                    try:
                        policy=self._persist_revocation(repo,policy,options,revoke)
                    except Exception as exc:
                        if self._product_capture and self._disk_full(exc):
                            policy=self._pause_for_disk_full(repo,policy,options)
                        else:
                            storage_error="storage_unavailable"
                            self._qa_state("storage","unavailable")
                            self.capture_diagnostic("storage_error")
                            self._publish_policy(None)
                            repo.close()
                            repo=None
                if self._stopping.is_set():
                    # Re-read the latch under the mutex before leaving; a
                    # revoke may have arrived after the loop's first read.
                    continue
                if repo is not None and self._product_capture and self._storage_full:
                    policy=self._retry_product_storage(repo,policy,options)
                self._sync_capture_source()
                if not self._product_capture and repo is not None and time.monotonic()-last_prune>=60:
                    try:
                        repo.prune(policy)
                    except Exception:
                        storage_error="storage_unavailable"
                        self._qa_state("storage","unavailable")
                        self.capture_diagnostic("storage_error")
                        self._publish_policy(None)
                        repo.close()
                        repo=None
                    last_prune=time.monotonic()
                try:
                    op,params,callback,tag,active,eligible,policy_change=self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if op=="stop" or self._stopping.is_set():
                    if op=="capture" and callback is not None:
                        callback.set_result("cancelled")
                    continue
                if op=="source_ready":
                    continue
                if op=="capture":
                    outcome="error"
                    if repo is not None:
                        started=time.monotonic()
                        try:
                            cancelled=lambda:self._capture_cancelled(params,tag)
                            if cancelled():
                                raise QueryCancelled("cancelled")
                            result=repo.add(params,policy,cancelled=cancelled,
                                            commit_guard=self._mutex)
                            outcome=result
                            with self._mutex:
                                self._counts[result]+=1
                                if result=="saved":
                                    self._last_saved_ms=int(time.time()*1000)
                            self.capture_diagnostic(result)
                        except QueryCancelled:
                            outcome="cancelled"
                            with self._mutex:
                                self._counts["excluded"]+=1
                            self.capture_diagnostic("excluded")
                        except Exception as exc:
                            with self._mutex:
                                self._counts["errors"]+=1
                            if self._product_capture and self._disk_full(exc):
                                # A failed insert rolls back; never evict history.
                                # Keep the repository open for reading and explicit deletion.
                                policy=self._pause_for_disk_full(repo,policy,options)
                                outcome="storage_full"
                            elif self._product_capture:
                                policy=self._pause_for_storage_error(policy)
                            else:
                                storage_error="storage_unavailable"
                                self._qa_state("storage","unavailable")
                                self.capture_diagnostic("storage_error")
                                self._publish_policy(None)
                                repo.close()
                                repo=None
                        finally:
                            if callback is not None:
                                callback.set_result(outcome)
                            self._qa_measure("save_ms",started)
                    else:
                        if callback is not None:
                            callback.set_result(outcome)
                        self.capture_diagnostic("storage_error")
                    continue
                self._refresh_accounts()
                # The session can change while the worker is blocked in
                # queue.get(). Invalidate before processing the next UI op.
                if repo is not None:
                    with self._mutex:
                        generation=self._generation
                    if generation!=filter_generation:
                        repo.clear_search_filter()
                        filter_generation=generation
                if not self._valid(tag):
                    self._finish_policy_change(policy_change)
                    continue
                reply=None
                started=time.monotonic()
                try:
                    with self._mutex:
                        locked=self._protected and not self._unlocked
                    if op=="state":
                        result=self._state(repo,storage_error,policy,options,active,eligible,locked)
                    elif repo is None:
                        raise OperationError(storage_error or "storage_unavailable")
                    elif op=="auth_clear_inactive":
                        if active is not None or eligible or not self._account_state_known:
                            raise OperationError("account_scope")
                        def no_account_cancelled():
                            if self._cancelled(tag):
                                return True
                            with self._mutex:
                                return not self._account_state_known or self._active is not None or bool(self._eligible)
                        repo.clear_all_local(cancelled=no_account_cancelled)
                        result=self._state(repo,None,policy,options,active,eligible,locked)
                    elif not active:
                        raise OperationError("no_account")
                    elif locked:
                        raise OperationError("locked")
                    elif op in ("settings","auth_enable"):
                        policy,options=self._settings(repo,policy,options,params,eligible,op=="auth_enable",tag)
                        with self._mutex:
                            self._protected=options["lock_enabled"]
                            self._publish_policy(policy)
                            if (tag[0]==self._generation and self._emergency_revoke is not None
                                    and not policy.recording and (not self._emergency_revoke or self._product_capture or not policy.consent)):
                                # A successful matching settings commit has
                                # already durably applied the revocation.
                                self._emergency_revoke=None
                                self.capture_diagnostic("recording_stop_committed")
                        if self._capture_source is not None:
                            self._finish_policy_change(policy_change)
                            policy_change=False
                            self._sync_capture_source()
                        result=self._state(repo,None,policy,options,active,eligible,False)
                    else:
                        scope=(active,)
                        if params.get("all_accounts") is True:
                            scope=tuple(eligible) if self._product_capture else tuple(x for x in eligible if x==active or x in policy.accounts)
                        if self._product_capture:
                            # Unattributed records are a separate local scope,
                            # visible even after disabling their collection.
                            scope=tuple(eligible)+(UNKNOWN_ACCOUNT,) if params.get("all_accounts",True) is True else (active,UNKNOWN_ACCOUNT)
                        requested=params.get("account")
                        if requested is not None:
                            if requested not in scope:
                                raise OperationError("account_scope")
                            scope=(requested,)
                        result=self._operate(repo,policy,op,params,scope,active,eligible,tag)
                        if self._product_capture and op in ("clear","delete") and result.get("changed",0)>0:
                            policy=self._retry_product_storage(repo,policy,options,force=True)
                            self._sync_capture_source()
                    reply={"ok":True,"data":result}
                except QueryCancelled:
                    pass
                except (OperationError,self._backup_error,HistoryChanged) as exc:
                    reply={"ok":False,"error":str(exc)}
                    self.capture_diagnostic("operation_error")
                except Exception:
                    with self._mutex:
                        self._counts["errors"]+=1
                    self.capture_diagnostic("operation_error")
                    # Do not expose exception repr, traceback, SQL values, or text.
                    reply={"ok":False,"error":"operation_failed"}
                finally:
                    self._finish_policy_change(policy_change)
                    if op in ("state","query","stats","backup_export","backup_import") and reply is not None and reply.get("ok"):
                        self._qa_measure(op+"_ms",started)
                if reply is not None:
                    self._deliver(callback,tag,reply)
        finally:
            self._publish_policy(None)
            self._detach_capture_source()
            self._qa_state("storage","closed")
            if repo is not None:
                try:
                    repo.close()
                except Exception:
                    try:
                        repo.close()
                    except Exception:
                        pass
            if crypto is not None and hasattr(crypto,"close"):
                try:
                    crypto.close()
                except Exception:
                    pass
            while True:
                try:
                    op,_,receipt,_,_,_,_=self._queue.get_nowait()
                    if op=="capture" and receipt is not None:
                        receipt.set_result("cancelled")
                except queue.Empty:
                    break

    def _state(self,repo,error,policy,options,active,eligible,locked):
        with self._mutex:
            status=self._presented_capture_status()
            available=self._capture_available()
            known=self._account_state_known
            revision=self._account_revision
        result={"locked":locked,"lock_enabled":options["lock_enabled"],"capture_status":status,
                "capture_available":available,"storage_error":error,"account_available":active is not None,
                "account_state_known":known,"account_revision":revision}
        if self._product_capture:
            result["product_capture"]=True
            result["storage_full"]=self._storage_full
            if self._storage_full:
                result["capture_status"]=self._product_storage_status()
            if repo is not None and not error:
                result["capture_control"]=self._capture_control(policy)
        if active is None and not eligible and known and repo is not None and not error:
            result["local_cleanup_available"]=repo.count()>0
        if locked or error or not active:
            return result
        visible_policy=policy.to_dict()
        if self._emergency_revoke is not None:
            visible_policy["recording"]=False
        if self._product_capture:
            visible_policy.pop("categories",None)
            if self._storage_full:
                visible_policy["recording"]=False
            result.update(policy=visible_policy,options={"hide_text":options["hide_text"]},
                          active=active,eligible=list(eligible),count=repo.count_scope(tuple(eligible)+(UNKNOWN_ACCOUNT,)),
                          local_count=repo.count(),capture_selection_available=True)
            return result
        with self._mutex:
            counts=dict(self._counts)
            last=self._last_saved_ms
        size=0
        for suffix in ("","-wal","-shm"):
            try:
                size+=Path(str(repo.path)+suffix).stat().st_size
            except OSError:
                pass
        visible_policy=policy.to_dict()
        if (not available and not self._product_capture) or self._emergency_revoke is not None:
            visible_policy["recording"]=False
        if self._emergency_revoke is True:
            visible_policy["consent"]=False
        local_scope=(active,)
        inactive=set(repo.stored_accounts())-set(eligible)
        if self._product_capture:
            inactive.discard(UNKNOWN_ACCOUNT)
        result.update(policy=visible_policy,options=dict(options),active=active,eligible=list(eligible),
                      product_capture=self._product_capture,
                      capture_selection_available=self._has_selected_receiver(policy,eligible),
                      inactive_accounts=sorted(inactive),
                      count=repo.count_scope(local_scope),size_bytes=size,diagnostics=counts,last_saved_ms=last,
                      protected_capacity=repo.protected_capacity(policy))
        return result

    @staticmethod
    def _disk_full(exc):
        return ((getattr(exc,"sqlite_errorcode",0) or 0)&255)==sqlite3.SQLITE_FULL or getattr(exc,"errno",None)==errno.ENOSPC

    def _product_settings(self,repo,policy,options,patch,eligible,tag):
        if not isinstance(patch,dict) or set(patch)-{"hide_text","reset"}:
            raise OperationError("invalid_settings")
        if "reset" in patch and patch!={"reset":True}:
            raise OperationError("invalid_settings")
        next_options=dict(options)
        if patch.get("reset") is True:
            next_options["hide_text"]=False
        else:
            if "hide_text" in patch:
                if type(patch["hide_text"]) is not bool:
                    raise OperationError("invalid_settings")
                next_options["hide_text"]=patch["hide_text"]
        try:
            repo.configure(self._settings_data(policy,next_options),policy,cancelled=lambda:self._cancelled(tag))
        except (sqlite3.Error,OSError) as exc:
            if self._disk_full(exc):
                raise OperationError("storage_full") from None
            raise
        return policy,next_options

    def _settings(self,repo,policy,options,params,eligible,auth_enable,tag):
        patch=params.get("patch",{})
        if self._product_capture:
            return self._product_settings(repo,policy,options,patch,eligible,tag)
        if not isinstance(patch,dict):
            raise OperationError("invalid_settings")
        with self._mutex:
            if patch.get("recording") is True and not self._capture_available():
                raise OperationError("capture_unavailable")
        allowed=set(policy.to_dict())|{"hide_text","lock_enabled"}
        if set(patch)-allowed or (patch.get("lock_enabled") is True and not auth_enable):
            raise OperationError("invalid_settings")
        data=policy.to_dict()
        next_options=dict(options)
        for key,value in patch.items():
            if key in data:
                data[key]=value
            else:
                if type(value) is not bool:
                    raise OperationError("invalid_settings")
                next_options[key]=value
        if auth_enable:
            next_options["lock_enabled"]=True
        try:
            next_policy=Policy.from_dict(data)
        except (ValueError,TypeError):
            raise OperationError("invalid_settings") from None
        if next_policy.recording and not next_policy.consent:
            raise OperationError("consent_required")
        selectable=frozenset(eligible)|({UNKNOWN_ACCOUNT} if self._product_capture else set())
        if not (next_policy.accounts-policy.accounts)<=selectable:
            raise OperationError("account_scope")
        if next_policy.recording and not self._has_selected_receiver(next_policy,eligible):
            # Removing the last selected eligible account is a durable stop,
            # not a hidden intent that can resume on a later accounts patch.
            next_policy=replace(next_policy,recording=False)
        if next_policy.retention_days not in (7,30,90,365,None) or next_policy.limit not in (5000,10000,20000,50000,100000):
            raise OperationError("invalid_settings")
        try:
            repo.configure(self._settings_data(next_policy,next_options),next_policy,cancelled=lambda:self._cancelled(tag))
        except ValueError as exc:
            if str(exc)=="protected_capacity":
                raise OperationError("protected_capacity") from None
            raise
        return next_policy,next_options

    def _cancelled(self,tag):
        self._refresh_accounts()
        return not self._valid(tag)

    def _operate(self,repo,policy,op,p,scope,active,eligible,tag):
        cancel=lambda:self._cancelled(tag)
        if op=="query":
            allowed={"search","category","kind","dialog","start_ms","end_ms","viewed","favorite","sort","offset","limit"}
            args={k:v for k,v in p.items() if k in allowed}
            if self._product_capture:
                args={k:v for k,v in args.items() if k in {"search","offset","limit"}}
            rows,total=repo.query(scope,cancelled=cancel,**args)
            if self._product_capture:
                for row in rows:
                    row.pop("favorite",None)
                    row.pop("viewed",None)
            return {"rows":rows,"total":total}
        if op in ("detail","navigate"):
            row=repo.get(p.get("id"),scope)
            if not row:
                raise OperationError("not_found")
            if op=="detail":
                if self._product_capture:
                    row.pop("favorite",None)
                    row.pop("viewed",None)
                    return row
                repo.mark_viewed(row["id"],scope,cancelled=cancel)
                row["viewed"]=True
                return row
            if self._product_capture and row["account"]==UNKNOWN_ACCOUNT:
                raise OperationError("navigation_unavailable")
            if row["account"]!=active:
                raise OperationError("switch_account_first")
            return {k:row[k] for k in ("account","dialog","message","category")}
        if op in ("favorite","delete"):
            ids=p.get("ids")
            if type(ids) is not list or len(ids)>500 or not all(type(x) is str for x in ids):
                raise OperationError("invalid_selection")
            if op=="favorite":
                return {"changed":repo.set_favorite(ids,p.get("value"),scope,cancelled=cancel)}
            if p.get("confirmed") is not True:
                raise OperationError("confirmation_required")
            return {"changed":repo.delete(ids,scope,cancelled=cancel)}
        if op=="clear_preview":
            if not self._product_capture:
                raise OperationError("unsupported_operation")
            return {"total":repo.count()}
        if op=="clear":
            if p.get("confirmed") is not True:
                raise OperationError("confirmation_required")
            if self._product_capture:
                expected=p.get("expected_count")
                if type(expected) is not int or expected<0:
                    raise OperationError("confirmation_required")
                if p.get("all_local") is True:
                    return {"changed":repo.clear_all_local(cancelled=cancel,expected_count=expected)}
                return {"changed":repo.clear(scope,cancelled=cancel,expected_count=expected)}
            return {"changed":repo.clear(scope,before_ms=p.get("before_ms"),category=p.get("category"),viewed=p.get("viewed"),cancelled=cancel)}
        if op=="clear_inactive":
            account=p.get("inactive")
            if (p.get("confirmed") is not True or type(account) is not str or account not in repo.stored_accounts()
                    or account in eligible or (self._product_capture and account==UNKNOWN_ACCOUNT)):
                raise OperationError("confirmation_required")
            def inactive_cancelled():
                if cancel():
                    return True
                with self._mutex:
                    return account in self._eligible
            return {"changed":repo.clear((account,),cancelled=inactive_cancelled)}
        if op=="stats":
            start,end=p.get("start_ms"),p.get("end_ms")
            current=repo.stats(scope,start_ms=start,end_ms=end,cancelled=cancel,product=self._product_capture)
            if self._product_capture:
                for key in ("viewed","favorites","categories"):
                    current.pop(key,None)
                return current
            if start is not None and end is not None and end>start:
                previous=repo.stats(scope,start_ms=start-(end-start),end_ms=start,cancelled=cancel)["total"]
                current["previous_total"]=previous
                current["change_percent"]=(current["total"]-previous)*100/previous if previous else None
            return current
        if op in ("backup_export","backup_import"):
            if self._backup_backend is None or self._file_reader is None or self._file_writer is None:
                raise OperationError("backup_unavailable")
            if p.get("confirmed") is not True:
                raise OperationError("confirmation_required")
            uri=p.get("uri")
            if type(uri) is not str or not uri.startswith("content://") or len(uri)>8192:
                raise OperationError("invalid_document")
            password=p.get("password")
            if op=="backup_export":
                rows=repo.export_rows(scope,cancelled=cancel)
                repo._check_cancel(cancel)
                blob=encode(rows,password,self._backup_backend,qa=self._allow_experimental_capture)
                repo._check_cancel(cancel)
                self._file_writer(uri,blob,cancelled=cancel)
                repo._check_cancel(cancel)
                return {"count":len(rows),"size":len(blob)}
            blob=self._file_reader(uri,cancelled=cancel)
            repo._check_cancel(cancel)
            rows=decode(blob,password,self._backup_backend,qa=self._allow_experimental_capture)
            repo._check_cancel(cancel)
            if self._allow_experimental_capture and any(not isinstance(row,dict) or not isinstance(row.get("text"),str) or not row["text"].startswith("REWIND_QA_") or (row.get("account"),row.get("dialog")) not in self._qa_pairs for row in rows):
                raise OperationError("qa_test_messages_only")
            if cancel():
                raise QueryCancelled("cancelled")
            return repo.import_rows(rows,scope,policy,cancelled=cancel)
        raise OperationError("unsupported_operation")
