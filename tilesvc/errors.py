"""Errors raised by the tile service."""

from __future__ import annotations

from typing import List, Optional, Tuple


class TileServiceError(Exception):
    """Base class."""


# ------------------------------------------------------------------ content
class UnknownVersion(TileServiceError):
    """The requested historical version was never published."""


class UnknownTile(TileServiceError):
    """The requested tile is not part of the pinned version."""


class UnknownIndex(TileServiceError):
    """The requested index is not part of the pinned version."""


class UnknownComposite(TileServiceError):
    """The requested cached image is not part of the pinned version."""


class Retracted(TileServiceError):
    """The tile / version is withdrawn and must not be served.

    Raised no matter when the browsing session began: a session id that
    started before a retraction completed cannot be used to bypass it.
    """

    def __init__(self, version_id: int, tile: Optional[Tuple[int, int, int]] = None):
        self.version_id = version_id
        self.tile = tile
        if tile is None:
            super().__init__(f"version {version_id} has been retracted")
        else:
            super().__init__(f"tile {tile} of version {version_id} has been retracted")


class Contaminated(TileServiceError):
    """A derived artefact contains data from withdrawn tiles."""

    def __init__(self, version_id: int, key: str, sources=()):
        self.version_id = version_id
        self.key = key
        self.sources = frozenset(sources)


class IndexContaminated(Contaminated):
    def __init__(self, version_id: int, key: str, sources=()):
        super().__init__(version_id, key, sources)
        self.__class__.__doc__ = "The index is derived from withdrawn tiles."
        Exception.__init__(
            self,
            f"index {key!r} of version {version_id} is contaminated by "
            f"withdrawn tiles {sorted(self.sources)}",
        )


class CompositeContaminated(Contaminated):
    def __init__(self, version_id: int, key: str, sources=()):
        super().__init__(version_id, key, sources)
        Exception.__init__(
            self,
            f"cached image {key!r} of version {version_id} is contaminated by "
            f"withdrawn tiles {sorted(self.sources)}",
        )


# ------------------------------------------------------------------- access
class Unauthorized(TileServiceError):
    """Reader credential missing, expired, forged, or issued by a vetoed replica."""


class CredentialExpired(Unauthorized):
    def __init__(self, credential_id: str, expires_at: float, now: float):
        self.credential_id = credential_id
        self.expires_at = expires_at
        self.now = now
        super().__init__(
            f"read credential {credential_id} expired at {expires_at} (now {now})"
        )


# ----------------------------------------------------------------- replica
class ReplicaBlocked(TileServiceError):
    """This replica has been vetoed; it may no longer serve anything."""


class ReplicaSuspended(TileServiceError):
    """The replica is paused; requests must be replayed after it resumes."""


class ReplicaDetached(TileServiceError):
    """The replica is disconnected from management and cannot do this."""


# ------------------------------------------------------------- publication
class PublishingError(TileServiceError):
    """A staged edit was invalid."""


class PublishingConflict(PublishingError):
    """Two editor groups staged conflicting changes, or the base is stale."""


# ------------------------------------------------------------- retraction
class CompletionBlocked(TileServiceError):
    """Emergency withdrawal cannot yet be certified complete.

    At least one replica is (or may be) still able to issue a response that
    includes the withdrawn data - e.g. a replica that is detached from
    management and still holds live read credentials for the affected
    version.

    ``blockers`` lists the replica ids concerned.
    """

    def __init__(self, retraction_id: str, version_id: int, blockers: List[str]):
        self.retraction_id = retraction_id
        self.version_id = version_id
        self.blockers = list(blockers)
        super().__init__(
            f"retraction {retraction_id} of version {version_id} is blocked by "
            f"{len(self.blockers)} replica(s): {self.blockers}"
        )


# -------------------------------------------------------------- fulfillment
class FulfillmentError(TileServiceError):
    """Base class for paper-album allocation and fulfilment errors."""


class InvalidBatch(FulfillmentError):
    """A print batch is malformed, duplicated, or refers to unknown content."""


class InvalidOrder(FulfillmentError):
    """An album order is malformed or violates the local limits."""


class InvalidPage(FulfillmentError):
    """A page identifier is malformed, ambiguous, or absent from a version."""


class UnknownBatch(FulfillmentError):
    """No print batch with that id is registered."""


class UnknownOrder(FulfillmentError):
    """No album order with that id is registered."""


class DuplicateId(FulfillmentError):
    """A batch or order id is already in use."""


class OrderLimitExceeded(FulfillmentError):
    """The local instance already has the maximum number of open orders."""


class PlanRequired(FulfillmentError):
    """No allocation plan has been produced yet."""


class PlanInvalid(FulfillmentError):
    """The supplied allocation plan is no longer the current valid plan."""


class ReservationExceeded(FulfillmentError):
    """An outbound request asks for more albums than this order has reserved."""


class InvalidShipment(FulfillmentError):
    """An outbound request is malformed or does not form complete albums."""


class BatchNotAvailable(FulfillmentError):
    """A requested batch / quantity is withdrawn, quarantined, or short."""


class IdempotencyConflict(FulfillmentError):
    """The same outbound request id was already used with different content."""


class VersionLocked(FulfillmentError):
    """An order that has already shipped copies may not change version."""


# ---------------------------------------------------- physical handover ledger
class HandoverError(FulfillmentError):
    """Base class for the physical handover ledger (实物交接台账) errors."""


class InvalidCopyRange(HandoverError):
    """A copy-number interval is malformed or outside the receipt's copies."""


class InvalidSource(HandoverError):
    """Binding sources do not exactly cover the shipped copies, name a batch
    that does not print that page, or total differently than declared."""


class UntrackedReceipt(HandoverError):
    """The receipt has no copy-level handover records.

    Raised for receipts produced by the plain (untracked) outbound path and
    for unknown receipt ids: copy numbers and per-copy sources cannot be
    fabricated from totals after the fact.
    """


class UnknownWaybill(HandoverError):
    """No waybill (运单) with that id exists."""


class InvalidWaybill(HandoverError):
    """A waybill request is malformed (parties, items, overlapping ranges)."""


class HandoverConflict(HandoverError):
    """The copies are not in the state this handover step requires.

    E.g. a sender shipping copies it does not currently hold, or a waybill
    trying to process copies that are no longer pending on it.
    """


# ------------------------------------------------------ printer reconciliation
class ReconciliationError(FulfillmentError):
    """Base class for printer reconciliation / billing errors."""


class InvalidFactory(ReconciliationError):
    """A printing factory id is empty or otherwise malformed."""


class InvalidWeek(ReconciliationError):
    """A billing week index is not a non-negative integer."""


class InvalidPriceSchedule(ReconciliationError):
    """A tiered price schedule is malformed."""


class UnknownBill(ReconciliationError):
    """No reconciliation bill with that id exists."""


class BillPending(ReconciliationError):
    """This week already has a bill waiting to be signed."""


class BillNotPending(ReconciliationError):
    """The bill is not waiting to be signed (already confirmed or voided)."""

    def __init__(self, bill_id: str, status: str):
        self.bill_id = bill_id
        self.status = status
        super().__init__(f"bill {bill_id!r} is {status}, not pending signature")


class MissingConfiguration(ReconciliationError):
    """A week has outbound lines without a factory or without a price table.

    ``missing`` lists the affected outbound receipt lines.  The week cannot
    open a new reconciliation bill until every line is fully configured.
    """

    def __init__(self, week: int, missing: List[dict]):
        self.week = week
        self.missing = list(missing)
        super().__init__(
            f"week {week} has {len(self.missing)} outbound line(s) with missing "
            f"printer configuration; cannot open a bill"
        )
