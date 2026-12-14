"""Explicit, isolated synthetic route and journal checks. Never open the product journal.

The only platform boundary is JCA AES-GCM with disposable in-memory keys.
The installed route module contains only the pure state machine and classifier.
This tests neither native notification routing nor publication/Keystore.
"""
import hmac
import json
import secrets
from dataclasses import replace
from types import SimpleNamespace

from .rewind_backup import AndroidBackupCrypto
from .rewind_core import Policy, QueryCancelled, Repository, Snapshot
from .route_qa import RouteProbe, AndroidRouteBoundary


CHECKS = (
    "route_consent", "route_allowed", "route_foreign_dialog",
    "route_foreign_account", "route_unsupported", "route_stop",
    "route_inflight_discard", "route_scope_changed", "route_metadata_error", "route_cleanup",
    "crypto_roundtrip", "crypto_tamper", "memory_only",
    "allowed_policy", "foreign_account", "excluded_dialog",
    "category_rejected", "consent_required", "duplicate",
    "read_scope", "ciphertext", "cancel_rollback", "favorite",
    "delete", "cleanup",
)


class _EphemeralCrypto:
    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._mac = secrets.token_bytes(32)
        self._backend = AndroidBackupCrypto()

    def seal(self, data, aad):
        nonce = secrets.token_bytes(12)
        return nonce + self._backend.encrypt(self._key, nonce, data, aad)

    def open(self, blob, aad):
        return self._backend.decrypt(self._key, blob[:12], blob[12:], aad)

    def token(self, data):
        return hmac.digest(self._mac, data, "sha256")


def _require(condition):
    # Remains active under Python -O; no arbitrary exception detail is exported.
    if not condition:
        raise ValueError("selftest_failed")


class _Field:
    """Strict synthetic reflection model. Missing fields are deliberate tripwires."""
    def __init__(self, name, accessor, kind):
        self.name, self.accessor, self.kind = name, accessor, kind

    def _read(self, holder, accessor):
        _require(accessor == self.accessor)
        value = holder[self.name]
        _require(type(value) is self.kind)
        return value

    def get(self, holder):
        return self._read(holder, "get")

    def getInt(self, holder):
        return self._read(holder, "int")

    def getLong(self, holder):
        return self._read(holder, "long")

    def getBoolean(self, holder):
        return self._read(holder, "boolean")


class _FixtureBoundary:
    """No Android objects or hooks. Exercise the exact route classifier with fixtures."""
    classify = AndroidRouteBoundary.classify

    def __init__(self):
        self.scope = (0, 101)
        self.callback = self.handle = None
        self._fields = {
            "this$0": _Field("this$0", "get", dict),
            "currentAccount": _Field("currentAccount", "int", int),
            "dialogId": _Field("dialogId", "long", int),
            "topicId": _Field("topicId", "long", int),
            "story": _Field("story", "boolean", bool),
        }

    def prepare(self):
        return True

    def receiver(self):
        return self.scope

    def install(self, callback):
        _require(self.handle is None)
        self.callback, self.handle = callback, object()
        return self.handle

    def remove(self, handle):
        _require(handle is self.handle)
        self.handle = None
        return True


def _run_routes(checks):
    current = "route_consent"
    boundary = _FixtureBoundary()
    probe = RouteProbe(boundary, lambda *_: None, clock=lambda: 0.0)
    def report():
        return json.loads(probe.report())
    def observe(holder):
        boundary.callback(SimpleNamespace(thisObject=holder))
    allowed = {"this$0": {"currentAccount": 0}, "dialogId": 202,
               "story": False, "topicId": 0}
    try:
        _require(not probe.start("202", confirmed=False) and boundary.callback is None)
        _require(probe.start("202", confirmed=True))
        checks[current] = "pass"

        current = "route_allowed"
        observe(allowed)
        _require(report()["counters"]["allowed_route"] == 1)
        checks[current] = "pass"

        current = "route_foreign_dialog"
        # No story/topic in rejected fixture: touching either would be an error.
        observe({"this$0": {"currentAccount": 0}, "dialogId": 303})
        _require(report()["counters"]["foreign_dialog"] == 1)
        checks[current] = "pass"

        current = "route_foreign_account"
        # Even dialogId is absent. Account rejection must precede dialog access.
        observe({"this$0": {"currentAccount": 1}})
        _require(report()["counters"]["foreign_account"] == 1)
        checks[current] = "pass"

        current = "route_unsupported"
        observe(dict(allowed, topicId=8))
        observe({"this$0": {"currentAccount": 0}, "dialogId": 202, "story": True})
        counts = report()["counters"]
        _require(counts["unsupported_route"] == 2 and counts["observed"] == 5
                 and counts["metadata_error"] == counts["scope_changed"] == 0)
        checks[current] = "pass"

        current = "route_stop"
        stale = boundary.callback
        probe.stop()
        stopped = report()
        stale(object())
        _require(report() == stopped and stopped["state"] == "stopped"
                 and stopped["hook_state"] == "not_installed"
                 and not stopped["draining"] and boundary.handle is None)
        checks[current] = "pass"

        current = "route_inflight_discard"
        _require(probe.start("202", confirmed=True))
        original = boundary.classify
        def delayed(param, pair):
            outcome = original(param, pair)
            probe.stop()
            return outcome
        boundary.classify = delayed
        observe(allowed)
        boundary.classify = original
        _require(report()["counters"]["observed"] == 0
                 and report()["state"] == "stopped" and not report()["draining"])
        checks[current] = "pass"

        current = "route_scope_changed"
        _require(probe.start("202", confirmed=True))
        boundary.scope = (0, 102)
        boundary.callback(object())
        _require(report()["state"] == "scope_changed"
                 and report()["counters"]["scope_changed"] == 1)
        probe.stop()
        boundary.scope = (0, 101)
        checks[current] = "pass"

        current = "route_metadata_error"
        _require(probe.start("202", confirmed=True))
        boundary.callback(object())
        _require(report()["state"] == "failed"
                 and report()["counters"]["metadata_error"] == 1)
        checks[current] = "pass"
    except Exception:
        checks[current] = "fail"
    finally:
        try:
            probe.close()
            _require(boundary.handle is None and report()["hook_state"] == "not_installed")
        except Exception:
            checks["route_cleanup"] = "fail"
        else:
            checks["route_cleanup"] = "pass"


def run_selftest():
    """Run fixed fixtures, once per call, without accepting any caller data.

    All journal operations are on a fresh :memory: database; no files, product
    accounts, controller, KeyStore aliases or live event sources are consulted.
    A failed prerequisite leaves later checks explicitly not_run.
    """
    checks = dict.fromkeys(CHECKS, "not_run")
    try:
        _run_routes(checks)
    except Exception:
        checks["route_consent"] = "fail"
    current = "crypto_roundtrip"
    repo = None
    try:
        crypto = _EphemeralCrypto()
        marker = b"REWIND_QA_SELFTEST"
        aad = b"synthetic-only"
        blob = crypto.seal(marker, aad)
        _require(len(blob) == 12 + len(marker) + 16)
        _require(crypto.open(blob, aad) == marker)
        checks[current] = "pass"

        current = "crypto_tamper"
        try:
            crypto.open(blob[:-1] + bytes([blob[-1] ^ 1]), aad)
        except Exception:
            pass
        else:
            raise ValueError("tamper_accepted")
        # A broken backend that now rejects everything is not a pass.
        _require(crypto.open(blob, aad) == marker)
        checks[current] = "pass"

        current = "memory_only"
        repo = Repository(":memory:", crypto)
        _require(all(not row[2] for row in repo.conn.execute("PRAGMA database_list")))
        _require(repo.conn.execute("PRAGMA temp_store").fetchone()[0] == 2)
        _require(repo.count() == 0)
        checks[current] = "pass"

        account = "synthetic-account"
        peer = "synthetic-allowed"
        denied = "synthetic-denied"
        scope = (account,)
        policy = Policy(consent=True, recording=True, accounts=frozenset(scope),
                        categories=frozenset({"personal"}), retention_days=None,
                        exclusions=frozenset({(account, denied)}), limit=5)
        snap = Snapshot(account=account, dialog=peer, message="test-one",
                        event="fixture", category="personal", kind="message",
                        title="Synthetic", sender="Synthetic", text=marker.decode("ascii"),
                        published_ms=1000, revision="1")

        current = "allowed_policy"
        _require(repo.add(snap, policy) == "saved" and repo.count() == 1)
        checks[current] = "pass"
        cases = (
            ("foreign_account", replace(snap, account="synthetic-other"), policy),
            ("excluded_dialog", replace(snap, dialog=denied), policy),
            ("category_rejected", replace(snap, category="group"), policy),
            ("consent_required", replace(snap, event="no-consent"), replace(policy, consent=False)),
        )
        for current, candidate, candidate_policy in cases:
            _require(repo.add(candidate, candidate_policy) == "excluded" and repo.count() == 1)
            checks[current] = "pass"

        current = "duplicate"
        _require(repo.add(snap, policy) == "duplicate" and repo.count() == 1)
        checks[current] = "pass"

        current = "read_scope"
        rows, total = repo.query(scope, search=marker.decode("ascii").lower())
        _require(total == len(rows) == 1 and rows[0]["text"] == snap.text)
        row_id = rows[0]["id"]
        _require(repo.get(row_id, scope)["text"] == snap.text)
        _require(repo.get(row_id, ("synthetic-other",)) is None)
        _require(repo.query(("synthetic-other",))[1] == 0)
        checks[current] = "pass"

        current = "ciphertext"
        payload = repo.conn.execute("SELECT payload FROM notifications").fetchone()[0]
        _require(type(payload) is bytes and marker not in payload)
        checks[current] = "pass"

        current = "cancel_rollback"
        calls = 0
        def cancelled():
            nonlocal calls
            calls += 1
            return calls >= 2
        try:
            repo.add(replace(snap, event="cancelled"), policy, cancelled=cancelled)
        except QueryCancelled:
            pass
        else:
            raise ValueError("cancel_not_observed")
        _require(calls >= 2 and repo.count() == 1)
        _require(repo.get(row_id, scope)["text"] == snap.text)
        checks[current] = "pass"

        current = "favorite"
        _require(repo.set_favorite([row_id], True, scope) == 1)
        _require(repo.get(row_id, scope)["favorite"] is True)
        _require(repo.query(scope, favorite=True)[1] == 1)
        checks[current] = "pass"

        current = "delete"
        _require(repo.delete([row_id], scope) == 1 and repo.count() == 0)
        checks[current] = "pass"
    except Exception:
        checks[current] = "fail"
    finally:
        if repo is not None:
            try:
                repo.close()
                _require(repo.conn is None)
            except Exception:
                checks["cleanup"] = "fail"
            else:
                checks["cleanup"] = "pass"
    return {
        "schema": 1,
        "evidence": "synthetic_route_policy_repository_not_native_capture",
        "live_capture": False,
        "result": "pass" if all(v == "pass" for v in checks.values()) else "fail",
        "checks": checks,
    }
