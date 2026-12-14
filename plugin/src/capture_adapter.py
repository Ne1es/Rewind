"""Fail-closed boundary between notification publication and the journal."""
from dataclasses import dataclass, replace
import hashlib
import re
import threading
from .rewind_core import Snapshot, UNKNOWN_ACCOUNT, UNKNOWN_SOURCE, _json, _validate_snapshot


@dataclass(frozen=True, slots=True, repr=False)
class PublicationIdentity:
    """Local identity of one observed publication; never a raw Android object."""
    account: str
    dialog: str
    message: str
    event: str
    category: str
    kind: str
    published_ms: int
    revision: str
    archived: bool

    def valid(self):
        if (type(self) is not PublicationIdentity or type(self.category) is not str
                or self.category=="unknown" or type(self.kind) is not str
                or self.account==UNKNOWN_ACCOUNT):
            return False
        try:
            # Share the persisted snapshot's bounds; validate before reading
            # any display text. A live publication cannot have epoch zero.
            _validate_snapshot(self.account,self.dialog,self.message,self.event,
                               self.category,self.kind,"","","",self.published_ms,
                               self.revision,self.archived)
            return self.published_ms>0
        except (ValueError,TypeError):
            return False

    @classmethod
    def from_snapshot(cls, snapshot):
        return cls(snapshot.account,snapshot.dialog,snapshot.message,snapshot.event,
                   snapshot.category,snapshot.kind,snapshot.published_ms,snapshot.revision,snapshot.archived)


@dataclass(frozen=True, slots=True, repr=False)
class PublicationProof:
    """Source-supplied evidence, not an attestation or Android permission.

    The producer must establish every flag independently. Only the exact
    bound immutable snapshot can enter the journal; no flag enables capture
    by itself. A future SDK integration must supply trusted evidence, not
    synthesize these flags from the presence of a notification object.
    """
    own_client: bool | None
    actual_publication: bool | None
    stable_identity: bool | None
    privacy_verified: bool | None
    visible_preview: bool | None
    summary: bool | None
    secret_chat: bool | None
    protected_content: bool | None
    ephemeral_content: bool | None
    archived_state_known: bool | None
    identity: PublicationIdentity | None = None
    captured: Snapshot | None = None

    def permits(self):
        positive=(self.own_client,self.actual_publication,self.stable_identity,
                  self.privacy_verified,self.visible_preview,self.archived_state_known)
        negative=(self.summary,self.secret_chat,self.protected_content,self.ephemeral_content)
        return (type(self) is PublicationProof and all(x is True for x in positive)
                and all(x is False for x in negative)
                and type(self.identity) is PublicationIdentity and self.identity.valid())

    def bind_snapshot(self, snapshot):
        """Bind this source's evidence to one immutable display snapshot."""
        if (type(self) is not PublicationProof or self.captured is not None
                or not self.permits() or type(snapshot) is not Snapshot):
            return None
        identity=PublicationIdentity.from_snapshot(snapshot)
        if not identity.valid() or identity!=self.identity:
            return None
        return replace(self,captured=snapshot)

    def materialize(self, title, sender, text):
        """Construct only after the trusted source's identity/privacy check.

        This is a local contract, not an SDK callback or independent proof.
        The caller must not read display fields until permits() and the
        current capture ticket have passed.
        """
        if type(self) is not PublicationProof or self.captured is not None or not self.permits():
            return None
        i=self.identity
        try:
            snapshot=Snapshot(i.account,i.dialog,i.message,i.event,i.category,i.kind,
                              title,sender,text,i.published_ms,i.revision,i.archived)
        except (ValueError,TypeError):
            return None
        return self.bind_snapshot(snapshot)


def verified_snapshot(snapshot, proof):
    if (type(snapshot) is not Snapshot or type(proof) is not PublicationProof
            or proof.captured is not snapshot or not proof.permits()):
        return None
    identity=PublicationIdentity.from_snapshot(snapshot)
    if not identity.valid() or identity!=proof.identity:
        return None
    return snapshot


def display_source(title):
    """Local grouping by the displayed title, never a Telegram peer ID."""
    return ("display:"+hashlib.sha256(title.encode("utf-8")).hexdigest()
            if title else UNKNOWN_SOURCE)


def _active_event(key_digest, published_ms):
    return "post:"+hashlib.sha256(_json([key_digest,published_ms])).hexdigest()


def _active_revision(title,text,category,kind,display_when,number):
    # Optional category enrichment must not change the durable identity of
    # an already published notification after a restart or metadata change.
    if category in ("group","channel","personal","bot"):
        category="unknown"
    return hashlib.sha256(_json([title,text,category,kind,display_when,number])).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class ActivePublicationProof:
    """Bound snapshot of an own-package active observation.

    Unlike the old experimental proof, this does not assert Telegram
    identity, private peer state, archive status or visibility of a banner.
    The producer must actually observe a StatusBarNotification, and only
    extract permitted standard display fields. This is not OS attestation.
    """
    captured: Snapshot
    key_digest: str
    display_when: int
    number: int
    avatar_digest: str = ""
    observed_category: str = ""

    @classmethod
    def create(cls, key_digest, published_ms, title, text, category, kind, display_when, number,
               *, avatar_png=""):
        # The optional image is bound to this exact captured row, but does
        # not change the existing content revision or event identity.
        if type(avatar_png) is not str or len(avatar_png)>32768 or not avatar_png.isascii():
            raise ValueError("invalid_active_avatar")
        extra={"avatar_png":avatar_png} if avatar_png else {}
        snapshot=Snapshot(UNKNOWN_ACCOUNT,display_source(title),"",
            _active_event(key_digest,published_ms),category,kind,title,"",text,
            published_ms,_active_revision(title,text,category,kind,display_when,number),**extra)
        avatar_digest=hashlib.sha256(avatar_png.encode("ascii")).hexdigest() if avatar_png else ""
        proof=cls(snapshot,key_digest,display_when,number,avatar_digest,category)
        if observed_snapshot(snapshot,proof) is None:
            raise ValueError("invalid_active_publication")
        return proof


def observed_snapshot(snapshot,proof):
    """Do not admit the former controlled-message proof in product mode."""
    if (type(proof) is not ActivePublicationProof or type(snapshot) is not Snapshot
            or proof.captured is not snapshot or snapshot.account!=UNKNOWN_ACCOUNT
            or snapshot.message or snapshot.sender or snapshot.archived
            or snapshot.category not in ("unknown","service","group","channel","personal","bot")
            or proof.observed_category!=snapshot.category
            or not (snapshot.title or snapshot.text) or snapshot.published_ms<=0
            or type(proof.key_digest) is not str
            or re.fullmatch(r"[0-9a-f]{64}",proof.key_digest) is None
            or type(proof.display_when) is not int or not 0<=proof.display_when<=253402300799999
            or type(proof.number) is not int or not 0<=proof.number<=2**31-1):
        return None
    avatar=getattr(snapshot,"avatar_png","")
    if (type(avatar) is not str or len(avatar)>32768 or not avatar.isascii()
            or type(proof.avatar_digest) is not str
            or proof.avatar_digest!=(hashlib.sha256(avatar.encode("ascii")).hexdigest() if avatar else "")):
        return None
    if (snapshot.dialog!=display_source(snapshot.title)
            or snapshot.event!=_active_event(proof.key_digest,snapshot.published_ms)
            or snapshot.revision!=_active_revision(snapshot.title,snapshot.text,
                snapshot.category,snapshot.kind,proof.display_when,proof.number)):
        return None
    return snapshot


class CaptureAdapter:
    """Opt-in, exact-build experimental binding; never a production PASS.

    runtime_evidence=True is reserved for an isolated acceptance harness.
    It enables a candidate for testing, not evidence of successful capture.
    The default release path installs no hooks and reads no Android data.
    """
    def __init__(self, plugin, submit, capture_ticket=None, capture_ticket_valid=None, diagnostic=None, measure=None):
        self._plugin = plugin
        self._submit = submit
        self._capture_ticket = capture_ticket
        self._capture_ticket_valid = capture_ticket_valid
        self._diagnostic=diagnostic
        self._measure=measure
        self._status = "stopped"
        self._binding = None
        self._detach_failed = False
        self._retired_worker = None
        self._lock = threading.RLock()

    def restart_ready(self):
        """Check quiescence without registering hooks or waiting on a call."""
        with self._lock:
            return self._retired_worker is None or not self._retired_worker.is_alive()

    def start(self, *, runtime_evidence=False, boundary=None):
        with self._lock:
            if self._detach_failed:
                return "blocked_capture_detach"
            if self._retired_worker is not None:
                if self._retired_worker.is_alive():
                    return "blocked_capture_worker"
                self._retired_worker = None
            if (runtime_evidence is not True or not callable(self._capture_ticket) or
                    not callable(self._capture_ticket_valid)):
                self.stop()
                self._status = "blocked_capture_binding"
                return self._status
            if self._binding is not None:
                return self._status
            self._status = "blocked_capture_binding"
            try:
                from .android_capture import AndroidBoundary, PublicationBinding
                candidate = PublicationBinding(
                    AndroidBoundary(self._plugin) if boundary is None else boundary,
                    self._submit, self._capture_ticket, self._capture_ticket_valid,self._diagnostic,self._measure)
                if candidate.start():
                    self._binding = candidate
                    self._status = "experimental_capture_binding"
                elif candidate.detach_failed:
                    self._binding = candidate
                    self._detach_failed = True
                    self._status = "blocked_capture_detach"
            except Exception:
                if self._diagnostic is not None:
                    try:
                        self._diagnostic("binding_exception")
                    except Exception:
                        pass
            return self._status

    def stop(self):
        with self._lock:
            binding, self._binding = self._binding, None
            if binding is not None and not binding.stop():
                self._binding = binding  # Retain only failed handles for cleanup.
                self._detach_failed = True
            if binding is not None:
                self._retired_worker = binding._worker
            self._status = "blocked_capture_detach" if self._detach_failed else "stopped"
            return self._status
