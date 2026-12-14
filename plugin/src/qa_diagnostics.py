"""Manual QA only: bounded, allowlisted telemetry. Never accepts journal data."""
import json
import hashlib
import re
import threading
import time
import statistics
import sys
from collections import deque


COUNTERS = frozenset((
    "candidate_detected", "publication_confirmed", "candidate_submitted", "candidate_rejected", "marker_verified",
    "rejected_policy", "rejected_metadata", "rejected_shape", "rejected_marker",
    "rejected_publication", "rejected_expired", "rejected_cancelled", "rejected_submit",
    "rejected_proof", "rejected_ticket", "verifier_queue_full", "queue_full",
    "saved", "duplicate", "excluded", "capacity", "storage_error", "operation_error",
    "hook_exception", "verifier_exception", "binding_exception", "detach_failed",
    "binding_preflight_exception",
    "hook_scope_registered", "hook_formatter_registered", "hook_holder_registered",
    "hook_post_registered", "hook_scope_failed", "hook_formatter_failed",
    "hook_holder_failed", "hook_post_failed", "binding_incompatible", "ui_error",
    "hook_scope_before", "hook_scope_after", "hook_formatter_before", "hook_formatter_after",
    "hook_holder_before", "hook_holder_after", "hook_post_before", "hook_post_after",
    "binding_started", "binding_stopped", "scope_exit_exception",
    "verification_queued", "verification_started", "active_not_found", "active_invalid",
    "active_time_mismatch", "active_identity_mismatch", "active_match", "active_clock_rollback",
    "recording_stop_requested", "recording_stop_committed",
    "startup_import_error", "startup_controller_error", "report_snapshot_error", "report_copy_error",
))
METRICS = frozenset(("hook_callback_ms", "verification_ms", "active_query_ms", "storage_open_ms",
                     "save_ms", "query_ms", "state_ms", "stats_ms", "backup_export_ms",
                     "backup_import_ms", "query_request_to_widgets_ms"))
STATES = {
    "initialization": {"starting", "loaded", "failed", "unloaded"},
    "drawer": {"unknown", "registered", "failed"},
    "keystore": {"unknown", "self_test_passed", "not_confirmed"},
    "storage": {"starting", "not_started", "ready", "unavailable", "closed"},
    "capture": {"stopped", "blocked_capture_binding", "blocked_capture_detach",
                "blocked_capture_worker", "experimental_capture_binding", "verified",
                "manual_environment_blocked", "manual_account_blocked", "manual_unbound"},
    "account_scope": {"unknown", "unbound", "test_only", "blocked"},
    "recording": {"unknown", "off", "on"},
}

# Only fixed vocabulary is serialized. No arbitrary exception messages,
# arguments, Java stack traces, filenames, account data or widget text.
UI_STAGES = frozenset(("request", "callback", "render", "shell", "actionbar", "tabs",
    "insets", "history", "stats", "settings", "search", "favorites", "recovery",
    "action", "lifecycle", "watch", "refresh", "auth", "manager", "confirmation",
    "diagnostics"))
UI_STATUSES = frozenset(("started", "ok", "failed", "skipped"))
INSET_STATUSES = frozenset(("unknown", "started", "applied", "unavailable", "failed"))
UI_EXCEPTION_TYPES = frozenset(("TypeError", "AttributeError", "RuntimeError", "ValueError",
    "ImportError", "ModuleNotFoundError", "KeyError", "IndexError", "OverflowError",
    "OSError", "AssertionError", "JavaException", "PyException", "IllegalArgumentException",
    "IllegalStateException", "NullPointerException", "NoSuchMethodError", "NoSuchMethodException",
    "ClassNotFoundException", "ClassCastException", "SecurityException", "UnsupportedOperationException"))
UI_SOURCE_FUNCTIONS = {
    "rewind_ui": frozenset(("__init__", "tr", "dp", "color", "label", "column", "row", "say",
        "rounded", "surface", "heading", "emphasize", "chip", "chip_strip", "setting_row",
        "row_divider", "safe_click", "guarded_action", "invoke", "button", "text", "field",
        "request", "_request", "result", "error", "ui_failure", "_ui_recovery_page", "retry", "copy_diagnostics",
        "_discard_external_requests", "reset_private", "background", "createView", "onResume",
        "onPause", "onFragmentDestroy", "_resume_visible_ui", "onThemeColorsChanged", "onBackPressed", "go_back",
        "_layout_back", "_layout_actionbar", "_layout_apply_insets", "onInsets", "_layout_tab_width",
        "_layout_tabs", "_layout_tabs_impl", "_layout_apply_insets_impl", "_layout_shell", "_layout_stage",
        "advance", "restore_scroll", "choose", "reveal", "_layout_loading", "_layout_state_error", "shell",
        "select_tab", "refresh", "_refresh", "watch_account", "check", "render", "wrapped",
        "capture_notice", "set_consent", "set_recording", "consent_panel", "decline", "history",
        "action_with_search", "search_icon", "sync_search", "observe_search", "current", "tick",
        "valid", "query_history", "rendered", "failed", "selection_bar", "change_filter", "render_rows",
        "page", "toggle", "select_or_open", "mass", "changed", "_dismiss_confirmation", "_finish_confirmation",
        "confirm", "finish", "cancel", "details", "detail_action", "open_chat", "opened", "copy_row",
        "exclude", "filter_page", "apply_filter", "set_scope", "clear_filters", "date_fields",
        "date_range_controls", "read", "apply", "apply_dates", "statistics", "stats_presets",
        "stats_period_controls", "custom_range", "stats_range", "daily_series", "bar_chart",
        "distribution", "stat_tile", "render_stats", "source_filter", "patch", "switch", "change",
        "onCheckedChanged", "settings_section", "settings_choices", "account_display", "settings",
        "account_label", "qa_diagnostics_link", "qa_diagnostics_page", "copy", "members", "exclusions",
        "add", "reset_settings", "clear_page", "before", "clear_action", "preview", "_action_context",
        "_activity_code", "authenticate", "pick", "onActivityResultFragment", "_activity_result", "auth_result", "completed", "password_page",
        "cancel_backup")),
    "rewind_controller": frozenset(("_deliver", "guarded", "_refresh_accounts")),
    "main": frozenset(("open_screen", "launch", "copy_qa_report", "on_plugin_load", "on_plugin_unload", "close")),
}


def _safe_ui_exception(exc):
    result = {"exception": "unknown", "source": "unknown", "function": "unknown", "line": None}
    if not isinstance(exc, BaseException):
        return result
    name = type(exc).__name__
    # Chaquopy can expose a Java exception class by its qualified name.
    # Retain only a member of the fixed short-name vocabulary.
    if name.startswith(("java.lang.", "java.io.", "java.util.", "com.chaquo.python.")):
        name = name.rsplit(".",1)[-1]
    if name in UI_EXCEPTION_TYPES:
        result["exception"] = name
    tb = BaseException.__traceback__.__get__(exc, type(exc))
    # Select the deepest known project frame, not arbitrary external frames.
    # Match the actual loaded module globals (Elyx may use virtual filenames);
    # only fixed source/function names and bounded source lines are emitted.
    for _ in range(64):
        if tb is None:
            break
        frame = tb.tb_frame
        code = frame.f_code
        for source, functions in UI_SOURCE_FUNCTIONS.items():
            module = sys.modules.get(__package__ + "." + source)
            if (module is not None and frame.f_globals is module.__dict__
                    and code.co_name in functions and 0 < tb.tb_lineno <= 10000):
                result.update(source=source, function=code.co_name, line=tb.tb_lineno)
        tb = tb.tb_next
    return result


def version(value):
    return value if type(value) is str and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){0,4}", value) else "unknown"


def _context():
    # Keep the fallback independent of journal, crypto and SQLite imports.
    from org.telegram.messenger import ApplicationLoader
    context = ApplicationLoader.applicationContext
    if context is None:
        raise RuntimeError("context_unavailable")
    return context


def copy_report(content):
    """Explicit UI action, independent of all journal dependencies."""
    from android.content import Context, ClipData
    from android.os import PersistableBundle
    clip = ClipData.newPlainText("Rewind QA", content)
    extras = PersistableBundle()
    extras.putBoolean("android.content.extra.IS_SENSITIVE", True)
    clip.getDescription().setExtras(extras)
    _context().getSystemService(Context.CLIPBOARD_SERVICE).setPrimaryClip(clip)


def show_notice(message):
    from android.widget import Toast
    Toast.makeText(_context(),message,Toast.LENGTH_LONG).show()


def runtime_environment():
    """Observe runtime values, not the build target; no device identifiers."""
    result = {"client": "unknown", "client_code": 0, "sdk": "unknown",
              "android": "unknown", "api": 0, "abi": "unknown", "process_64bit": False,
              "package_match": False, "machine_arm64": False, "signer_match": False}
    try:
        context = _context()
        package = str(context.getPackageName())
        result["package_match"] = package == "com.exteragram.messenger"
        info = context.getPackageManager().getPackageInfo(package, 0x08000000)
        result["client"] = version(str(info.versionName))
        code = int(info.getLongVersionCode())
        result["client_code"] = code if 0 < code < 2**31 else 0
        signatures = info.signingInfo.getApkContentsSigners()
        if len(signatures) == 1:
            cert = bytes(int(v) & 255 for v in signatures[0].toByteArray())
            result["signer_match"] = hashlib.sha256(cert).hexdigest() == "f1a56d605801a6a73d7270f7ce5a9b126e6669955d2536011dfb20f5f15bf754"
    except Exception:
        pass
    try:
        from _sdk_version import __version__
        result["sdk"] = version(__version__)
    except Exception:
        pass
    try:
        import os
        from android.os import Build, Process
        result["android"] = version(str(Build.VERSION.RELEASE))
        api = int(Build.VERSION.SDK_INT)
        result["api"] = api if 0 < api < 1000 else 0
        abi = str(Build.SUPPORTED_ABIS[0])
        result["abi"] = abi if abi in ("arm64-v8a", "armeabi-v7a", "x86_64", "x86") else "unknown"
        result["process_64bit"] = bool(Process.is64Bit())
        result["machine_arm64"] = os.uname().machine in ("aarch64", "arm64")
    except Exception:
        pass
    return result


def compatible_environment(env):
    return (env["package_match"] is True and env["signer_match"] is True and env["client"] == "13.2.2" and
            env["client_code"] == 73039 and env["sdk"] == "1.4.6.5" and env["api"] >= 30 and
            env["abi"] == "arm64-v8a" and env["process_64bit"] is True and env["machine_arm64"] is True)


class Diagnostics:
    def __init__(self, environment, pair_count):
        # The producer is runtime_environment; sanitize again at the boundary.
        self._env = {k: version(environment.get(k)) for k in ("client", "sdk", "android")}
        for k, limit in (("api", 1000), ("client_code", 2**31)):
            value = environment.get(k)
            self._env[k] = value if type(value) is int and 0 < value < limit else 0
        abi = environment.get("abi")
        self._env["abi"] = abi if abi in ("arm64-v8a", "armeabi-v7a", "x86_64", "x86") else "unknown"
        for k in ("package_match", "signer_match", "process_64bit", "machine_arm64"):
            self._env[k] = environment.get(k) is True
        self._pairs = pair_count if type(pair_count) is int and 0 <= pair_count <= 8 else 0
        self._lock = threading.RLock()
        self._counts = dict.fromkeys(COUNTERS, 0)
        self._states = dict(initialization="starting", drawer="unknown", keystore="unknown",
                            storage="starting", capture="stopped", account_scope="unknown", recording="unknown")
        self._samples = {k: deque(maxlen=128) for k in METRICS}
        self._ui_stages = dict.fromkeys(UI_STAGES, "unknown")
        self._ui_events = deque(maxlen=32)
        self._ui_failures = deque(maxlen=16)
        self._ui_inset = {"status": "unknown", "top": None, "bottom": None}
        self._started = time.monotonic()

    def count(self, code):
        if type(code) is str and code in COUNTERS:
            with self._lock:
                self._counts[code] = min(2**31-1, self._counts[code]+1)

    def state(self, key, value):
        if type(key) is str and type(value) is str and value in STATES.get(key, ()):
            with self._lock:
                self._states[key] = value

    def measure(self, key, milliseconds):
        if (type(key) is str and key in METRICS and type(milliseconds) in (int, float)
                and 0 <= milliseconds <= 600000):
            with self._lock:
                self._samples[key].append(round(milliseconds, 3))

    def ui_stage(self, stage, status="started", exc=None, *, terminal=False):
        if (type(stage) is not str or stage not in UI_STAGES or
                type(status) is not str or status not in UI_STATUSES):
            return
        with self._lock:
            self._ui_stages[stage] = status
            self._ui_events.append({"stage": stage, "status": status})
            if status == "failed" or (status == "skipped" and isinstance(exc, BaseException)):
                self._ui_failures.append(dict(stage=stage, terminal=terminal is True,
                                              **_safe_ui_exception(exc)))
            if terminal is True and status == "failed":
                self.count("ui_error")

    def ui_failure(self, stage, exc=None):
        self.ui_stage(stage, "failed", exc, terminal=True)

    def ui_insets(self, status, top=None, bottom=None):
        if type(status) is not str or status not in INSET_STATUSES:
            return
        def dimension(value):
            return value if type(value) is int and 0 <= value <= 4096 else None
        with self._lock:
            self._ui_inset = {"status": status, "top": dimension(top), "bottom": dimension(bottom)}

    def report(self):
        with self._lock:
            performance = {}
            for name, samples in self._samples.items():
                values = sorted(samples)
                performance[name] = ({"samples": len(values), "median_ms": statistics.median(values), "p95_ms": values[(95*len(values)+99)//100-1],
                                      "max_ms": values[-1]} if values else {"samples": 0})
            return json.dumps({"schema": 1, "build": "Rewind 1.0.0 manual QA r6", "release": False,
                "target": {"client": "13.2.2", "sdk": "1.4.6.5", "min_api": 30},
                "runtime": self._env, "environment_matches": compatible_environment(self._env),
                "configured_pair_count": self._pairs, "states": self._states,
                "uptime_seconds": min(2**31-1, max(0,int(time.monotonic()-self._started))),
                "counters": self._counts, "performance_last_128": performance,
                "ui": {"stages": self._ui_stages, "events": list(self._ui_events),
                       "failures": list(self._ui_failures), "insets": self._ui_inset},
                "evidence": "session_aggregates_not_acceptance_proof"}, sort_keys=True, indent=2)
