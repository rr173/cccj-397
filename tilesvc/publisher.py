"""Management / publisher service.

The publisher owns the canonical append-only publication record and the
registry of replicas.  It is the authority for:

* publishing a new version - atomically, built from one or two editor groups
  that may separately replace tiles and correct cross-tile routing indexes;
* serving historical *normal* versions for pinned browsing;
* emergency withdrawal (撤图) of a version or of specific tiles in it, and
  certifying that withdrawal complete only when every replica that could
  still hand out a damaged response is blocked or has let all of its live
  read credentials for the affected version expire;
* vetoing a replica, which immediately invalidates every credential it
  issued and makes it unable to serve anything;
* retaining every publishing / withdrawal / replica event in an append-only
  audit log, so all publication evidence stays auditable forever.

Read model
----------
Readers never talk to the publisher directly for tile content; they browse
through replicas.  But the publisher exposes the authoritative view (used by
the tests and by replicas when serving) and enforces the withdrawal on every
request.  A browsing session is *pinned* to a version id, so publishing can
proceed without a reader ever seeing a half-published version.

Withdrawal lifecycle
--------------------
1. ``request_retraction`` records the withdrawal.  It takes effect
   immediately: the publisher and every connected replica stop serving the
   affected tile(s) and every artefact derived from them.  Other tiles and
   unaffected indexes remain browseable.
2. ``complete_retraction`` certifies completion.  It refuses
   (``CompletionBlocked``) while any replica that might still serve the
   affected data is unblocked with live credentials - i.e. a replica that
   detached from management and is still running on its pre-retraction view.
   Once those credentials expire (simulated clock) or the replica is vetoed,
   completion succeeds.
3. A reader session that existed before completion can never use its old
   session id to fetch the withdrawn data afterwards: every fetch checks the
   version's live withdrawn-tile set.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .clock import Clock
from .creds import Credential, credential_signature_valid
from .errors import (
    CompletionBlocked,
    CompositeContaminated,
    IndexContaminated,
    PublishingConflict,
    PublishingError,
    Retracted,
    Unauthorized,
    UnknownComposite,
    UnknownIndex,
    UnknownTile,
    UnknownVersion,
)
from .model import DerivedImage, IndexSnapshot, MapVersion, Tile, TileKey

# Replica status combinations reported by Replica.serving_state.
SERVING = "serving"
PAUSED = "paused"
DETACHED = "detached"
PAUSED_DETACHED = "paused+detached"
BLOCKED = "blocked"


@dataclass
class CredentialRecord:
    credential_id: str
    session_id: str
    version_id: int
    replica_id: str
    issued_at: float
    expires_at: float
    revoked: bool = False


@dataclass
class ReplicaRecord:
    replica_id: str
    status: str = SERVING
    updated_at: float = 0.0
    note: str = ""


@dataclass
class Retraction:
    """One emergency withdrawal."""

    retraction_id: str
    version_id: int
    reason: str
    requested_at: float
    requester: str = ""
    # None = whole version withdrawn; otherwise the exact damaged tiles.
    tiles: Optional[Set[TileKey]] = None

    completed_at: Optional[float] = None
    # Replicas that have explicitly reported they cannot serve (blocked/vetoed
    # or purged).  Everything else is judged dynamically from live credentials.
    cleared: Set[str] = field(default_factory=set)
    # Replicas the requester insists on accounting for even if they hold no
    # credential registered here (e.g. an untracked mirror).
    extra_replicas: Set[str] = field(default_factory=set)

    @property
    def complete(self) -> bool:
        return self.completed_at is not None

    def covers_all(self) -> bool:
        return self.tiles is None

    def covers(self, tile: TileKey) -> bool:
        return self.tiles is None or tile in self.tiles


@dataclass
class StagedEdit:
    """A patch from one editor group, staged against a base version."""

    editor: str
    base_version: int
    tiles: Dict[TileKey, Tile] = field(default_factory=dict)
    indexes: Dict[str, IndexSnapshot] = field(default_factory=dict)
    derived: Dict[str, DerivedImage] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    def replace_tile(self, tile: Tile) -> "StagedEdit":
        self.tiles[tile.key] = tile
        return self

    def correct_index(self, index: IndexSnapshot) -> "StagedEdit":
        self.indexes[index.key] = index
        return self

    def add_cached_image(self, image: DerivedImage) -> "StagedEdit":
        self.derived[image.key] = image
        return self

    def note(self, text: str) -> "StagedEdit":
        self.notes.append(text)
        return self


class Publisher:
    def __init__(self, clock: Clock, credential_ttl: float = 600.0) -> None:
        self.clock = clock
        self.credential_ttl = credential_ttl
        self._lock = threading.RLock()
        self._secret = b"management-secret"
        self._next_version = 1
        self._versions: Dict[int, MapVersion] = {}
        self._audit: List[dict] = []
        self._replicas: Dict[str, ReplicaRecord] = {}
        self._credentials: Dict[str, CredentialRecord] = {}
        self._retractions: Dict[str, Retraction] = {}
        self._retractions_for_version: Dict[int, List[str]] = {}
        self._retraction_seq = 0
        # Optional callback (version_id, tiles, reason) invoked *outside* the
        # publisher lock after any publish / retraction, so dependent services
        # (e.g. paper-album fulfilment) can react without lock-order cycles.
        self._fulfillment_retraction_hook = None
        # Shared barrier between withdrawal recording and stock commits in
        # dependent services (see fulfillment.allocate / ship / quarantine).
        # Lock order for everyone: stock_lock -> service lock -> publisher lock.
        self.stock_lock = threading.RLock()

    # --------------------------------------------------------------- auditing
    def audit_log(self) -> List[dict]:
        with self._lock:
            return [dict(e) for e in self._audit]

    def _record(self, event: str, **fields) -> None:
        self._audit.append(
            {"seq": len(self._audit) + 1, "event": event, "at": self.clock.now(), **fields}
        )

    @property
    def secret(self) -> bytes:
        return self._secret

    # ------------------------------------------------------------ credentials
    def register_credential(self, cred: Credential) -> None:
        """Record a credential issued by a replica."""
        with self._lock:
            if cred.credential_id in self._credentials:
                return
            self._credentials[cred.credential_id] = CredentialRecord(
                credential_id=cred.credential_id,
                session_id=cred.session_id,
                version_id=cred.version_id,
                replica_id=cred.issued_by,
                issued_at=cred.issued_at,
                expires_at=cred.expires_at,
            )
            self._record(
                "credential_issued",
                credential_id=cred.credential_id,
                session_id=cred.session_id,
                version_id=cred.version_id,
                replica=cred.issued_by,
                expires_at=cred.expires_at,
            )

    def verify_credential(self, cred: Credential, now: Optional[float] = None) -> None:
        now = self.clock.now() if now is None else now
        with self._lock:
            if not credential_signature_valid(self._secret, cred):
                raise Unauthorized("credential signature is invalid")
            if cred.expired(now):
                raise Unauthorized(
                    f"credential {cred.credential_id} expired at {cred.expires_at}"
                )
            rec = self._credentials.get(cred.credential_id)
            if rec is None or rec.revoked:
                raise Unauthorized("credential is unknown or revoked")
            replica = self._replicas.get(cred.issued_by)
            if replica is not None and replica.status == BLOCKED:
                raise Unauthorized(
                    f"credential issuer {cred.issued_by} has been vetoed"
                )

    def revoke_credential(self, credential_id: str) -> None:
        with self._lock:
            rec = self._credentials.get(credential_id)
            if rec is not None and not rec.revoked:
                rec.revoked = True
                self._record("credential_revoked", credential_id=credential_id)

    def live_credentials(
        self, version_id: Optional[int] = None, now: Optional[float] = None
    ) -> List[CredentialRecord]:
        now = self.clock.now() if now is None else now
        with self._lock:
            return [
                c
                for c in self._credentials.values()
                if not c.revoked
                and c.expires_at > now
                and (version_id is None or c.version_id == version_id)
            ]

    # --------------------------------------------------------------- replicas
    def register_replica(self, replica_id: str) -> None:
        with self._lock:
            if replica_id not in self._replicas:
                self._replicas[replica_id] = ReplicaRecord(
                    replica_id=replica_id, updated_at=self.clock.now()
                )
                self._record("replica_registered", replica_id=replica_id)

    def note_replica_status(self, replica_id: str, status: str) -> None:
        with self._lock:
            rec = self._replicas.setdefault(
                replica_id, ReplicaRecord(replica_id=replica_id, updated_at=self.clock.now())
            )
            if rec.status != status:
                rec.status = status
                self._record("replica_status", replica_id=replica_id, status=status)
            rec.updated_at = self.clock.now()

    def replica_status(self, replica_id: str) -> str:
        with self._lock:
            rec = self._replicas.get(replica_id)
            return SERVING if rec is None else rec.status

    def replica_statuses(self) -> Dict[str, str]:
        with self._lock:
            return {k: v.status for k, v in self._replicas.items()}

    def veto_replica(self, replica_id: str, note: str = "vetoed by management") -> None:
        """Veto a replica: its credentials are dead and it may serve nothing."""
        with self._lock:
            rec = self._replicas.setdefault(
                replica_id, ReplicaRecord(replica_id=replica_id, updated_at=self.clock.now())
            )
            rec.status = BLOCKED
            rec.note = note
            revoked = 0
            for c in self._credentials.values():
                if c.replica_id == replica_id and not c.revoked:
                    c.revoked = True
                    revoked += 1
            self._record("replica_vetoed", replica_id=replica_id, note=note,
                         revoked_credentials=revoked)
            self._advance_pending()

    def is_replica_blocked(self, replica_id: str) -> bool:
        with self._lock:
            rec = self._replicas.get(replica_id)
            return rec is not None and rec.status == BLOCKED

    def commit_purge_receipt(
        self, replica_id: str, retraction_id: str, tiles_removed: Iterable[TileKey]
    ) -> None:
        """A replica confirms it has purged the withdrawn data."""
        with self._lock:
            self._record(
                "replica_purged",
                replica_id=replica_id,
                retraction_id=retraction_id,
                tiles=sorted(tiles_removed),
            )
            ret = self._retractions.get(retraction_id)
            if ret is not None and not ret.complete:
                ret.pending.discard(replica_id)
                ret.cleared.add(replica_id)
            self._advance_pending()

    # ------------------------------------------------------------- publishing
    def stage(self, editor: str, base_version: int) -> StagedEdit:
        return StagedEdit(editor=editor, base_version=base_version)

    def publish(
        self,
        tiles: Iterable[Tile],
        indexes: Optional[Dict[str, IndexSnapshot]] = None,
        derived: Optional[Dict[str, DerivedImage]] = None,
        notes: str = "",
        editor: str = "",
        base_version: Optional[int] = None,
        editor_provenance: Optional[Dict[str, str]] = None,
    ) -> MapVersion:
        """Atomically append a new, complete version.

        Readers pinned to older versions are unaffected; a version only
        becomes visible once fully built (this method holds the publication
        lock for the whole append).
        """
        with self._lock:
            vid = self._next_version
            self._next_version += 1
            mv = MapVersion(
                version_id=vid,
                tiles={t.key: t for t in tiles},
                indexes=dict(indexes or {}),
                derived=dict(derived or {}),
                published_at=self.clock.now(),
                notes=notes,
                editor=editor,
                base_version=base_version,
                editor_provenance=dict(editor_provenance or {}),
            )
            self._versions[vid] = mv
            self._record(
                "published",
                version_id=vid,
                digest=mv.digest(),
                tiles=sorted(mv.tiles),
                indexes=sorted(mv.indexes),
                derived=sorted(mv.derived),
                editor=editor,
                base_version=base_version,
                editor_provenance=dict(mv.editor_provenance),
                notes=notes,
            )
        return mv

    def publish_edits(
        self, base_version: int, edits: List[StagedEdit], notes: str = ""
    ) -> MapVersion:
        """Merge patches from two (or more) editor groups into one version.

        Group A may stage tile replacements while group B stages index
        corrections; they are merged against the same base.  Conflicting
        writes to the same tile / index are rejected, which keeps every
        published version internally consistent.
        """
        with self._lock:
            base = self.version(base_version)
            if base_version != self._next_version - 1:
                # Publishing against a stale base would silently drop newer
                # work; refuse rather than produce a readers-versus-editors
                # split.
                raise PublishingConflict(
                    f"base version {base_version} is not the latest "
                    f"({self._next_version - 1})"
                )
            if not edits:
                raise PublishingError("no editor patches to publish")
            editors = [e.editor for e in edits]
            if len(set(editors)) != len(editors):
                raise PublishingConflict(f"duplicate editor group in {editors}")

            tiles = dict(base.tiles)
            indexes = dict(base.indexes)
            derived = dict(base.derived)
            provenance: Dict[str, str] = {}
            merged_notes: List[str] = []
            conflicts: List[str] = []

            for edit in edits:
                if edit.base_version != base_version:
                    raise PublishingConflict(
                        f"editor {edit.editor!r} staged against {edit.base_version}, "
                        f"but the merge base is {base_version}"
                    )
                for key, tile in edit.tiles.items():
                    pk = f"tile:{key}"
                    if pk in provenance and tiles[key] != tile:
                        conflicts.append(
                            f"tile {key}: {provenance[pk]} vs {edit.editor}"
                        )
                    tiles[key] = tile
                    provenance[pk] = edit.editor
                for key, index in edit.indexes.items():
                    pk = f"index:{key}"
                    if pk in provenance and indexes[key] != index:
                        conflicts.append(
                            f"index {key}: {provenance[pk]} vs {edit.editor}"
                        )
                    indexes[key] = index
                    provenance[pk] = edit.editor
                for key, image in edit.derived.items():
                    pk = f"derived:{key}"
                    if pk in provenance and derived[key] != image:
                        conflicts.append(
                            f"cached image {key}: {provenance[pk]} vs {edit.editor}"
                        )
                    derived[key] = image
                    provenance[pk] = edit.editor
                merged_notes.extend(f"[{edit.editor}] {n}" for n in edit.notes)

            if conflicts:
                raise PublishingConflict("; ".join(conflicts))

            return self.publish(
                tiles=list(tiles.values()),
                indexes=indexes,
                derived=derived,
                notes="; ".join(filter(None, [notes] + merged_notes)),
                editor=",".join(sorted(set(editors))),
                base_version=base_version,
                editor_provenance=provenance,
            )

    # --------------------------------------------------------------- versions
    def version(self, version_id: int) -> MapVersion:
        with self._lock:
            try:
                return self._versions[version_id]
            except KeyError:
                raise UnknownVersion(f"version {version_id} was never published") from None

    def latest_version(self) -> MapVersion:
        with self._lock:
            if not self._versions:
                raise UnknownVersion("no version has been published")
            return self._versions[self._next_version - 1]

    def published_versions(self) -> List[int]:
        with self._lock:
            return sorted(self._versions)

    def receipt(self, version_id: int) -> dict:
        """The immutable publication receipt (digest + provenance)."""
        with self._lock:
            self.version(version_id)
            for entry in self._audit:
                if entry.get("event") == "published" and entry.get("version_id") == version_id:
                    return dict(entry)
            raise UnknownVersion(version_id)

    # ----------------------------------------------------------- withdrawal view
    def withdrawn_tiles(self, version_id: int) -> Set[TileKey]:
        """Every tile of ``version_id`` currently withheld from readers."""
        with self._lock:
            out: Set[TileKey] = set()
            for rid in self._retractions_for_version.get(version_id, []):
                ret = self._retractions[rid]
                if ret.covers_all():
                    out |= set(self._versions[version_id].tiles)
                else:
                    out |= set(ret.tiles or ())
            return out

    def is_whole_version_withdrawn(self, version_id: int) -> bool:
        with self._lock:
            return any(
                self._retractions[rid].covers_all()
                for rid in self._retractions_for_version.get(version_id, [])
            )

    def is_retracted(self, version_id: int) -> bool:
        with self._lock:
            return version_id in self._retractions_for_version

    def check_browseable(self, version_id: int) -> None:
        """Refuse browsing a whole-withdrawn version; partial is still browseable."""
        self.version(version_id)
        if self.is_whole_version_withdrawn(version_id):
            raise Retracted(version_id)

    # ------------------------------------------------------------------ serving
    def serve_tile(self, version_id: int, tile: TileKey) -> Tile:
        with self._lock:
            mv = self.version(version_id)
            if tile in self.withdrawn_tiles(version_id):
                raise Retracted(version_id, tile)
            if tile not in mv.tiles:
                raise UnknownTile(f"tile {tile} is not in version {version_id}")
            return mv.tiles[tile]

    def serve_index(self, version_id: int, key: str) -> IndexSnapshot:
        with self._lock:
            mv = self.version(version_id)
            if key not in mv.indexes:
                raise UnknownIndex(f"index {key!r} is not in version {version_id}")
            ix = mv.indexes[key]
            tainted = ix.tainted_by(self.withdrawn_tiles(version_id))
            if tainted:
                raise IndexContaminated(version_id, key, tainted)
            return ix

    def serve_composite(self, version_id: int, key: str) -> DerivedImage:
        with self._lock:
            mv = self.version(version_id)
            if key not in mv.derived:
                raise UnknownComposite(
                    f"cached image {key!r} is not in version {version_id}"
                )
            image = mv.derived[key]
            tainted = image.tainted_by(self.withdrawn_tiles(version_id))
            if tainted:
                raise CompositeContaminated(version_id, key, tainted)
            return image

    # --------------------------------------------------------------- retraction
    def request_retraction(
        self,
        version_id: int,
        reason: str = "",
        tiles: Optional[Iterable[TileKey]] = None,
        extra_replicas: Optional[Iterable[str]] = None,
        requester: str = "",
    ) -> Retraction:
        """Record an emergency withdrawal.  Effective immediately.

        ``tiles=None`` withdraws the whole version; otherwise only those
        tiles (and every index / cached image derived from them) are withheld.
        """
        with self.stock_lock:
            with self._lock:
                mv = self.version(version_id)
                if tiles is None:
                    tile_set: Optional[Set[TileKey]] = None
                else:
                    tile_set = set(tiles)
                    missing = tile_set - set(mv.tiles)
                    if missing:
                        raise PublishingError(
                            f"cannot retract tiles that are not in version "
                            f"{version_id}: {sorted(missing)}"
                        )
                self._retraction_seq += 1
                rid = f"r{self._retraction_seq}-v{version_id}"
                ret = Retraction(
                    retraction_id=rid,
                    version_id=version_id,
                    reason=reason,
                    requested_at=self.clock.now(),
                    requester=requester,
                    tiles=tile_set,
                    extra_replicas=set(extra_replicas or ()),
                )
                self._retractions[rid] = ret
                self._retractions_for_version.setdefault(version_id, []).append(rid)
                self._record(
                    "retraction_requested",
                    retraction_id=rid,
                    version_id=version_id,
                    reason=reason,
                    tiles=sorted(tile_set) if tile_set is not None else "ALL",
                    requester=requester,
                    extra_replicas=sorted(extra_replicas or ()),
                    live_credentials=sorted(
                        c.replica_id
                        for c in self._credentials.values()
                        if c.version_id == version_id
                        and not c.revoked
                        and c.expires_at > self.clock.now()
                    ),
                    replica_statuses=self.replica_statuses(),
                )
            # Notify dependent services outside the publisher lock but still
            # inside stock_lock, so a concurrent stock commit cannot interleave
            # between recording the withdrawal and invalidating plans that
            # used the withdrawn page.  Allocation plans that depended on a
            # now-unusable page are invalidated on the spot; the next
            # allocation re-plans the undelivered remainders.
            hook = self._fulfillment_retraction_hook
            if hook is not None:
                hook(version_id, tile_set, reason)
        return ret

    def retract(self, version_id: int, **kwargs) -> Retraction:
        """Request a withdrawal and try to certify completion.

        Returns the completed :class:`Retraction`; raises ``CompletionBlocked``
        if replicas may still issue damaged responses.  The withdrawal itself
        is effective immediately either way.
        """
        ret = self.request_retraction(version_id, **kwargs)
        self._try_complete(ret)
        return ret

    def retraction(self, retraction_id: str) -> Retraction:
        with self._lock:
            try:
                return self._retractions[retraction_id]
            except KeyError:
                raise UnknownVersion(f"unknown retraction {retraction_id}") from None

    def retractions_for(self, version_id: int) -> List[Retraction]:
        with self._lock:
            return [
                self._retractions[rid]
                for rid in self._retractions_for_version.get(version_id, [])
            ]

    def complete_retraction(
        self, version_id: Optional[int] = None, retraction_id: Optional[str] = None
    ) -> Retraction:
        """Certify completion of one or all retractions for a version."""
        with self._lock:
            if retraction_id is not None:
                rets = [self.retraction(retraction_id)]
            elif version_id is not None:
                rets = self.retractions_for(version_id)
                if not rets:
                    raise UnknownVersion(f"version {version_id} has no retraction")
            else:
                rets = list(self._retractions.values())
            for ret in rets:
                self._try_complete(ret)
            return rets[-1]

    def _try_complete(self, ret: Retraction) -> Retraction:
        """Certify completion, or raise ``CompletionBlocked``.

        Completion is only safe when every replica that could still emit a
        damaged response is unable to do so.  A replica counts as a blocker
        for a *partial* withdrawal when:

        * it is detached from management (possibly serving on a stale
          withdrawal view), and
        * it still holds a live, unrevoked read credential for the version.

        Merely *paused* or *serving* replicas are never blockers: a serving
        replica re-reads the withdrawal view on every request, and a paused
        replica cannot issue at all and must re-sync before it serves again.
        Whole-version withdrawals additionally block on any live credential
        at the version, even at a serving replica, because once the version
        is fully withdrawn a replica that missed the notice would be able to
        serve an entirely damaged map.

        ``extra_replicas`` named at request time are always blockers until
        blocked or credential-expired, unless they report a purge.
        """
        if ret.complete:
            return ret
        now = self.clock.now()
        blockers: List[str] = []
        for replica_id in sorted(set(self._replica_ids()) | ret.extra_replicas):
            if replica_id in ret.cleared:
                continue
            status = self.replica_status(replica_id)
            if status == BLOCKED:
                ret.cleared.add(replica_id)
                continue
            live = [
                c
                for c in self._credentials.values()
                if c.replica_id == replica_id
                and c.version_id == ret.version_id
                and not c.revoked
                and c.expires_at > now
            ]
            if not live:
                ret.cleared.add(replica_id)
                continue
            if replica_id in ret.extra_replicas:
                blockers.append(replica_id)
                continue
            if status in (DETACHED, PAUSED_DETACHED):
                blockers.append(replica_id)
            else:
                # Serving or merely paused: may not emit damaged data.
                ret.cleared.add(replica_id)
        if blockers:
            self._record(
                "retraction_blocked",
                retraction_id=ret.retraction_id,
                version_id=ret.version_id,
                blockers=blockers,
                now=now,
            )
            raise CompletionBlocked(ret.retraction_id, ret.version_id, blockers)
        ret.completed_at = now
        self._record(
            "retraction_completed",
            retraction_id=ret.retraction_id,
            version_id=ret.version_id,
            completed_at=now,
            cleared_replicas=sorted(ret.cleared),
            withdrawal="ALL" if ret.covers_all() else sorted(ret.tiles or ()),
        )
        return ret

    def _advance_pending(self) -> None:
        for ret in self._retractions.values():
            if not ret.complete:
                try:
                    self._try_complete(ret)
                except CompletionBlocked:
                    pass

    def _replica_ids(self) -> List[str]:
        return list(self._replicas)
