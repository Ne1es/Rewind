"""Android adapters; no notification access or network operations."""
import re

from .android_security import app_context
from .rewind_core import QueryCancelled


def __getattr__(name):
    # Preserve the historical QA module's public exception identity without
    # importing the backup implementation into the product bundle.
    if name=="BackupError":
        from .rewind_backup import BackupError
        return BackupError
    raise AttributeError(name)


_DIAGNOSTIC_CAPTURE_STATES=frozenset((
    "stopped","blocked_capture_binding","blocked_capture_detach",
    "blocked_capture_worker","experimental_capture_binding","verified",
    "active_capture_ready","active_capture_running","active_capture_retry",
    "active_query_retry","storage_full","storage_recovery_error",
    "manual_environment_blocked","manual_account_blocked","manual_unbound",
))
_DIAGNOSTIC_COUNTERS=frozenset(("saved","duplicate","excluded","capacity",
                                "queue_full","verifier_queue_full","errors",
                                "active_query_ok","active_query_error","active_item_error","active_inventory_full",
                                "active_start_error","active_hook_unavailable","detach_failed",
                                "storage_full","storage_recovery_error","storage_recovered","storage_error",
                                "drawer_native_inserted","drawer_native_error","drawer_native_binding_error"))


def _diagnostic_version(value):
    return value if type(value) is str and re.fullmatch(
        r"[0-9]{1,6}(?:\.[0-9]{1,6}){0,4}",value) else "unknown"


def _diagnostic_int(value,maximum):
    return value if type(value) is int and 0<=value<=maximum else None


def product_diagnostics(state):
    """Local product-state snapshot, not an assertion of hook compatibility.

    The ordinary archive deliberately excludes the manual QA collector.
    Never serialize the entire state or exception/identifier values.
    """
    client=sdk="unknown"
    try:
        context=app_context()
        package=str(context.getPackageName())
        if package=="com.exteragram.messenger":
            info=context.getPackageManager().getPackageInfo(package,0)
            client=_diagnostic_version(str(info.versionName))
    except Exception:
        pass
    try:
        from _sdk_version import __version__
        sdk=_diagnostic_version(__version__)
    except Exception:
        pass
    capture=state.get("capture_status")
    if type(capture) is not str or capture not in _DIAGNOSTIC_CAPTURE_STATES:
        capture="unknown"
    policy=state.get("policy")
    recording=policy.get("recording") if type(policy) is dict else None
    if type(recording) is not bool:
        recording="unknown"
    elif recording and (state.get("capture_available") is False or
                         capture.startswith("blocked_") or capture in (
                             "stopped","manual_environment_blocked","manual_account_blocked","manual_unbound",
                             "active_capture_ready","active_capture_retry","active_query_retry",
                             "storage_full","storage_recovery_error")):
        recording=False
    elif recording and (state.get("capture_available") is not True or capture=="unknown"):
        recording="unknown"
    counts=state.get("diagnostics")
    counters={}
    if type(counts) is dict:
        for key in sorted(_DIAGNOSTIC_COUNTERS):
            number=_diagnostic_int(counts.get(key),2**63-1)
            if number is not None:
                counters[key]=number
    return {"version":"1.0.0","target_sdk":"1.4.6.5","target_client":"13.2.2",
            "client":client,"sdk":sdk,"capture":capture,"recording":recording,
            "records":_diagnostic_int(state.get("count"),100000),
            "bytes":_diagnostic_int(state.get("size_bytes"),2**63-1),
            "last_saved_ms":_diagnostic_int(state.get("last_saved_ms"),253402300799999),
            "counters":counters}


def accounts():
    from org.telegram.messenger import UserConfig
    active = None
    result = []
    selected = int(UserConfig.selectedAccount)
    count = int(UserConfig.MAX_ACCOUNT_COUNT)
    # A partial or invalid enumeration is not proof of logout. In particular,
    # it must never authorize destructive local cleanup of inactive accounts.
    if not 1 <= count <= 64 or not 0 <= selected < count:
        raise RuntimeError("account_enumeration_unavailable")
    for slot in range(count):
        cfg = UserConfig.getInstance(slot)
        if cfg.isClientActivated():
            uid = int(cfg.getClientUserId())
            if not 0 < uid < 2**63 or not cfg.isClientActivated():
                raise RuntimeError("account_enumeration_unavailable")
            identity = str(uid)
            if identity in result:
                raise RuntimeError("account_enumeration_unavailable")
            result.append(identity)
            if slot == selected:
                active = identity
    if int(UserConfig.MAX_ACCOUNT_COUNT)!=count or int(UserConfig.selectedAccount)!=selected:
        raise RuntimeError("account_enumeration_changed")
    if not result:
        # Confirm a complete empty enumeration before exposing the logout
        # cleanup option. This remains a sampled observation, not a host lock.
        if any(UserConfig.getInstance(slot).isClientActivated() for slot in range(count)):
            raise RuntimeError("account_enumeration_changed")
        if int(UserConfig.MAX_ACCOUNT_COUNT)!=count or int(UserConfig.selectedAccount)!=selected:
            raise RuntimeError("account_enumeration_changed")
    return active, tuple(result)


def locale():
    from org.telegram.messenger import LocaleController
    return str(LocaleController.getInstance().getCurrentLocale().getLanguage())


def _check_cancel(cancelled):
    if cancelled is not None and cancelled():
        raise QueryCancelled("cancelled")


def read_uri(value, *, cancelled=None):
    from .rewind_backup import MAX_BACKUP, BackupError
    from android.net import Uri
    from java import jarray,jbyte
    _check_cancel(cancelled)
    stream = app_context().getContentResolver().openInputStream(Uri.parse(value))
    if stream is None:
        raise BackupError("file_unavailable")
    try:
        buf = jarray(jbyte)(65536)
        data = bytearray()
        while True:
            _check_cancel(cancelled)
            n = int(stream.read(buf))
            _check_cancel(cancelled)
            if n < 0:
                break
            if n == 0:
                raise BackupError("file_read")
            if len(data)+n > MAX_BACKUP:
                raise BackupError("backup_size")
            data.extend(bytes(buf)[:n])
        return bytes(data)
    finally:
        stream.close()


def write_uri(value,data, *, cancelled=None):
    from .rewind_backup import BackupError
    from android.net import Uri
    from java import jarray,jbyte
    _check_cancel(cancelled)
    stream = app_context().getContentResolver().openOutputStream(Uri.parse(value),"wt")
    if stream is None:
        raise BackupError("file_unavailable")
    try:
        for offset in range(0,len(data),65536):
            _check_cancel(cancelled)
            stream.write(jarray(jbyte)(data[offset:offset+65536]))
            _check_cancel(cancelled)
        stream.flush()
        _check_cancel(cancelled)
    finally:
        stream.close()


def copy_sensitive(text):
    from android.content import Context,ClipData
    from android.os import PersistableBundle
    clip = ClipData.newPlainText("Rewind",text)
    extras = PersistableBundle()
    extras.putBoolean("android.content.extra.IS_SENSITIVE",True)
    clip.getDescription().setExtras(extras)
    app_context().getSystemService(Context.CLIPBOARD_SERVICE).setPrimaryClip(clip)


def _decimal(value):
    # Stable identifiers are canonical decimal strings, not names or arbitrary
    # URL parameters. Bound length before conversion and reject Unicode digits.
    if type(value) is not str or not 1 <= len(value) <= 20:
        return None
    digits=value[1:] if value.startswith("-") else value
    if not digits or not digits.isascii() or not digits.isdecimal():
        return None
    number=int(value)
    return number if str(number)==value else None


def _message_id(row):
    mid=_decimal(row.get("message"))
    return mid if mid is not None and 0 < mid < 2**31-1 else None


def message_route_supported(row):
    """Eligibility, not an assertion that the original message still exists."""
    try:
        if row.get("category") not in ("personal","group","channel") or _message_id(row) is None:
            return False
        context=app_context()
        name=str(context.getPackageName())
        if name!="com.exteragram.messenger":
            return False
        info=context.getPackageManager().getPackageInfo(name,0)
        # Exact static evidence: exteraGram tag v13.2.2, APK code 73039.
        # Other builds retain explicit chat navigation, but not this route.
        return str(info.versionName)=="13.2.2" and int(info.versionCode)==73039
    except Exception:
        return False


def _active_slot(fragment,account,config):
    slot=int(config.selectedAccount)
    if not 0 <= slot < int(config.MAX_ACCOUNT_COUNT):
        return None
    current=config.getInstance(slot)
    if (not current.isClientActivated() or not account or
            str(int(current.getClientUserId()))!=account or
            int(fragment.getCurrentAccount())!=slot):
        return None
    return slot


def navigate(fragment, row, message=False):
    """Ask the native client to open a cached peer, optionally at a message ID.

    True means only that presentFragment accepted the request. No message lookup,
    content extraction, account switch, or implicit fallback is performed.
    """
    try:
        from android.os import Bundle
        from java.lang import Long
        from org.telegram.messenger import UserConfig, MessagesController, ChatObject, DialogObject
        from org.telegram.ui import ChatActivity
        category=row.get("category")
        account=row.get("account")
        peer=_decimal(row.get("dialog"))
        if category not in ("personal","group","channel") or not peer or abs(peer)>=2**63:
            return False
        if message and not message_route_supported(row):
            return False
        slot=_active_slot(fragment,account,UserConfig)
        if slot is None:
            return False
        mc = MessagesController.getInstance(slot)
        args = Bundle()
        if category=="personal" and DialogObject.isUserDialog(peer) and mc.getUser(Long(peer)) is not None:
            args.putLong("user_id",peer)
        elif category in ("group","channel") and DialogObject.isChatDialog(peer):
            chat=mc.getChat(Long(-peer))
            if chat is None:
                return False
            # Topic/monoforum, migrated and inaccessible peers need additional
            # context to identify the exact message. Offer chat separately.
            if message and (ChatObject.isForum(chat) or ChatObject.isMonoForum(chat)
                            or ChatObject.isNotInChat(chat) or chat.migrated_to is not None):
                return False
            args.putLong("chat_id",-peer)
        else:
            return False
        if message:
            args.putInt("message_id",_message_id(row))
        if not mc.checkCanOpenChat(args,fragment):
            return False
        if _active_slot(fragment,account,UserConfig)!=slot:
            return False
        target = ChatActivity(args)
        target.setCurrentAccount(slot)
        if _active_slot(fragment,account,UserConfig)!=slot:
            return False
        return bool(fragment.presentFragment(target))
    except Exception:
        return False
