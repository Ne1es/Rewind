"""Local encrypted journal. All repository calls belong to one worker thread."""
from __future__ import annotations

import json
import base64
import struct
import sqlite3
import time
import uuid
import heapq
import hashlib
import secrets
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from pathlib import Path

CATEGORIES = frozenset(("personal", "group", "channel", "bot", "service", "unknown"))
# Reserved journal namespace, not a Telegram account or dialog ID. Persisted
# using the existing authenticated string fields; no schema/key migration.
UNKNOWN_ACCOUNT = "rewind:unattributed"
UNKNOWN_SOURCE = "rewind:unknown-source"
ACTIVE_SCAN_SOURCE = "rewind:active-preflight"  # Ticket only; never persisted.
KINDS = frozenset(("message", "reply", "mention", "reaction", "photo", "video",
                   "video_note", "voice", "file", "incoming_call", "missed_call",
                   "reminder", "service", "unknown"))
SCHEMA_VERSION = 2
MAX_RECORDS = 100_000
DAY_MS = 86_400_000
MAX_EXPORT_BYTES = 32 * 1024 * 1024
SEARCH_FILTER_LIMIT = 20_000
SEARCH_FILTER_CHARS = 1024
SEARCH_FILTER_TTL = 120.0
SEARCH_FILTER_BUILD_BUDGET = 512
SEARCH_FILTER_TERMS = 16
AVATAR_MAX_ENCODED = 32768
AVATAR_MAX_BYTES = AVATAR_MAX_ENCODED * 3 // 4
AVATAR_AAD = b"rewind:avatar:1\0"
AVATAR_TOKEN = b"rewind:avatar-content:1\0"
_AVATAR_SCHEMA = frozenset((
    ("table","rewind_avatars"), ("table","rewind_avatar_links"),
    ("index","rewind_avatar_links_ref"), ("trigger","rewind_avatar_gc"),
    ("trigger","rewind_avatar_unlink"),
))


class QueryCancelled(RuntimeError):
    pass


class CategoryIndexMismatch(RuntimeError):
    """An optional index disagrees with an authenticated journal record."""


class HistoryChanged(RuntimeError):
    """The number of records differs from the explicit deletion preview."""


class StorageBusy(RuntimeError):
    """Only the exclusive writer lease is held by a previous loader."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _string(value, size, required=False):
    if type(value) is not str or (required and not value) or len(value) > size or (not value.isascii() and len(value.encode("utf-8")) > size):
        raise ValueError("invalid_field")


def _validate_png(image):
    if (len(image)<33 or len(image)>AVATAR_MAX_BYTES or image[:8]!=b"\x89PNG\r\n\x1a\n"
            or image[8:16]!=b"\x00\x00\x00\rIHDR"):
        raise ValueError("invalid_avatar")
    width,height=struct.unpack(">II",image[16:24])
    if not (1<=width<=64 and 1<=height<=64):
        raise ValueError("invalid_avatar")


def _validate_snapshot(account, dialog, message, event, category, kind, title,
                       sender, text, published_ms, revision, archived=False, avatar_png=""):
    """Shared strict validation for new and authenticated stored snapshots."""
    # Bulk validation avoids eight Python function calls for every
    # authenticated row while preserving type, required and UTF-8 limits.
    if (type(account) is not str or type(dialog) is not str or type(message) is not str
            or type(event) is not str or type(revision) is not str or type(title) is not str
            or type(sender) is not str or type(text) is not str
            or not account or not dialog or not event or not revision):
        raise ValueError("invalid_field")
    if (len(account)>256 or len(dialog)>256 or len(message)>256 or len(event)>256 or len(revision)>256
            or len(title)>4096 or len(sender)>4096 or len(text)>32768):
        raise ValueError("invalid_field")
    if (len(account.encode("utf-8"))>256 or len(dialog.encode("utf-8"))>256
            or len(message.encode("utf-8"))>256 or len(event.encode("utf-8"))>256
            or len(revision.encode("utf-8"))>256 or len(title.encode("utf-8"))>4096
            or len(sender.encode("utf-8"))>4096 or len(text.encode("utf-8"))>32768):
        raise ValueError("invalid_field")
    if category not in CATEGORIES or kind not in KINDS:
        raise ValueError("invalid_category")
    if type(published_ms) is not int or not 0 <= published_ms <= 253402300799999:
        raise ValueError("invalid_timestamp")
    if type(archived) is not bool:
        raise ValueError("invalid_archive_state")
    if type(avatar_png) is not str or len(avatar_png)>AVATAR_MAX_ENCODED or not avatar_png.isascii():
        raise ValueError("invalid_avatar")
    if avatar_png:
        try:
            _validate_png(base64.b64decode(avatar_png,validate=True))
        except (ValueError,TypeError) as exc:
            raise ValueError("invalid_avatar") from None


@dataclass(frozen=True, slots=True)
class Snapshot:
    account: str
    dialog: str
    message: str
    event: str
    category: str
    kind: str
    title: str
    sender: str
    text: str
    published_ms: int
    revision: str
    archived: bool = False
    avatar_png: str = ""

    def __post_init__(self):
        _validate_snapshot(self.account,self.dialog,self.message,self.event,
                           self.category,self.kind,self.title,self.sender,self.text,
                           self.published_ms,self.revision,self.archived,self.avatar_png)


@dataclass(frozen=True, slots=True)
class Policy:
    consent: bool = False
    recording: bool = False
    accounts: frozenset[str] = frozenset()
    categories: frozenset[str] = frozenset(("personal", "group", "channel", "unknown"))
    exclusions: frozenset[tuple[str, str]] = frozenset()
    retention_days: int | None = 30
    limit: int = 20_000
    protect_favorites: bool = True
    exclude_archived: bool = False

    def __post_init__(self):
        if not all(type(getattr(self, key)) is bool for key in ("consent","recording","protect_favorites","exclude_archived")):
            raise ValueError("invalid_policy")
        if type(self.limit) is not int or not 1 <= self.limit <= MAX_RECORDS:
            raise ValueError("invalid_limit")
        if self.retention_days is not None and (type(self.retention_days) is not int or not 1 <= self.retention_days <= 365):
            raise ValueError("invalid_retention")
        if not isinstance(self.accounts, frozenset) or len(self.accounts) > 64:
            raise ValueError("invalid_accounts")
        for account in self.accounts:
            _string(account, 256, True)
        if not isinstance(self.categories, frozenset) or not self.categories <= CATEGORIES:
            raise ValueError("invalid_categories")
        if not isinstance(self.exclusions, frozenset) or len(self.exclusions) > MAX_RECORDS:
            raise ValueError("invalid_exclusions")
        for item in self.exclusions:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ValueError("invalid_exclusion")
            for value in item:
                _string(value, 256, True)

    def allows(self, snapshot):
        return (isinstance(snapshot, Snapshot) and self.consent and self.recording
                and snapshot.account in self.accounts and snapshot.category in self.categories
                and (snapshot.account, snapshot.dialog) not in self.exclusions
                and not (self.exclude_archived and snapshot.archived))

    def to_dict(self):
        data = asdict(self)
        data.update(accounts=sorted(self.accounts), categories=sorted(self.categories),
                    exclusions=[list(x) for x in sorted(self.exclusions)])
        return data

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError("invalid_policy")
        data = dict(data)
        for key in ("accounts", "categories"):
            if key in data:
                if type(data[key]) is not list:
                    raise ValueError("invalid_policy")
                data[key] = frozenset(data[key])
        if "exclusions" in data:
            if type(data["exclusions"]) is not list or any(type(x) is not list or len(x) != 2 for x in data["exclusions"]):
                raise ValueError("invalid_exclusions")
            data["exclusions"] = frozenset(tuple(x) for x in data["exclusions"])
        return cls(**data)


@dataclass(frozen=True, slots=True)
class ProductPolicy:
    """Only user-facing product options; historical Policy remains QA-only.

    Unattributed published notifications stay eligible without inventing
    an account. No retention, eviction, consent flag or exclusion list.
    """
    recording: bool = False
    accounts: frozenset[str] = frozenset((UNKNOWN_ACCOUNT,))
    # Compatibility field for older callers/settings, not a product filter.
    categories: frozenset[str] = CATEGORIES

    def __post_init__(self):
        if type(self.recording) is not bool or not isinstance(self.accounts, frozenset) or len(self.accounts)>65:
            raise ValueError("invalid_policy")
        for account in self.accounts:
            _string(account,256,True)
        if UNKNOWN_ACCOUNT not in self.accounts or not isinstance(self.categories,frozenset) or not self.categories<=CATEGORIES:
            raise ValueError("invalid_policy")
        object.__setattr__(self,"categories",CATEGORIES)

    def allows(self,snapshot):
        return (isinstance(snapshot,Snapshot) and self.recording
                and snapshot.account in self.accounts)

    def to_dict(self):
        return dict(recording=self.recording,accounts=sorted(self.accounts),categories=sorted(self.categories))

    @classmethod
    def from_dict(cls,data):
        if not isinstance(data,dict):
            raise ValueError("invalid_policy")
        recording=data.get("recording",False)
        accounts=data.get("accounts",[UNKNOWN_ACCOUNT])
        categories=data.get("categories",sorted(CATEGORIES))
        if type(accounts) is not list or type(categories) is not list:
            raise ValueError("invalid_policy")
        # Old category preferences are no longer a product filter.
        # Keep accepting their serialized representation without rewriting
        # historical notifications.
        return cls(recording,frozenset(accounts)|{UNKNOWN_ACCOUNT},frozenset(categories))


_SNAPSHOT_FIELDS = frozenset(f.name for f in fields(Snapshot))
_RECORD_FIELDS = _SNAPSHOT_FIELDS | {"id", "viewed", "favorite"}


def validate_row(row):
    if not isinstance(row, dict) or not (_SNAPSHOT_FIELDS-{"avatar_png"}) <= row.keys() or not row.keys() <= _RECORD_FIELDS:
        raise ValueError("invalid_record")
    if type(row.get("viewed", False)) is not bool or type(row.get("favorite", False)) is not bool:
        raise ValueError("invalid_flags")
    if "id" in row:
        _string(row["id"], 128, True)
    return Snapshot(**{key: row[key] for key in _SNAPSHOT_FIELDS if key in row})


class _SearchFilter:
    """Temporary keyed negative filter, never a plaintext search index.

    Each entry contains only a ciphertext/AAD SHA-256 fingerprint,
    optional keyed trigram Bloom mask and proven negative term bits.
    Term identifiers are keyed digests, not search strings. A negative is usable only for the exact
    previously authenticated ciphertext; positives are always decrypted
    and checked normally. Unicode casefolding is identical to _matches.
    """
    def __init__(self):
        self.clear()

    def clear(self):
        self.entries = {}
        self.terms = {}
        self.density = {}
        self.key = None
        self.scope = None
        self.deadline = 0.0

    def prepare(self, accounts):
        now = time.monotonic()
        if self.scope != accounts or now >= self.deadline:
            self.clear()
            self.scope = accounts
            self.key = secrets.token_bytes(32)
            self.deadline = now + SEARCH_FILTER_TTL

    def term(self, folded):
        def identity(value):
            return (len(value),hashlib.blake2s(value.encode("utf-8"),key=self.key,
                                              person=b"rwquery").digest())
        key=identity(folded)
        if key not in self.terms:
            if len(self.terms)>=SEARCH_FILTER_TERMS:
                # Never reuse a bit while old negative proofs retain it.
                self.entries={k:(v[0],v[1],0) for k,v in self.entries.items() if v[1] is not None}
                self.terms.clear()
                self.density.clear()
            self.terms[key]=1<<len(self.terms)
        bit=self.terms[key]
        implied=bit
        for (length,digest),prefix_bit in self.terms.items():
            if length<len(folded) and identity(folded[:length])==(length,digest):
                implied|=prefix_bit
        return key,bit,implied

    def _gram_mask(self, gram, memo):
        # Process-local salted hash is only a memo key/prehash. Collisions
        # map to the same mask and therefore can only increase positives.
        # Neither the memo nor the filter retains the original characters.
        code = hash(gram)
        prior = memo.get(code)
        if prior is not None:
            return prior
        value = int.from_bytes(hashlib.blake2s(
            code.to_bytes(8,"little",signed=True), key=self.key, digest_size=4).digest(), "little")
        result = (1 << (value & 511)) | (1 << ((value >> 9) & 511))
        if len(memo) < 8192:
            memo[code] = result
        return result

    def mask(self, folded, memo):
        result = 0
        for i in range(len(folded)-2):
            result |= self._gram_mask(folded[i:i+3],memo)
        return result

    def _chunk_mask(self, folded, gram_memo, chunk_memo):
        # Reuse masks for repeated short overlapping blocks of text.
        # A 14-codepoint stride with 2-codepoint overlap covers every trigram.
        # Only keyed digests and masks live in the bounded per-query memo.
        result=0
        for offset in range(0,len(folded)-2,14):
            chunk=folded[offset:offset+16]
            digest=hashlib.blake2s(chunk.encode("utf-8"),key=self.key).digest()
            mask=chunk_memo.get(digest)
            if mask is None:
                mask=self.mask(chunk,gram_memo)
                if len(chunk_memo)<8192:
                    chunk_memo[digest]=mask
            result|=mask
        return result

    def remember(self, id_, fingerprint, data, memo, chunk_memo, *, prior, negative_bit, build_mask):
        if id_ not in self.entries and len(self.entries) >= SEARCH_FILTER_LIMIT:
            return False
        mask,bits=(prior[1],prior[2]) if prior is not None else (None,0)
        built=False
        if mask is None and build_mask:
            folded = tuple(data[key].casefold() for key in ("title","sender","text"))
            if sum(map(len,folded)) <= SEARCH_FILTER_CHARS:
                mask=0
                for value in folded:
                    mask |= self._chunk_mask(value,memo,chunk_memo)
                built=True
        bits|=negative_bit
        if mask is not None or bits:
            self.entries[id_] = (fingerprint,mask,bits)
        else:
            self.entries.pop(id_,None)
        return built


class Repository:
    def __init__(self, path, crypto):
        self.crypto = crypto
        self.path = Path(path)
        self.conn = sqlite3.connect(str(path), timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self._search_filter = _SearchFilter()
        self._product_index=False
        self._category_index_complete=False
        self._category_scan_rowid=0
        self._avatar_schema_ready=False
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA secure_delete=ON")
            self.conn.execute("PRAGMA temp_store=MEMORY")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self._migrate()
            # Existing encrypted data must remain readable. Do not repair by clearing.
            if self.conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0]:
                self.get_settings()
            sample = self.conn.execute("SELECT * FROM notifications LIMIT 1").fetchone()
            if sample:
                self._decode(sample,verify_tokens=True,materialize_avatar=False)
        except BaseException:
            self.conn.close()
            self.conn = None
            raise

    def _migrate(self):
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, SCHEMA_VERSION):
            raise ValueError("unsupported_schema")
        if version==SCHEMA_VERSION:
            objects=self._avatar_schema_objects()
            if objects==_AVATAR_SCHEMA:
                self._avatar_schema_ready=True
                return
            if objects:
                # The extension is transactional. A partial set cannot be
                # a legitimate pre-extension database.
                raise ValueError("avatar_schema_integrity")
            # Missing extension objects are legitimate only for pre-CAS
            # history. Authenticate the old rows before attempting DDL, so
            # deleting the entire extension cannot masquerade as migration.
            self.get_settings()
            for raw in self.conn.execute("SELECT * FROM notifications"):
                if "avatar_ref" in self._decode_payload(raw):
                    raise ValueError("avatar_schema_integrity")
            try:
                self.ensure_avatar_schema()
            except sqlite3.Error as exc:
                if (getattr(exc,"sqlite_errorcode",0) or 0)&255!=sqlite3.SQLITE_FULL:
                    raise
                # The DDL transaction has rolled back. Only an authenticated
                # pre-extension database may enter deferred mode; missing
                # tables must never silently downgrade ref-bearing history.
                if self._avatar_schema_objects():
                    raise ValueError("avatar_schema_integrity") from exc
            return
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if version == 0:
                if self.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone():
                    raise ValueError("unrecognized_schema")
                self.conn.execute("""CREATE TABLE notifications (
                    id TEXT PRIMARY KEY NOT NULL, account_token BLOB NOT NULL,
                    dedup BLOB UNIQUE NOT NULL, published_ms INTEGER NOT NULL,
                    payload BLOB NOT NULL, viewed INTEGER NOT NULL DEFAULT 0 CHECK(viewed IN (0,1)),
                    favorite INTEGER NOT NULL DEFAULT 0 CHECK(favorite IN (0,1)))""")
                self.conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id=1), payload BLOB NOT NULL)")
            if version in (0, 1):
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_notifications_account_time ON notifications(account_token,published_ms DESC,id DESC)")
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_notifications_time ON notifications(published_ms,id)")
                self.conn.execute("PRAGMA user_version=2")
            self._create_avatar_schema()
        self._avatar_schema_ready=True

    def _avatar_schema_objects(self):
        names=tuple(name for _,name in _AVATAR_SCHEMA)
        return frozenset(tuple(row) for row in self.conn.execute(
            "SELECT type,name FROM sqlite_master WHERE name IN (?,?,?,?,?)",names))

    @property
    def avatar_schema_ready(self):
        """Whether the complete extension is durably installed."""
        return self._avatar_schema_ready

    def ensure_avatar_schema(self):
        """Retry deferred extension in its own transaction before recovery."""
        if self._avatar_schema_ready:
            return
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self._create_avatar_schema()
        # A failed DDL commit must not publish readiness.
        self._avatar_schema_ready=True

    def _create_avatar_schema(self):
        # Additive extension: existing notification ciphertext and the
        # seven-column v2 journal schema are unchanged. Only new rows
        # with canonical PNGs use authenticated content references.
        self.conn.execute("""CREATE TABLE IF NOT EXISTS rewind_avatars (
                ref BLOB PRIMARY KEY NOT NULL CHECK(typeof(ref)='blob' AND length(ref)=32),
                payload BLOB NOT NULL)""")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS rewind_avatar_links (
                notification_id TEXT PRIMARY KEY NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
                avatar_ref BLOB NOT NULL REFERENCES rewind_avatars(ref))""")
        self.conn.execute("""CREATE INDEX IF NOT EXISTS rewind_avatar_links_ref
                ON rewind_avatar_links(avatar_ref)""")
        self.conn.execute("""CREATE TRIGGER IF NOT EXISTS rewind_avatar_gc
                AFTER DELETE ON rewind_avatar_links BEGIN
                DELETE FROM rewind_avatars WHERE ref=old.avatar_ref AND NOT EXISTS
                    (SELECT 1 FROM rewind_avatar_links WHERE avatar_ref=old.avatar_ref);
                END""")
        # Also clean links if a legacy connection has foreign keys off.
        self.conn.execute("""CREATE TRIGGER IF NOT EXISTS rewind_avatar_unlink
                AFTER DELETE ON notifications BEGIN
                DELETE FROM rewind_avatar_links WHERE notification_id=old.id;
                END""")

    def enable_product_index(self):
        """Add a derived index without rewriting old encrypted payloads.

        Only keyed equality tokens, row IDs and already indexed timestamps
        are stored. No plaintext categories or additional content on disk.
        Older rows remain queryable before their bounded idle backfill.
        """
        with self.conn:
            self.conn.execute("""CREATE TABLE IF NOT EXISTS rewind_category_index (
                notification_id TEXT PRIMARY KEY NOT NULL,
                token BLOB NOT NULL,
                sort_ms INTEGER NOT NULL)""")
            self.conn.execute("""CREATE INDEX IF NOT EXISTS rewind_category_time
                ON rewind_category_index(token,sort_ms DESC,notification_id DESC)""")
            self.conn.execute("""CREATE TRIGGER IF NOT EXISTS rewind_category_delete
                AFTER DELETE ON notifications BEGIN
                DELETE FROM rewind_category_index WHERE notification_id=old.id;
                END""")
        self._category_tokens={category:self._token(b"category",category) for category in CATEGORIES}
        # Repair only the disposable projection, never notification rows.
        # A partial previous backfill, stale timestamp or invalid token must
        # not make authenticated historical records disappear from filters.
        placeholders=",".join("?" for _ in self._category_tokens)
        with self.conn:
            self.conn.execute("DELETE FROM rewind_category_index WHERE token NOT IN ("+placeholders+
                ") OR NOT EXISTS (SELECT 1 FROM notifications n WHERE n.id=notification_id AND n.published_ms=sort_ms)",
                tuple(self._category_tokens.values()))
        self._product_index=True
        self._category_index_complete=False
        self._category_scan_rowid=0
        self.backfill_product_index(128)

    def backfill_product_index(self,limit=128, cancelled=None):
        if not self._product_index or self._category_index_complete:
            return
        rows=self.conn.execute("""SELECT n.*,n.rowid AS _index_rowid FROM notifications n
            WHERE n.rowid>? AND NOT EXISTS (SELECT 1 FROM rewind_category_index c
                WHERE c.notification_id=n.id) ORDER BY n.rowid LIMIT ?""",
                (self._category_scan_rowid,limit)).fetchall()
        with self.conn:
            for raw in rows:
                self._check_cancel(cancelled)
                row=self._decode(raw,verify_tokens=True,materialize_avatar=False)
                self.conn.execute("INSERT OR REPLACE INTO rewind_category_index VALUES (?,?,?)",
                    (row["id"],self._category_tokens[row["category"]],row["published_ms"]))
        if rows:
            self._category_scan_rowid=rows[-1]["_index_rowid"]
        self._category_index_complete=len(rows)<limit

    def _token(self, domain, value):
        token = self.crypto.token(domain + b"\0" + _json(value))
        if type(token) is not bytes or len(token) != 32:
            raise ValueError("crypto_token")
        return token

    def _account(self, account):
        _string(account, 256, True)
        return self._token(b"account", account)

    def _dedup(self, snap):
        return self._token(b"event", [snap.account, snap.dialog, snap.message, snap.event, snap.revision])

    @staticmethod
    def _aad(id_, account, dedup, timestamp):
        # Canonical generated IDs contain only ASCII alphanumerics. Preserve
        # byte-for-byte v1 AAD; legacy/noncanonical values use the old encoder.
        if type(id_) is str and id_.isascii() and id_.isalnum() and type(timestamp) is int:
            return f'rewind:record:1\0["{id_}","{account.hex()}","{dedup.hex()}",{timestamp}]'.encode("ascii")
        return b"rewind:record:1\0" + _json([id_, account.hex(), dedup.hex(), timestamp])

    def _decode_payload(self, row, aad=None):
        if aad is None:
            aad = self._aad(row["id"], row["account_token"], row["dedup"], row["published_ms"])
        raw = self.crypto.open(row["payload"], aad)
        # The journal has always written UTF-8 JSON via _json. Do not create
        # a frozen dataclass for every scanned row: validate the same fields
        # with the same signature, including missing/unknown keyword rejection.
        data = json.loads(raw.decode("utf-8"))
        ref=None
        if isinstance(data,dict) and "avatar_ref" in data:
            encoded=data.pop("avatar_ref")
            if ("avatar_png" in data or type(encoded) is not str or len(encoded)!=64
                    or any(char not in "0123456789abcdef" for char in encoded)):
                raise ValueError("avatar_integrity")
            ref=bytes.fromhex(encoded)
        _validate_snapshot(**data)
        if data["published_ms"] != row["published_ms"]:
            raise ValueError("record_integrity")
        if ref is not None:
            data["avatar_ref"]=ref
        return data

    def _avatar_token(self,image):
        ref=self.crypto.token(AVATAR_TOKEN+image)
        if type(ref) is not bytes or len(ref)!=32:
            raise ValueError("crypto_token")
        return ref

    def _store_avatar(self,image):
        if not self._avatar_schema_ready:
            # Lazy migration shares the insertion transaction. Do not mark
            # it ready until the caller commits (SQLITE_FULL/cancellation
            # can roll back both the schema and the new notification).
            if not self.conn.in_transaction:
                raise RuntimeError("avatar_schema_transaction_required")
            if self._avatar_schema_objects()!=_AVATAR_SCHEMA:
                self._create_avatar_schema()
        ref=self._avatar_token(image)
        previous=self.conn.execute("SELECT payload FROM rewind_avatars WHERE ref=?",(ref,)).fetchone()
        if previous is None:
            self.conn.execute("INSERT INTO rewind_avatars VALUES (?,?)",
                              (ref,self.crypto.seal(image,AVATAR_AAD+ref)))
        elif self.crypto.open(previous[0],AVATAR_AAD+ref)!=image:
            raise ValueError("avatar_integrity")
        return ref

    def _load_avatar(self,id_,ref,cache=None):
        # The link is a disposable lookup/GC projection, never authoritative:
        # the reference in the authenticated notification payload must match.
        link=self.conn.execute("SELECT avatar_ref FROM rewind_avatar_links WHERE notification_id=?",(id_,)).fetchone()
        if link is None or link[0]!=ref:
            raise ValueError("avatar_integrity")
        if cache is not None and ref in cache:
            return cache[ref]
        stored=self.conn.execute("SELECT payload FROM rewind_avatars WHERE ref=?",(ref,)).fetchone()
        if stored is None:
            raise ValueError("avatar_integrity")
        image=self.crypto.open(stored[0],AVATAR_AAD+ref)
        _validate_png(image)
        if self._avatar_token(image)!=ref:
            raise ValueError("avatar_integrity")
        encoded=base64.b64encode(image).decode("ascii")
        if cache is not None:
            cache[ref]=encoded
        return encoded

    def _decorate(self,data,row,*,materialize_avatar=True,avatar_cache=None):
        data.setdefault("archived", False)
        ref=data.pop("avatar_ref",None)
        if ref is not None and materialize_avatar:
            data["avatar_png"]=self._load_avatar(row["id"],ref,avatar_cache)
        data.setdefault("avatar_png","")
        data.update(id=row["id"],viewed=bool(row["viewed"]),favorite=bool(row["favorite"]))
        return data

    def _decode(self, row, verify_tokens=False, *, materialize_avatar=True, avatar_cache=None):
        data = self._decode_payload(row)
        # AAD authenticates all indexing metadata. Check the keyed indexing
        # identity at database open, avoiding two additional JCA calls per row.
        if verify_tokens and (self._account(data["account"]) != row["account_token"] or
                self._token(b"event",[data[key] for key in ("account","dialog","message","event","revision")]) != row["dedup"]):
            raise ValueError("record_integrity")
        return self._decorate(data,row,materialize_avatar=materialize_avatar,avatar_cache=avatar_cache)

    def _insert(self, snap, viewed=False, favorite=False):
        id_ = uuid.uuid4().hex
        account = self._account(snap.account)
        dedup = self._dedup(snap)
        data={key:getattr(snap,key) for key in _SNAPSHOT_FIELDS}
        ref=None
        if snap.avatar_png:
            image=base64.b64decode(snap.avatar_png,validate=True)
            # Preserve the exact old public value if a caller supplied a
            # valid but noncanonical base64 representation.
            if base64.b64encode(image).decode("ascii")==snap.avatar_png:
                ref=self._store_avatar(image)
                del data["avatar_png"]
                data["avatar_ref"]=ref.hex()
        payload = self.crypto.seal(_json(data), self._aad(id_, account, dedup, snap.published_ms))
        self.conn.execute("INSERT INTO notifications VALUES (?,?,?,?,?,?,?)",
                          (id_, account, dedup, snap.published_ms, payload, int(viewed), int(favorite)))
        if ref is not None:
            self.conn.execute("INSERT INTO rewind_avatar_links VALUES (?,?)",(id_,ref))
        if self._product_index:
            self.conn.execute("INSERT INTO rewind_category_index VALUES (?,?,?)",
                              (id_,self._category_tokens[snap.category],snap.published_ms))
        return ref is not None

    def _prune(self, policy, now_ms, reserve=0):
        if isinstance(policy,ProductPolicy):
            return True
        condition = " AND favorite=0" if policy.protect_favorites else ""
        if policy.retention_days is not None:
            deleted=self.conn.execute("DELETE FROM notifications WHERE published_ms < ?" + condition,
                              (now_ms - policy.retention_days * DAY_MS,)).rowcount
            if deleted:
                self.clear_search_filter()
        excess = self.count() + reserve - policy.limit
        if excess > 0:
            where = " WHERE favorite=0" if policy.protect_favorites else ""
            deleted=self.conn.execute("DELETE FROM notifications WHERE id IN (SELECT id FROM notifications" + where +
                              " ORDER BY published_ms,id LIMIT ?)", (excess,)).rowcount
            if deleted:
                self.clear_search_filter()
        return self.count() + reserve <= policy.limit

    def prune(self, policy, now_ms=None):
        with self.conn:
            return self._prune(policy, int(time.time()*1000) if now_ms is None else now_ms)

    def add(self, snapshot, policy, cancelled=None, *, commit_guard=None):
        if not policy.allows(snapshot):
            return "excluded"
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self._check_cancel(cancelled)
            if self.conn.execute("SELECT 1 FROM notifications WHERE dedup=?", (self._dedup(snapshot),)).fetchone():
                return "duplicate"
            if not isinstance(policy,ProductPolicy):
                now_ms = int(time.time()*1000)
                if policy.retention_days is not None and snapshot.published_ms < now_ms - policy.retention_days * DAY_MS:
                    return "excluded"
                if not self._prune(policy, now_ms, reserve=1):
                    self._check_cancel(cancelled)
                    self.conn.rollback()
                    return "capacity"
            has_avatar_ref=self._insert(snapshot)
            # Serialize the last local authorization check and the irreversible
            # commit with policy changes, when supplied by the single writer.
            # A commit already in progress cannot be interrupted. This does
            # not make external platform/account changes atomic.
            with (commit_guard if commit_guard is not None else nullcontext()):
                self._check_cancel(cancelled)
                self.conn.commit()
            if has_avatar_ref:
                self._avatar_schema_ready=True
            return "saved"

    def _scope(self, accounts):
        if isinstance(accounts, str):
            raise ValueError("invalid_scope")
        accounts = tuple(dict.fromkeys(accounts))
        if len(accounts) > 65:
            raise ValueError("invalid_scope")
        if not accounts:
            return "0", []
        tokens = [self._account(a) for a in accounts]
        return "account_token IN (" + ",".join("?" for _ in tokens) + ")", tokens

    def _where(self, accounts, start_ms=None, end_ms=None, viewed=None, favorite=None):
        where, values = self._scope(accounts)
        for value, expr in ((start_ms,"published_ms>=?"),(end_ms,"published_ms<?"),
                            (viewed,"viewed=?"),(favorite,"favorite=?")):
            if value is not None:
                where += " AND " + expr
                values.append(value)
        return where, values

    @staticmethod
    def _matches(row, search, category, kind, dialog):
        return ((category is None or row["category"] == category)
                and (kind is None or row["kind"] == kind)
                and (dialog is None or row["dialog"] == dialog)
                and (not search or search in row["title"].casefold() or search in row["sender"].casefold() or search in row["text"].casefold()))

    def query(self, accounts, *, search="", category=None, kind=None, dialog=None, start_ms=None,
              end_ms=None, viewed=None, favorite=None, sort="newest", offset=0, limit=50, cancelled=None):
        args=dict(search=search,category=category,kind=kind,dialog=dialog,start_ms=start_ms,
                  end_ms=end_ms,viewed=viewed,favorite=favorite,sort=sort,offset=offset,limit=limit,cancelled=cancelled)
        indexed=self._product_index and self._category_index_complete and category in CATEGORIES
        try:
            return self._query(accounts,**args)
        except (CategoryIndexMismatch,sqlite3.DatabaseError) as exc:
            if not indexed:
                raise
            # A derived index must never block access to the original rows.
            # Disable it for this session; subsequent reload repairs missing entries.
            self._product_index=False
            self._category_index_complete=False
            if isinstance(exc,CategoryIndexMismatch):
                try:
                    with self.conn:
                        self.conn.execute("DELETE FROM rewind_category_index WHERE notification_id=?",(exc.args[0],))
                except sqlite3.Error:
                    pass
            return self._query(accounts,**args)

    def _query(self, accounts, *, search="", category=None, kind=None, dialog=None, start_ms=None,
               end_ms=None, viewed=None, favorite=None, sort="newest", offset=0, limit=50, cancelled=None):
        _string(search, 4096)
        if type(offset) is not int or type(limit) is not int or not 0 <= offset <= 2**63-1 or not 1 <= limit <= 500:
            raise ValueError("invalid_page")
        if sort not in ("newest","oldest","source") or (sort=="source" and offset>MAX_RECORDS):
            raise ValueError("invalid_sort")
        if isinstance(accounts,str):
            raise ValueError("invalid_scope")
        accounts = tuple(dict.fromkeys(accounts))
        where, values = self._where(accounts, start_ms, end_ms, viewed, favorite)
        direction = "ASC" if sort == "oldest" else "DESC"
        indexed_category=(self._product_index and self._category_index_complete
                          and category is not None and category in CATEGORIES)
        table="notifications"
        order="published_ms "+direction+", id "+direction
        if indexed_category:
            table="rewind_category_index c JOIN notifications n ON n.id=c.notification_id"
            where="c.token=? AND "+where
            values=[self._category_tokens[category]]+values
            order="c.sort_ms "+direction+", c.notification_id "+direction
        statement = "SELECT "+("n.*, c.sort_ms AS _indexed_sort_ms" if indexed_category else "*")+" FROM "+table+" WHERE " + where + " ORDER BY "+order
        search = search.casefold()
        search_filter = None
        query_mask = 0
        term_key=None
        term_bit=implied_bits=0
        build_budget=SEARCH_FILTER_BUILD_BUDGET
        seen=negative=0
        gram_memo = {}
        chunk_memo = {}
        if self._search_filter.scope is not None and self._search_filter.scope != accounts:
            self.clear_search_filter()
        if len(search) >= 3:
            search_filter = self._search_filter
            search_filter.prepare(accounts)
            query_mask = search_filter.mask(search,gram_memo)
            term_key,term_bit,implied_bits=search_filter.term(search)
            # Previous complete scan is a heuristic only; dense terms
            # bypass memo work and still authenticate every selected row.
            if search_filter.density.get(term_key,1.0)<0.25:
                search_filter=None
        if cancelled is not None and cancelled():
            raise QueryCancelled("cancelled")
        avatar_cache={}
        if not search and (category is None or indexed_category) and kind is None and dialog is None and sort != "source":
            total = self.conn.execute("SELECT COUNT(*) FROM "+table+" WHERE " + where, values).fetchone()[0]
            rows=[]
            if offset >= total:
                self._check_cancel(cancelled)
                return rows,total
            page_statement=statement+" LIMIT ? OFFSET ?"
            if not indexed_category and len(accounts)>1:
                # Sorting ciphertext for every account can make an offset
                # page consume RAM proportional to its position in history.
                # Sort only covering-index metadata, then fetch page payloads.
                page_statement=("SELECT n.* FROM (SELECT id,published_ms FROM notifications WHERE "+
                                where+" ORDER BY "+order+" LIMIT ? OFFSET ?) p "+
                                "JOIN notifications n ON n.id=p.id ORDER BY p.published_ms "+
                                direction+",p.id "+direction)
            for index,raw in enumerate(self.conn.execute(page_statement,values+[limit,offset])):
                if index%32==0:
                    self._check_cancel(cancelled)
                row=self._decode(raw,avatar_cache=avatar_cache)
                if indexed_category and (row["category"]!=category or raw["_indexed_sort_ms"]!=row["published_ms"]):
                    raise CategoryIndexMismatch(raw["id"])
                rows.append(row)
            self._check_cancel(cancelled)
            return rows,total
        total = 0
        result = []
        def scan():
            if indexed_category or len(accounts)<=1:
                yield from self.conn.execute(statement,values)
                return
            # Each account has a time-ordered index. Merge those streams
            # without a SQLite temporary sorter holding full ciphertexts.
            conditions=where.partition(")")[2]
            streams=[]
            try:
                for token in values[:len(accounts)]:
                    streams.append(self.conn.execute(
                        "SELECT * FROM notifications WHERE account_token=?"+conditions+
                        " ORDER BY "+order,[token]+values[len(accounts):]))
                yield from heapq.merge(*streams,key=lambda raw:(raw["published_ms"],raw["id"]),
                                       reverse=direction=="DESC")
            finally:
                for cursor in streams:
                    cursor.close()
        def matches():
            nonlocal total,seen,negative,build_budget
            for index,raw in enumerate(scan()):
                if index % 64 == 0 and cancelled is not None and cancelled():
                    raise QueryCancelled("cancelled")
                if search_filter is not None:
                    seen+=1
                    aad = self._aad(raw["id"],raw["account_token"],raw["dedup"],raw["published_ms"])
                    fingerprint=None
                    prior = search_filter.entries.get(raw["id"])
                    if prior is not None:
                        fingerprint=hashlib.sha256(len(aad).to_bytes(4,"big")+aad+raw["payload"]).digest()
                        if prior[0]!=fingerprint:
                            prior=None
                        elif prior[2]&implied_bits or (prior[1] is not None and prior[1]&query_mask!=query_mask):
                            negative+=1
                            continue
                    row = self._decode_payload(raw,aad)
                    if indexed_category and (row["category"]!=category or raw["_indexed_sort_ms"]!=row["published_ms"]):
                        raise CategoryIndexMismatch(raw["id"])
                    found=self._matches(row,search,None,None,None)
                    if not found:
                        negative+=1
                    build_mask=build_budget>0 and (prior is None or prior[1] is None)
                    if (not found or build_mask) and (raw["id"] in search_filter.entries or len(search_filter.entries)<SEARCH_FILTER_LIMIT):
                        if fingerprint is None:
                            fingerprint=hashlib.sha256(len(aad).to_bytes(4,"big")+aad+raw["payload"]).digest()
                        search_filter.remember(raw["id"],fingerprint,row,gram_memo,chunk_memo,
                            prior=prior,negative_bit=0 if found else term_bit,build_mask=build_mask)
                        if build_mask:
                            build_budget-=1
                    if not found:
                        continue
                    matched=self._matches(row,"",category,kind,dialog)
                else:
                    row = self._decode_payload(raw)
                    if indexed_category and (row["category"]!=category or raw["_indexed_sort_ms"]!=row["published_ms"]):
                        raise CategoryIndexMismatch(raw["id"])
                    matched=self._matches(row,search,category,kind,dialog)
                if matched:
                    total += 1
                    yield row,raw
        if sort == "source":
            # Keep only ordering keys, not entire decrypted messages.
            keys = heapq.nsmallest(offset + limit, ((row["title"].casefold(),-row["published_ms"],raw["id"]) for row,raw in matches()))
            for key in keys[offset:]:
                self._check_cancel(cancelled)
                result.append(self._get(key[2],accounts,avatar_cache=avatar_cache))
        else:
            for index, (row,raw) in enumerate(matches()):
                if offset <= index < offset + limit:
                    result.append(self._decorate(row,raw,avatar_cache=avatar_cache))
        self._check_cancel(cancelled)
        if search_filter is not None and seen:
            search_filter.density[term_key]=negative/seen
        return result, total

    def clear_search_filter(self):
        self._search_filter.clear()

    def expire_search_filter(self):
        if self._search_filter.key is not None and time.monotonic() >= self._search_filter.deadline:
            self.clear_search_filter()

    def get(self, id_, accounts):
        return self._get(id_,accounts)

    def _get(self, id_, accounts, *, materialize_avatar=True, avatar_cache=None):
        where, args = self._scope(accounts)
        row = self.conn.execute("SELECT * FROM notifications WHERE id=? AND " + where, [id_]+args).fetchone()
        return self._decode(row,materialize_avatar=materialize_avatar,avatar_cache=avatar_cache) if row else None

    @staticmethod
    def _check_cancel(cancelled):
        if cancelled is not None and cancelled():
            raise QueryCancelled("cancelled")

    def _change_ids(self, ids, accounts, operation, values=(), cancelled=None):
        where, args = self._scope(accounts)
        count = 0
        with self.conn:
            for id_ in dict.fromkeys(ids):
                self._check_cancel(cancelled)
                count += self.conn.execute(operation + " WHERE id=? AND " + where, list(values)+[id_]+args).rowcount
            self._check_cancel(cancelled)
        return count

    def mark_viewed(self, id_, accounts, cancelled=None):
        return bool(self._change_ids([id_], accounts, "UPDATE notifications SET viewed=1", cancelled=cancelled))

    def set_favorite(self, ids, value, accounts, cancelled=None):
        if type(value) is not bool:
            raise ValueError("invalid_flag")
        return self._change_ids(ids, accounts, "UPDATE notifications SET favorite=?", [int(value)],cancelled)

    def delete(self, ids, accounts, cancelled=None):
        count=self._change_ids(ids, accounts, "DELETE FROM notifications",cancelled=cancelled)
        if count:
            self.clear_search_filter()
        return count

    def clear(self, accounts, *, before_ms=None, category=None, viewed=None, cancelled=None, expected_count=None):
        where, args = self._where(accounts, end_ms=before_ms, viewed=viewed)
        if category is None:
            with self.conn:
                if expected_count is not None:
                    self.conn.execute("BEGIN IMMEDIATE")
                    if self.conn.execute("SELECT COUNT(*) FROM notifications WHERE "+where,args).fetchone()[0]!=expected_count:
                        raise HistoryChanged("history_changed")
                self._check_cancel(cancelled)
                count=self.conn.execute("DELETE FROM notifications WHERE "+where, args).rowcount
                self._check_cancel(cancelled)
                if count:
                    self.clear_search_filter()
                return count
        ids=[]
        for index,raw in enumerate(self.conn.execute("SELECT * FROM notifications WHERE "+where,args)):
            if index%32==0:
                self._check_cancel(cancelled)
            row=self._decode_payload(raw)
            if row["category"]==category:
                ids.append(raw["id"])
        self._check_cancel(cancelled)
        return self.delete(ids, accounts,cancelled=cancelled)

    def clear_all_local(self, *, cancelled, expected_count=None):
        """Explicit local deletion; product requires the confirmed total."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self._check_cancel(cancelled)
            if expected_count is not None and self.count()!=expected_count:
                raise HistoryChanged("history_changed")
            count=self.conn.execute("DELETE FROM notifications").rowcount
            # Full local erasure also removes any detached projection/blob
            # left by an interrupted older tool or external DB corruption.
            if self._avatar_schema_ready:
                self.conn.execute("DELETE FROM rewind_avatar_links")
                self.conn.execute("DELETE FROM rewind_avatars")
            self._check_cancel(cancelled)
        self.clear_search_filter()
        return count

    def stats(self, accounts, *, start_ms=None, end_ms=None, tz=None, cancelled=None, product=False):
        if isinstance(accounts,str):
            raise ValueError("invalid_scope")
        accounts=tuple(dict.fromkeys(accounts))
        where, args = self._where(accounts,start_ms,end_ms)
        total = viewed = favorites = 0
        categories, kinds, days, hours, account_counts = (Counter() for _ in range(5))
        sources = {}
        inline_avatar_tokens={}
        last_second = None
        for index,raw in enumerate(self.conn.execute("SELECT * FROM notifications WHERE " + where,args)):
            if index % 64 == 0 and cancelled is not None and cancelled():
                raise QueryCancelled("cancelled")
            row = self._decode_payload(raw)
            stamp=row["published_ms"]
            second=stamp//1000
            if tz is not None or second!=last_second:
                dt=datetime.fromtimestamp(stamp/1000,tz=tz)
                day,hour=dt.date().isoformat(),str(dt.hour)
                last_second=second
            key = row["account"],row["dialog"]
            total += 1
            if not product:
                viewed += bool(raw["viewed"])
                favorites += bool(raw["favorite"])
                categories[row["category"]] += 1
            kinds[row["kind"]] += 1
            days[day] += 1
            hours[hour] += 1
            account_counts[row["account"]] += 1
            # Display-title buckets are not verified peer identities. Only
            # show a photo when every observed row agrees on the exact image.
            source=sources.get(key)
            avatar_identity=None
            if product and (source is None or source[3] is not None):
                if row.get("avatar_ref") is not None:
                    avatar_identity=row["avatar_ref"]
                elif row.get("avatar_png"):
                    # A bounded, per-call memo avoids repeated Keystore HMAC
                    # operations for legacy inline images. The digest never
                    # leaves this call or becomes a persisted identifier.
                    encoded=row["avatar_png"]
                    digest=hashlib.sha256(encoded.encode("ascii")).digest()
                    avatar_identity=inline_avatar_tokens.get(digest)
                    if avatar_identity is None:
                        avatar_identity=self._avatar_token(base64.b64decode(encoded,validate=True))
                        if len(inline_avatar_tokens)<256:
                            inline_avatar_tokens[digest]=avatar_identity
            if source is None:
                sources[key]=[1,stamp,raw["id"],avatar_identity]
            else:
                source[0]+=1
                if source[3]!=avatar_identity:
                    source[3]=None
                if source[1]<=stamp:
                    source[1]=stamp
                    source[2]=raw["id"]
        self._check_cancel(cancelled)
        top=heapq.nlargest(50,sources.items(),key=lambda item:item[1][0])
        result_sources=[]
        avatar_cache={}
        for key,(count,_,id_,avatar_identity) in top:
            self._check_cancel(cancelled)
            latest=self._get(id_,accounts,materialize_avatar=bool(avatar_identity),avatar_cache=avatar_cache)
            source=dict(account=key[0],dialog=key[1],title=latest["title"],count=count)
            if avatar_identity and latest["avatar_png"]:
                source["avatar_png"]=latest["avatar_png"]
            result_sources.append(source)
        self._check_cancel(cancelled)
        result=dict(total=total,kinds=dict(kinds),days=dict(days),hours=dict(hours),
                    accounts=dict(account_counts),sources=result_sources)
        if not product:
            result.update(viewed=viewed,favorites=favorites,categories=dict(categories))
        return result

    def export_rows(self, accounts, *, max_bytes=MAX_EXPORT_BYTES, cancelled=None):
        where,args = self._scope(accounts)
        result=[]
        size=2
        for index,raw in enumerate(self.conn.execute("SELECT * FROM notifications WHERE "+where+" ORDER BY published_ms,id",args)):
            if index%32==0:
                self._check_cancel(cancelled)
            row=self._decode(raw)
            size += len(_json(row))+1
            if size > max_bytes:
                raise ValueError("backup_size")
            result.append(row)
        self._check_cancel(cancelled)
        return result

    def import_rows(self, rows, accounts, policy, cancelled=None):
        if type(rows) is not list or len(rows) > MAX_RECORDS:
            raise ValueError("invalid_import")
        accounts = frozenset(accounts)
        import_policy = replace(policy, consent=True, recording=True)
        saved = duplicates = 0
        has_avatar_ref=False
        size = self.count()
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            now_ms = int(time.time()*1000)
            for index,row in enumerate(rows):
                if index%32==0:
                    self._check_cancel(cancelled)
                snap = validate_row(row)
                if snap.account not in accounts or not import_policy.allows(snap):
                    raise ValueError("import_scope")
                existing = self.conn.execute("SELECT * FROM notifications WHERE dedup=?", (self._dedup(snap),)).fetchone()
                expired = policy.retention_days is not None and snap.published_ms < now_ms-policy.retention_days*DAY_MS
                if existing:
                    # Preserve local flags, upgrade only on explicit import of positive flags.
                    old = self._decode(existing)
                    if any(old[k] != getattr(snap,k) for k in _SNAPSHOT_FIELDS):
                        raise ValueError("import_identity_conflict")
                    if expired and not (policy.protect_favorites and (old["favorite"] or row.get("favorite",False))):
                        raise ValueError("import_expired")
                    self.conn.execute("UPDATE notifications SET viewed=?,favorite=? WHERE id=?",
                                      (int(old["viewed"] or row.get("viewed",False)),
                                       int(old["favorite"] or row.get("favorite",False)),old["id"]))
                    duplicates += 1
                    continue
                if expired and not (policy.protect_favorites and row.get("favorite",False)):
                    raise ValueError("import_expired")
                if size >= policy.limit:
                    raise ValueError("import_capacity")
                has_avatar_ref=self._insert(snap,row.get("viewed",False),row.get("favorite",False)) or has_avatar_ref
                saved += 1
                size += 1
            self._check_cancel(cancelled)
        if has_avatar_ref:
            self._avatar_schema_ready=True
        return {"saved":saved,"duplicates":duplicates}

    def get_settings(self):
        row = self.conn.execute("SELECT payload FROM settings WHERE id=1").fetchone()
        if not row:
            return {}
        result = json.loads(self.crypto.open(row[0],b"rewind:settings:1"))
        if type(result) is not dict:
            raise ValueError("invalid_settings")
        return result

    def _write_settings(self, data):
        if type(data) is not dict:
            raise ValueError("invalid_settings")
        encoded = _json(data)
        if len(encoded) > 8_000_000:
            raise ValueError("settings_size")
        self.conn.execute("INSERT INTO settings VALUES (1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                          (self.crypto.seal(encoded,b"rewind:settings:1"),))

    def set_settings(self, data):
        with self.conn:
            self._write_settings(data)

    def configure(self,data,policy,now_ms=None,cancelled=None):
        """Commit configuration and retention together; reject impossible cap."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self._check_cancel(cancelled)
            if isinstance(policy,ProductPolicy):
                self._write_settings(data)
                self._check_cancel(cancelled)
                return
            if policy.protect_favorites and self.conn.execute("SELECT COUNT(*) FROM notifications WHERE favorite=1").fetchone()[0] > policy.limit:
                raise ValueError("protected_capacity")
            self._write_settings(data)
            if not self._prune(policy,int(time.time()*1000) if now_ms is None else now_ms):
                raise ValueError("protected_capacity")
            self._check_cancel(cancelled)

    def count_scope(self,accounts):
        where,args=self._scope(accounts)
        return self.conn.execute("SELECT COUNT(*) FROM notifications WHERE "+where,args).fetchone()[0]

    def stored_accounts(self):
        """Return only authenticated account identifiers for local deletion controls."""
        rows=self.conn.execute("SELECT * FROM notifications WHERE id IN (SELECT MIN(id) FROM notifications GROUP BY account_token)")
        return tuple(sorted(self._decode(row,verify_tokens=True,materialize_avatar=False)["account"] for row in rows))

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]

    def protected_capacity(self,policy):
        return policy.protect_favorites and self.conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE favorite=1").fetchone()[0]>=policy.limit

    def close(self):
        self.clear_search_filter()
        if self.conn is not None:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                self.conn.close()
                self.conn = None
