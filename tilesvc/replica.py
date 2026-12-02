"""A local replica of the map service.

Replicas cache published versions and issue signed read credentials for
browsing sessions.  A replica can be:

* **serving** - connected to management; every request re-reads the current
  withdrawal view, so it always enforces a retraction that management knows
  about;
* **stopped / paused** - paused; it refuses requests (they can be replayed
  after resume) and cannot issue responses;
* **detached** - temporarily disconnected while holding live read
  credentials.  It keeps serving the sessions it already issued, using its
  last-known withdrawal view, *until those credentials expire*.  It may not
  issue new credentials while detached, because management would not know
  about them and could not account for them when certifying a retraction;
* **blocked / vetoed** - management has vetoed it; it refuses everything.

The distinction between *detached* and *serving* is what makes the
emergency-withdrawal completion rule meaningful: only replicas that are cut
off and still hold live credentials can keep handing out damaged data, so
those are exactly the ones whose credentials must expire (or that must be
vetoed) before a withdrawal is certified complete.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .clock import Clock
from .creds import Credential, credential_signature_valid, make_credential, new_session_id
from .errors import (
    CompositeContaminated,
    CredentialExpired,
    IndexContaminated,
    ReplicaBlocked,
    ReplicaDetached,
    ReplicaSuspended,
    Retracted,
    TileServiceError,
    Unauthorized,
    UnknownComposite,
    UnknownIndex,
    UnknownTile,
    UnknownVersion,
)
from .model import MapVersion, TileKey
from .publisher import Publisher

SERVING = "serving"
PAUSED = "paused"
DETACHED = "detached"
PAUSED_DETACHED = "paused+detached"
BLOCKED = "blocked"


@dataclass
class BrowseSession:
    """A pinned browsing session.

    The version id is fixed for the lifetime of the session, so a reader
    always sees the same complete map even while newer versions are
    published.  Forcing one version into another session is impossible: every
    fetch checks that the session's version still contains the requested
    artefact.
    """

    session_id: str
    version_id: int
    credential: Credential
    started_at: float
    replica_id: str

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"BrowseSession({self.session_id}, v{self.version_id}, "
            f"cred={self.credential.credential_id})"
        )


class Replica:
    def __init__(
        self,
        replica_id: str,
        publisher: Publisher,
        clock: Clock,
        credential_ttl: Optional[float] = None,
    ) -> None:
        self.replica_id = replica_id
        self.publisher = publisher
        self.clock = clock
        self.credential_ttl = (
            publisher.credential_ttl if credential_ttl is None else credential_ttl
        )
        self._connected = True
        self._paused = False
        self._blocked = False
        # Versions whose content this replica has cached.  While serving it
        # sees every published version; while detached it only sees what it
        # cached before cutting the link.
        self._known_versions: Set[int] = set()
        # Last-known withdrawal snapshot: retraction id -> details.
        self._withdrawals: Dict[str, dict] = {}
        self._sessions: Dict[str, BrowseSession] = {}
        # Requests refused while paused, for replay after resume.
        self._pending: List[dict] = []
        # Structured trace of everything this replica did.
        self.events: List[dict] = []
        self.publisher.register_replica(replica_id)
        self.publisher.note_replica_status(replica_id, self.serving_state)

    # ---------------------------------------------------------------- state
    @property
    def serving_state(self) -> str:
        if self._blocked:
            return BLOCKED
        if self._paused and not self._connected:
            return PAUSED_DETACHED
        if self._paused:
            return PAUSED
        if not self._connected:
            return DETACHED
        return SERVING

    @property
    def mode(self) -> str:
        return self.serving_state

    def _notify(self) -> None:
        self.publisher.note_replica_status(self.replica_id, self.serving_state)

    def _trace(self, event: str, **fields) -> None:
        self.events.append(
            {"seq": len(self.events) + 1, "event": event, "at": self.clock.now(),
             "replica": self.replica_id, **fields}
        )

    def _refuse_if_unusable(self) -> None:
        if self._blocked:
            raise ReplicaBlocked(f"replica {self.replica_id} is vetoed")
        if self._paused:
            raise ReplicaSuspended(f"replica {self.replica_id} is paused")

    # ------------------------------------------------------------ lifecycle
    def pause(self) -> None:
        """Pause the replica.  Requests are refused and queued for replay."""
        self._refuse_if_unusable()
        self._paused = True
        self._notify()
        self._trace("paused")

    def resume(self) -> None:
        if self._blocked:
            raise ReplicaBlocked(f"replica {self.replica_id} is vetoed")
        self._paused = False
        self._notify()
        self._trace("resumed")
        if self._connected:
            self.sync()

    # Alias used by some callers / tests.
    suspend = pause

    def detach(self) -> None:
        """Disconnect from management while keeping cached content.

        Readers whose credentials this replica issued may keep browsing until
        those credentials expire; the replica may not issue new ones meanwhile.
        Management is told about the disconnection so that it can block
        retraction completion until these credentials expire (or the replica
        is vetoed).

        A paused replica may also be taken offline; it stays paused and any
        queued requests are replayed only once it is both resumed and
        reconnected.
        """
        if self._blocked:
            raise ReplicaBlocked(f"replica {self.replica_id} is vetoed")
        if self._connected:
            self._connected = False
            self._notify()
            self._trace("detached")

    def reconnect(self) -> None:
        if self._blocked:
            raise ReplicaBlocked(f"replica {self.replica_id} is vetoed")
        self._paused = False
        if not self._connected:
            self._connected = True
            self._notify()
            self._trace("reconnected")
            self.sync()

    def block(self, note: str = "vetoed by management") -> None:
        """Permanently veto this replica (used for emergency response)."""
        self._blocked = True
        self.publisher.veto_replica(self.replica_id, note=note)
        self._trace("blocked", note=note)

    def is_blocked(self) -> bool:
        return self._blocked

    # -------------------------------------------------------- publication
    def sync(self) -> List[int]:
        """Refresh cached versions and the withdrawal view (serving only)."""
        self._refuse_if_unusable()
        if not self._connected:
            raise ReplicaDetached(f"replica {self.replica_id} is detached")
        versions = set(self.publisher.published_versions())
        new = sorted(versions - self._known_versions)
        self._known_versions |= versions
        self._refresh_withdrawals()
        self._trace("synced", new_versions=new, known_versions=sorted(self._known_versions))
        return new

    def known_versions(self) -> List[int]:
        return sorted(self._known_versions)

    def _version(self, version_id: int) -> MapVersion:
        if version_id not in self._known_versions:
            if not self._connected:
                raise UnknownVersion(
                    f"replica {self.replica_id} has no cached copy of version {version_id}"
                )
            if version_id not in self.publisher.published_versions():
                raise UnknownVersion(f"version {version_id} was never published")
            self._known_versions.add(version_id)
        return self.publisher.version(version_id)

    def take_over(self, session: BrowseSession) -> BrowseSession:
        """Take over serving a pinned browsing session issued by another replica.

        This is what allows reader 甲's session to continue on replica 乙
        without re-pinning or re-issuing credentials.  The session keeps its
        original version, so takeover cannot be used to switch a reader to a
        different map.  Requires connectivity; a detached replica has a
        possibly stale withdrawal view and must not take over foreign
        sessions.
        """
        self._refuse_if_unusable()
        if not self._connected:
            raise ReplicaDetached(
                f"replica {self.replica_id} cannot take over a session while detached"
            )
        self.validate(session.credential)
        self._version(session.version_id)
        self._sessions[session.session_id] = session
        self._trace(
            "session_taken_over",
            session=session.session_id,
            credential=session.credential.credential_id,
            version=session.version_id,
            from_replica=session.replica_id,
        )
        return session

    def _refresh_withdrawals(self) -> Dict[str, dict]:
        if not self._connected:
            return dict(self._withdrawals)
        snap: Dict[str, dict] = {}
        for vid in self.publisher.published_versions():
            for ret in self.publisher.retractions_for(vid):
                snap[ret.retraction_id] = {
                    "retraction_id": ret.retraction_id,
                    "version_id": ret.version_id,
                    "tiles": ret.tiles,
                    "requested_at": ret.requested_at,
                }
        self._withdrawals = snap
        return dict(snap)

    def _withdrawn_tiles(
        self, version_id: int, withdrawals: Dict[str, dict]
    ) -> Set[TileKey]:
        mv = self.publisher.version(version_id)
        out: Set[TileKey] = set()
        for w in withdrawals.values():
            if w["version_id"] != version_id:
                continue
            if w["tiles"] is None:
                out |= set(mv.tiles)
            else:
                out |= set(w["tiles"])
        return out

    # ------------------------------------------------------------ browsing
    def begin_browse(self, version_id: int) -> BrowseSession:
        """Pin a session to a version and issue a read credential."""
        return self.start_session(version_id)

    def start_session(self, version_id: int) -> BrowseSession:
        self._refuse_if_unusable()
        self._version(version_id)
        if not self._connected:
            # A detached replica cannot register a new credential, so
            # management could not account for it during retraction.
            raise ReplicaDetached(
                f"replica {self.replica_id} cannot issue read credentials "
                f"while detached"
            )
        withdrawals = self._refresh_withdrawals()
        withdrawn = self._withdrawn_tiles(version_id, withdrawals)
        mv = self.publisher.version(version_id)
        if withdrawn >= set(mv.tiles):
            self._trace("session_refused", version=version_id, reason="version_retracted")
            raise Retracted(version_id)
        now = self.clock.now()
        cred = make_credential(
            self.publisher.secret,
            session_id=new_session_id(),
            version_id=version_id,
            issued_by=self.replica_id,
            issued_at=now,
            ttl=self.credential_ttl,
        )
        self.publisher.register_credential(cred)
        session = BrowseSession(
            session_id=cred.session_id,
            version_id=version_id,
            credential=cred,
            started_at=now,
            replica_id=self.replica_id,
        )
        self._sessions[cred.session_id] = session
        self._trace(
            "session_started",
            session=cred.session_id,
            credential=cred.credential_id,
            version=version_id,
            expires_at=cred.expires_at,
        )
        return session

    def validate(self, credential: Credential) -> None:
        """Check a reader credential presented to this replica."""
        self._refuse_if_unusable()
        now = self.clock.now()
        if not credential_signature_valid(self.publisher.secret, credential):
            raise Unauthorized("credential signature is invalid")
        if credential.expired(now):
            raise CredentialExpired(credential.credential_id, credential.expires_at, now)
        if self._connected:
            # Authoritative revocation / issuer-veto check.
            self.publisher.verify_credential(credential, now)
            if self.publisher.is_replica_blocked(self.replica_id):
                raise ReplicaBlocked(f"replica {self.replica_id} is vetoed")
            # Cross-replica takeover is possible while connected because this
            # replica refreshes the withdrawal view on every request.
        else:
            # A detached replica has a possibly stale withdrawal view, so it
            # may only continue sessions it issued itself.
            if credential.issued_by != self.replica_id:
                raise Unauthorized(
                    f"detached replica {self.replica_id} may only continue "
                    f"its own sessions"
                )
            if self.publisher.is_replica_blocked(self.replica_id):
                raise ReplicaBlocked(f"replica {self.replica_id} is vetoed")

    # ------------------------------------------------------------- serving
    def tile(self, session: BrowseSession, z: int, x: int, y: int):
        return self._serve(session, "tile", (z, x, y))

    def index(self, session: BrowseSession, key: str):
        return self._serve(session, "index", key)

    def composite(self, session: BrowseSession, key: str):
        return self._serve(session, "composite", key)

    def _serve(self, session: BrowseSession, kind: str, what):
        if self._paused:
            self._pending.append(
                {"kind": kind, "session": session.session_id, "what": what,
                 "at": self.clock.now(), "paused_at": self.clock.now()}
            )
            raise ReplicaSuspended("request deferred until replica resumes")

        # A request that arrived before this replica joined the withdrawal
        # scheme may be replayed at any later time, including after the
        # withdrawal completed; it is always evaluated against the *current*
        # withdrawal view, never the view from when it was issued.
        return self._serve_locked(session, kind, what)

    def _serve_locked(self, session: BrowseSession, kind: str, what):
        if self._blocked:
            raise ReplicaBlocked(f"replica {self.replica_id} is vetoed")

        # Credential validation comes first: it is what stops an expired
        # detached session.
        self.validate(session.credential)

        if session.version_id not in self._known_versions:
            raise UnknownVersion(
                f"replica {self.replica_id} has no cached copy of "
                f"version {session.version_id}"
            )
        mv = self.publisher.version(session.version_id)
        withdrawals = self._refresh_withdrawals()
        withdrawn = self._withdrawn_tiles(session.version_id, withdrawals)
        now = self.clock.now()

        try:
            if kind == "tile":
                if what in withdrawn:
                    raise Retracted(session.version_id, what)
                if what not in mv.tiles:
                    raise UnknownTile(
                        f"tile {what} is not in version {session.version_id}"
                    )
                value = mv.tiles[what]
            elif kind == "index":
                if what not in mv.indexes:
                    raise UnknownIndex(
                        f"index {what!r} is not in version {session.version_id}"
                    )
                ix = mv.indexes[what]
                tainted = ix.tainted_by(withdrawn)
                if tainted:
                    raise IndexContaminated(session.version_id, what, tainted)
                value = ix
            elif kind == "composite":
                if what not in mv.derived:
                    raise UnknownComposite(
                        f"composite {what!r} is not in version {session.version_id}"
                    )
                image = mv.derived[what]
                tainted = image.tainted_by(withdrawn)
                if tainted:
                    raise CompositeContaminated(session.version_id, what, tainted)
                value = image
            else:  # pragma: no cover - internal misuse
                raise TileServiceError(f"unknown serve kind {kind}")
        except TileServiceError as exc:
            self._trace(
                "refused",
                kind=kind,
                what=what,
                session=session.session_id,
                version=session.version_id,
                reason=type(exc).__name__,
                withdrawn=sorted(withdrawn),
                mode=self.serving_state,
            )
            raise

        self._trace(
            "served",
            kind=kind,
            what=what,
            session=session.session_id,
            version=session.version_id,
            withdrawn=sorted(withdrawn),
            mode=self.serving_state,
        )
        return value

    # -------------------------------------------------------------- replay
    def pending_requests(self) -> List[dict]:
        return list(self._pending)

    def replay_pending(self) -> List[dict]:
        """Replay requests that were refused while paused.

        Replays are evaluated against the current withdrawal view, so a
        request queued before a withdrawal is still refused if it would now
        touch withdrawn data.  Requests that would be served normally are
        served again.
        """
        if self._paused:
            raise ReplicaSuspended(
                f"replica {self.replica_id} must be resumed before replay"
            )
        if not self._connected:
            raise ReplicaDetached(
                f"replica {self.replica_id} must be reconnected before replay"
            )
        outcomes = []
        pending, self._pending = self._pending, []
        for req in pending:
            try:
                session = self._sessions.get(req["session"])
                if session is None:
                    raise Unauthorized("session is unknown to this replica")
                value = self._serve_locked(session, req["kind"], req["what"])
                outcomes.append({"request": req, "outcome": "served", "value": value})
            except TileServiceError as exc:
                outcomes.append(
                    {
                        "request": req,
                        "outcome": "refused",
                        "reason": type(exc).__name__,
                        "detail": str(exc),
                    }
                )
        self._trace("replayed", count=len(outcomes))
        return outcomes

    # ------------------------------------------------------------ withdrawal
    def purge(self, retraction_id: str) -> Set[TileKey]:
        """Apply a withdrawal locally and report it for the audit trail."""
        self._refuse_if_unusable()
        ret = self.publisher.retraction(retraction_id)
        mv = self.publisher.version(ret.version_id)
        removed = set(mv.tiles) if ret.tiles is None else set(ret.tiles)
        self._withdrawals[retraction_id] = {
            "retraction_id": retraction_id,
            "version_id": ret.version_id,
            "tiles": ret.tiles,
            "requested_at": ret.requested_at,
        }
        if self._connected:
            self.publisher.commit_purge_receipt(self.replica_id, retraction_id, removed)
        self._trace("purged", retraction=retraction_id, version=ret.version_id,
                    tiles=sorted(removed))
        return removed
