"""Paper-album (纸质专题图册) printing, allocation and outbound fulfilment.

This module sits beside the publication / browsing service and reuses its
live withdrawal view.  It models, entirely locally (no printer hardware):

* **print batches** - a unique batch id, the published map version it prints,
  exactly one *page* (a tile, a route index or a composite image of that
  version), and a positive printed quantity;
* **quarantine** - registering some still-printed items of one batch as
  unusable; quarantined items can never be allocated or shipped;
* **orders** - a unique order id, an ordered (preference) list of acceptable
  published versions, a non-empty set of distinct required page ids, and a
  positive number of albums; every candidate version must contain every
  required page; all albums of one order use one and the same version and
  every album contains one item of every required page;
* **allocation plans** - a full re-allocation of every not-fully-delivered
  order, with a unique plan id; each allocation reserves whole albums from
  batches that are printed, not shipped, not quarantined, whose page (and,
  for indexes/composites, whose source tiles) is not withdrawn.  A plan never
  uses an already-shipped album; an order that has shipped is locked to the
  version it shipped;
* **outbound receipts** - idempotent by operator request id, recording the
  order, version, album count and the actual batches / quantities used;
  history stays queryable even after the map is withdrawn or the batch is
  quarantined, while those items are never counted as available stock.
* **tracked outbound** - :meth:`FulfillmentService.ship_tracked` follows the
  same order / reservation / whole-album rules but additionally records the
  actual binding source of every copy (page, print batch, closed copy-number
  interval) and the first physical holder.  Copies of the receipt are
  numbered ``1..copies`` and feed the physical handover ledger
  (:mod:`tilesvc.handover`, exposed as ``service.ledger``): waybills,
  partial signing / returns / loss registration, and per-copy queries.
  Receipts from the plain :meth:`ship` stay queryable as before but carry no
  copy-level records, and none can be reconstructed from totals afterwards.

Concurrency
-----------
Every public operation takes the module lock for its whole duration, so
allocation, shipping, quarantine, order entry and withdrawal-triggered plan
invalidation are serialised: each observed outcome corresponds to one
complete execution order, with no duplicated reservation and no
over-shipment.  The module calls the publisher while holding its own lock;
the publisher calls back into this module only *outside* its own lock (see
``Publisher.request_retraction``), so the two locks never form a cycle.
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .errors import (
    BatchNotAvailable,
    DuplicateId,
    IdempotencyConflict,
    InvalidBatch,
    InvalidCopyRange,
    InvalidOrder,
    InvalidPage,
    InvalidShipment,
    InvalidSource,
    OrderLimitExceeded,
    PlanInvalid,
    PlanRequired,
    ReservationExceeded,
    UnknownBatch,
    UnknownOrder,
    UnknownVersion,
    VersionLocked,
)
from .handover import HandoverLedger, SourceEntry
from .model import MapVersion
from .publisher import Publisher

PAGE_TILE = "tile"
PAGE_INDEX = "index"
PAGE_COMPOSITE = "composite"

MAX_OPEN_ORDERS = 12
MAX_CANDIDATE_VERSIONS = 3

_TILE_PAGE_RE = re.compile(r"^tile:(-?\d+)/(-?\d+)/(-?\d+)$")


# ---------------------------------------------------------------- page ids
def tile_page(z: int, x: int, y: int) -> str:
    """Canonical page id for one tile of a version."""
    return f"tile:{z}/{x}/{y}"


def index_page(key: str) -> str:
    """Canonical page id for one cross-tile routing index of a version."""
    return f"index:{key}"


def composite_page(key: str) -> str:
    """Canonical page id for one composite / cached image of a version."""
    return f"composite:{key}"


def parse_page(page: str) -> Tuple[str, object]:
    """Parse a canonical page id.

    Returns ``(kind, detail)`` where ``detail`` is ``(z, x, y)`` for a tile and
    the artefact key for an index / composite.
    """
    if not isinstance(page, str) or not page:
        raise InvalidPage(f"page id must be a non-empty string, got {page!r}")
    m = _TILE_PAGE_RE.match(page)
    if m:
        return PAGE_TILE, (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if page.startswith(f"{PAGE_INDEX}:"):
        key = page[len(PAGE_INDEX) + 1:]
        if key:
            return PAGE_INDEX, key
    if page.startswith(f"{PAGE_COMPOSITE}:"):
        key = page[len(PAGE_COMPOSITE) + 1:]
        if key:
            return PAGE_COMPOSITE, key
    raise InvalidPage(
        f"unrecognised page id {page!r}; use tile:z/x/y, index:key or composite:key"
    )


def _page_in_version(version: MapVersion, page: str) -> bool:
    kind, detail = parse_page(page)
    if kind == PAGE_TILE:
        return detail in version.tiles
    if kind == PAGE_INDEX:
        return detail in version.indexes
    return detail in version.derived


def _positive_int(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{what} must be a positive integer, got {value!r}")
    return value


def _nonempty_id(value, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a non-empty string, got {value!r}")
    return value


# ------------------------------------------------------------- data model
@dataclass(frozen=True)
class PrintBatch:
    """One printing batch: one page of one published map version."""

    batch_id: str
    version_id: int
    page: str
    printed: int
    registered_at: float
    note: str = ""


@dataclass(frozen=True)
class QuarantineRecord:
    """Some still-printed items of a batch are isolated from outbound use."""

    quarantine_id: str
    batch_id: str
    quantity: int
    quarantined_at: float
    note: str = ""


@dataclass
class Order:
    """An album order."""

    order_id: str
    accept_versions: Tuple[int, ...]  # preference order, first = most wanted
    pages: frozenset
    copies: int
    seq: int
    accepted_at: float
    shipped_copies: int = 0
    shipped_by_version: Dict[int, int] = field(default_factory=dict)
    # Per-batch actually delivered quantities, for this order only.
    shipped_by_batch: Dict[str, int] = field(default_factory=dict)
    receipts: List[str] = field(default_factory=list)

    @property
    def remaining(self) -> int:
        return self.copies - self.shipped_copies

    @property
    def locked_version(self) -> Optional[int]:
        """The version this order is tied to once anything has shipped."""
        if self.shipped_copies <= 0:
            return None
        # All copies of an order use one version, so there is exactly one.
        return next(iter(self.shipped_by_version))


@dataclass
class AllocationLine:
    batch_id: str
    page: str
    quantity: int


@dataclass
class OrderAllocation:
    """The whole-album reservation currently held by one order."""

    order_id: str
    version_id: int
    copies: int
    lines: List[AllocationLine] = field(default_factory=list)

    def batch_quantities(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for line in self.lines:
            out[line.batch_id] = out.get(line.batch_id, 0) + line.quantity
        return out

    def release(self, copies: int) -> None:
        """Give back a number of reserved albums without changing batches first.

        A delivered album consumes one reserved item of every required page no
        matter which physical batch was actually used.  Reserved quantities are
        released page by page in reservation order.
        """
        for page in {line.page for line in self.lines}:
            need = copies
            for line in list(self.lines):
                if need <= 0:
                    break
                if line.page != page:
                    continue
                take = min(need, line.quantity)
                line.quantity -= take
                need -= take
            self.lines = [line for line in self.lines if line.quantity > 0]
        self.copies -= copies


@dataclass
class AllocationPlan:
    """A complete allocation of every not-yet-delivered order."""

    plan_id: str
    created_at: float
    allocations: Dict[str, OrderAllocation] = field(default_factory=dict)
    pending_order_ids: List[str] = field(default_factory=list)
    active: bool = True
    invalidated_reason: Optional[str] = None

    def allocation_for(self, order_id: str) -> Optional[OrderAllocation]:
        return self.allocations.get(order_id)

    def summary(self, sequence: Optional[Sequence[str]] = None) -> List[dict]:
        """Every open order's current reservation, or its pending state.

        ``sequence`` (the order ids in acceptance order) makes the output
        reflect the operator-visible registration order.
        """
        entries: List[dict] = []
        order_ids = list(sequence) if sequence is not None else (
            list(self.allocations) + list(self.pending_order_ids)
        )
        for order_id in order_ids:
            alloc = self.allocations.get(order_id)
            if alloc is not None and alloc.copies > 0:
                entries.append(
                    {
                        "order_id": order_id,
                        "status": "reserved",
                        "version_id": alloc.version_id,
                        "copies": alloc.copies,
                        "batches": alloc.batch_quantities(),
                    }
                )
            else:
                entries.append(
                    {
                        "order_id": order_id,
                        "status": "pending",
                        "version_id": None,
                        "copies": 0,
                        "batches": {},
                    }
                )
        return entries


@dataclass(frozen=True)
class ShipmentLine:
    batch_id: str
    page: str
    quantity: int


@dataclass(frozen=True)
class OutboundReceipt:
    """One recorded outbound delivery (出库回执)."""

    receipt_id: str
    request_id: str
    order_id: str
    plan_id: str
    version_id: int
    copies: int
    lines: Tuple[ShipmentLine, ...]
    shipped_at: float

    def as_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "order_id": self.order_id,
            "plan_id": self.plan_id,
            "version_id": self.version_id,
            "copies": self.copies,
            "lines": [
                {"batch_id": l.batch_id, "page": l.page, "quantity": l.quantity}
                for l in self.lines
            ],
            "shipped_at": self.shipped_at,
        }


# ---------------------------------------------------------------- service
class FulfillmentService:
    """Local allocation / outbound service for paper album orders."""

    def __init__(self, publisher: Publisher, clock=None) -> None:
        self.publisher = publisher
        self.clock = clock if clock is not None else publisher.clock
        self._lock = threading.RLock()
        self._batches: Dict[str, PrintBatch] = {}
        self._batch_order: List[str] = []  # registration order (allocation order)
        self._quarantines: List[QuarantineRecord] = []
        self._quarantine_by_batch: Dict[str, int] = {}
        self._shipped_by_batch: Dict[str, int] = {}
        self._orders: Dict[str, Order] = {}
        self._order_seq = 0
        self._quarantine_seq = 0
        self._plan_seq = 0
        self._receipt_seq = 0
        self._plans: Dict[str, AllocationPlan] = {}
        self._active_plan: Optional[AllocationPlan] = None
        self._receipts: Dict[str, OutboundReceipt] = {}
        # request id -> (fingerprint, receipt)
        self._request_fingerprints: Dict[str, tuple] = {}
        # Physical handover ledger (实物交接台账): copy-level holders, binding
        # sources and waybills for tracked outbound receipts.  Lock order:
        # stock_lock -> service lock -> ledger lock.
        self.ledger = HandoverLedger(self.clock)
        self._audit: List[dict] = []
        self._install_retraction_hook()

    # ---------------------------------------------------------- integration
    @contextmanager
    def _stock_guard(self):
        """Serialise stock changes with withdrawal recording.

        Lock order: ``publisher.stock_lock`` -> service lock -> publisher
        lock.  ``Publisher.request_retraction`` takes ``stock_lock`` while
        recording the withdrawal and calling the hook, so a shipment that
        checked pages (service lock) and then commits its stock cannot
        interleave with a withdrawal that makes those pages unusable.
        """
        with self.publisher.stock_lock:
            with self._lock:
                yield

    def _install_retraction_hook(self) -> None:
        # The publisher invokes this hook (outside its own lock, but inside
        # stock_lock) whenever a retraction is registered, so that an
        # allocation relying on pages that just became unusable is
        # invalidated immediately.
        previous = getattr(self.publisher, "_fulfillment_retraction_hook", None)

        def hook(version_id: int, tiles, reason: str) -> None:
            self._handle_retraction(version_id, tiles, reason)
            if previous is not None:
                previous(version_id, tiles, reason)

        self.publisher._fulfillment_retraction_hook = hook

    def _handle_retraction(self, version_id: int, tiles, reason: str) -> None:
        """Invalidate the current plan if stock for it just became unusable.

        Called by the publisher whenever a withdrawal is registered; the
        service itself invalidates on its own batch / order / quarantine
        operations.
        """
        with self._lock:
            if self._active_plan is None:
                return
            affected = False
            if tiles is None:
                # A newly published version does not remove existing stock, but
                # a whole-version withdrawal makes every batch of that version
                # unusable.
                if self.publisher.is_whole_version_withdrawn(version_id):
                    for batch_id in self._batch_order:
                        if self._batches[batch_id].version_id == version_id:
                            affected = True
                            break
            else:
                for batch_id in self._batch_order:
                    batch = self._batches[batch_id]
                    if batch.version_id == version_id and not self._page_usable(
                        version_id, batch.page
                    ):
                        affected = True
                        break
            if affected:
                self._invalidate_plan(
                    f"retraction on version {version_id} ({reason or 'withdrawal'})"
                )

    # ---------------------------------------------------------- auditing
    def audit_log(self) -> List[dict]:
        with self._lock:
            return [dict(entry) for entry in self._audit]

    def _record(self, event: str, **fields) -> None:
        self._audit.append(
            {"seq": len(self._audit) + 1, "event": event, "at": self.clock.now(), **fields}
        )

    # ------------------------------------------------------- receipt hooks
    # ----------------------------------------------------------- batches
    def register_batch(
        self,
        batch_id: str,
        version_id: int,
        page: str,
        printed: int,
        note: str = "",
    ) -> PrintBatch:
        """Register a print batch with a positive number of printed items."""
        with self._stock_guard():
            try:
                bid = _nonempty_id(batch_id, "batch_id")
                qty = _positive_int(printed, "printed")
            except ValueError as exc:
                raise InvalidBatch(str(exc)) from None
            if bid in self._batches:
                raise DuplicateId(f"print batch {bid!r} already exists")
            mv = self._known_version(version_id, InvalidBatch)
            parse_page(page)  # validate the page id shape
            if not _page_in_version(mv, page):
                raise InvalidBatch(
                    f"page {page!r} is not present in version {version_id}"
                )
            batch = PrintBatch(
                batch_id=bid,
                version_id=version_id,
                page=page,
                printed=qty,
                registered_at=self.clock.now(),
                note=note,
            )
            self._batches[bid] = batch
            self._batch_order.append(bid)
            self._record(
                "batch_registered",
                batch_id=bid,
                version_id=version_id,
                page=page,
                printed=qty,
            )
            self._invalidate_plan(f"new batch {bid}")
            return batch

    def batch(self, batch_id: str) -> PrintBatch:
        with self._lock:
            try:
                return self._batches[batch_id]
            except KeyError:
                raise UnknownBatch(f"unknown print batch {batch_id!r}") from None

    def batches(self) -> List[PrintBatch]:
        with self._lock:
            return [self._batches[b] for b in self._batch_order]

    def quarantine_batch(
        self, batch_id: str, quantity: int, note: str = ""
    ) -> QuarantineRecord:
        """Isolate some still-printed items of a batch from outbound use."""
        with self._stock_guard():
            try:
                bid = _nonempty_id(batch_id, "batch_id")
                qty = _positive_int(quantity, "quantity")
            except ValueError as exc:
                raise InvalidBatch(str(exc)) from None
            batch = self.batch(bid)
            # Quarantine isolates *still printed* items.  It is checked
            # against the physical remainder (printed minus already shipped /
            # quarantined); a plan relying on these items is invalidated
            # below, releasing its reservations.
            remaining_physical = self._free_for_allocation(bid)
            if qty > remaining_physical:
                raise InvalidBatch(
                    f"batch {bid!r} has only {remaining_physical} printed item(s) "
                    f"left; cannot quarantine {qty}"
                )
            self._quarantine_seq += 1
            qid = f"q{self._quarantine_seq}"
            record = QuarantineRecord(
                quarantine_id=qid,
                batch_id=bid,
                quantity=qty,
                quarantined_at=self.clock.now(),
                note=note,
            )
            self._quarantines.append(record)
            self._quarantine_by_batch[bid] = (
                self._quarantine_by_batch.get(bid, 0) + qty
            )
            self._record(
                "batch_quarantined",
                quarantine_id=qid,
                batch_id=bid,
                quantity=qty,
                note=note,
            )
            self._invalidate_plan(f"quarantine of batch {bid}")
            return record

    def quarantines(self) -> List[QuarantineRecord]:
        with self._lock:
            return list(self._quarantines)

    def batch_stock(self, batch_id: str) -> dict:
        """Printed / shipped / quarantined / reserved / free quantities.

        ``free`` is the physical uncommitted remainder.  ``allocatable`` is
        the part that may actually be used for new allocations: zero as soon
        as the batch's page (or one of its source tiles) is withdrawn.
        """
        with self._lock:
            batch = self.batch(batch_id)
            reserved = self._reserved_quantities().get(batch_id, 0)
            free = self._free_physical(batch_id, reserved_own=0)
            usable = self._page_usable(batch.version_id, batch.page)
            return {
                "batch_id": batch_id,
                "version_id": batch.version_id,
                "page": batch.page,
                "printed": batch.printed,
                "shipped": self._shipped_by_batch.get(batch_id, 0),
                "quarantined": self._quarantine_by_batch.get(batch_id, 0),
                "reserved": reserved,
                "free": free,
                "allocatable": free if usable else 0,
                "page_usable": usable,
            }

    # ------------------------------------------------------------ orders
    def place_order(
        self,
        order_id: str,
        accept_versions: Sequence[int],
        pages: Iterable[str],
        copies: int,
    ) -> Order:
        """Accept one album order.

        ``accept_versions`` is a preference-ordered, duplicate-free list of at
        most three published versions; ``pages`` is a non-empty set of distinct
        page ids; every candidate version must contain every page.
        """
        with self._stock_guard():
            try:
                oid = _nonempty_id(order_id, "order_id")
                qty = _positive_int(copies, "copies")
            except ValueError as exc:
                raise InvalidOrder(str(exc)) from None
            if oid in self._orders:
                raise DuplicateId(f"album order {oid!r} already exists")
            if isinstance(accept_versions, (str, bytes)) or not isinstance(
                accept_versions, Sequence
            ):
                raise InvalidOrder(
                    "accept_versions must be an ordered list of version ids"
                )
            versions: List[int] = []
            for vid in accept_versions:
                if isinstance(vid, bool) or not isinstance(vid, int):
                    raise InvalidOrder(f"version id must be an integer, got {vid!r}")
                if vid in versions:
                    raise InvalidOrder(f"duplicate acceptable version {vid}")
                versions.append(vid)
            if not versions:
                raise InvalidOrder("accept_versions must not be empty")
            if len(versions) > MAX_CANDIDATE_VERSIONS:
                raise InvalidOrder(
                    f"an order may name at most {MAX_CANDIDATE_VERSIONS} "
                    f"candidate versions, got {len(versions)}"
                )
            try:
                page_list = list(pages)
            except TypeError:
                raise InvalidOrder("pages must be an iterable of page ids") from None
            if not page_list:
                raise InvalidOrder("pages must not be empty")
            page_set = frozenset(page_list)
            if len(page_set) != len(page_list):
                raise InvalidOrder("pages must be distinct")
            for page in page_set:
                parse_page(page)
            candidates = []
            for vid in versions:
                try:
                    mv = self.publisher.version(vid)
                except UnknownVersion:
                    raise InvalidOrder(
                        f"acceptable version {vid} was never published"
                    ) from None
                missing = [p for p in page_set if not _page_in_version(mv, p)]
                if missing:
                    raise InvalidOrder(
                        f"version {vid} is missing required page(s) "
                        f"{sorted(missing)}"
                    )
                candidates.append(vid)
            open_count = sum(1 for o in self._orders.values() if o.remaining > 0)
            if open_count >= MAX_OPEN_ORDERS:
                raise OrderLimitExceeded(
                    f"local instance already has {open_count} undelivered orders "
                    f"(limit {MAX_OPEN_ORDERS})"
                )
            self._order_seq += 1
            order = Order(
                order_id=oid,
                accept_versions=tuple(candidates),
                pages=page_set,
                copies=qty,
                seq=self._order_seq,
                accepted_at=self.clock.now(),
            )
            self._orders[oid] = order
            self._record(
                "order_accepted",
                order_id=oid,
                accept_versions=list(candidates),
                pages=sorted(page_set),
                copies=qty,
            )
            self._invalidate_plan(f"new order {oid}")
            return order

    def order(self, order_id: str) -> Order:
        with self._lock:
            try:
                return self._orders[order_id]
            except KeyError:
                raise UnknownOrder(f"unknown album order {order_id!r}") from None

    def orders(self) -> List[Order]:
        with self._lock:
            return [self._orders[o] for o in sorted(self._orders, key=lambda x: self._orders[x].seq)]

    def open_orders(self) -> List[Order]:
        with self._lock:
            return [
                o
                for o in sorted(self._orders.values(), key=lambda o: o.seq)
                if o.remaining > 0
            ]

    def order_status(self, order_id: str) -> dict:
        with self._lock:
            order = self.order(order_id)
            plan = self._active_plan
            alloc = plan.allocation_for(order_id) if plan is not None else None
            if alloc is not None and alloc.copies > 0:
                reservation = {
                    "status": "reserved",
                    "plan_id": plan.plan_id,
                    "version_id": alloc.version_id,
                    "copies": alloc.copies,
                    "batches": alloc.batch_quantities(),
                }
            else:
                reservation = {
                    "status": "pending",
                    "plan_id": plan.plan_id if plan is not None else None,
                    "version_id": None,
                    "copies": 0,
                    "batches": {},
                }
            return {
                "order_id": order.order_id,
                "accept_versions": list(order.accept_versions),
                "pages": sorted(order.pages),
                "copies": order.copies,
                "shipped_copies": order.shipped_copies,
                "remaining": order.remaining,
                "locked_version": order.locked_version,
                **reservation,
            }

    # ---------------------------------------------------------- allocation
    def current_plan(self) -> Optional[AllocationPlan]:
        with self._lock:
            return self._active_plan

    def allocation_summary(self) -> List[dict]:
        """The active plan's result for every open order, in acceptance order.

        Each entry is either ``reserved`` (with the version and album count it
        is currently holding, plus the batch quantities) or ``pending``.
        """
        with self._lock:
            plan = self._active_plan
            sequence = [o.order_id for o in self.open_orders()]
            if plan is None:
                return [
                    {
                        "order_id": oid,
                        "status": "pending",
                        "version_id": None,
                        "copies": 0,
                        "batches": {},
                    }
                    for oid in sequence
                ]
            return plan.summary(sequence)

    def plan(self, plan_id: str) -> AllocationPlan:
        with self._lock:
            try:
                return self._plans[plan_id]
            except KeyError:
                raise PlanRequired(f"unknown allocation plan {plan_id!r}") from None

    def plan_status(self, plan_id: str) -> dict:
        with self._lock:
            plan = self.plan(plan_id)
            return {
                "plan_id": plan_id,
                "status": "active" if plan.active else "stale",
                "invalidated_reason": plan.invalidated_reason,
                "active_plan": self._active_plan.plan_id if self._active_plan else None,
                "created_at": plan.created_at,
            }

    def _supersede(self, plan: AllocationPlan, reason: str) -> None:
        if plan is self._active_plan:
            self._active_plan = None
        if plan.active:
            plan.active = False
            plan.invalidated_reason = reason
            self._record("plan_invalidated", plan_id=plan.plan_id, reason=reason)

    def _invalidate_plan(self, reason: str) -> None:
        """Retire the active plan, releasing its reservations.

        The plan can no longer be used for outbound.  Undelivered album
        remainders stay as order remainders and the next ``allocate`` reserves
        them afresh from the physical stock.
        """
        plan = self._active_plan
        if plan is not None:
            self._supersede(plan, reason)

    def allocate(self) -> AllocationPlan:
        """Reallocate every undelivered order from scratch; new plan id.

        A plan maximises the number of orders holding a complete-album
        reservation.  Ties are broken by walking the orders in acceptance
        order; for one order, earlier (higher-preference) acceptable versions
        win, and an order left without a reservation sorts after all candidate
        versions.

        The local limits (12 undelivered orders, 3 candidate versions each)
        keep the exact version-combination search bounded.  Orders that have
        already shipped are restricted to the one version they shipped.
        """
        with self._stock_guard():
            orders = sorted(
                (o for o in self._orders.values() if o.remaining > 0),
                key=lambda o: o.seq,
            )
            choices = {
                o.order_id: self._candidate_versions_for(o) for o in orders
            }
            best: Dict[str, int] = {}
            best_size = 0

            def search(
                index: int, assignment: Dict[str, int], taken: Dict[str, int], kept: int
            ) -> None:
                nonlocal best, best_size
                if kept > best_size:
                    best_size = kept
                    best = dict(assignment)
                if index >= len(orders) or kept + (len(orders) - index) <= best_size:
                    return
                order = orders[index]
                # Try the preferred versions first and leaving the order
                # pending last, so the first maximum found is the
                # lexicographically earliest by (preference rank, pending).
                for version_id in choices[order.order_id]:
                    plan_lines = self._lines_for(order, version_id, taken)
                    if plan_lines is None:
                        continue
                    new_taken = dict(taken)
                    for batch_id, quantity in plan_lines.items():
                        new_taken[batch_id] = new_taken.get(batch_id, 0) + quantity
                    assignment[order.order_id] = version_id
                    search(index + 1, assignment, new_taken, kept + 1)
                    del assignment[order.order_id]
                search(index + 1, assignment, taken, kept)
            search(0, {}, {}, 0)

            usage: Dict[str, int] = {}
            allocations: Dict[str, OrderAllocation] = {}
            pending_ids: List[str] = []
            for order in orders:
                version_id = best.get(order.order_id)
                if version_id is None:
                    pending_ids.append(order.order_id)
                    continue
                alloc = self._materialize(order, version_id, usage)
                if alloc is None:  # defensive: never over-reserve
                    pending_ids.append(order.order_id)
                    continue
                allocations[order.order_id] = alloc

            self._plan_seq += 1
            plan = AllocationPlan(
                plan_id=f"p{self._plan_seq}",
                created_at=self.clock.now(),
                allocations=allocations,
                pending_order_ids=pending_ids,
            )
            self._plans[plan.plan_id] = plan
            if self._active_plan is not None:
                self._supersede(self._active_plan, f"superseded by {plan.plan_id}")
            self._active_plan = plan
            self._record(
                "plan_created",
                plan_id=plan.plan_id,
                reserved_orders=[a.order_id for a in allocations.values()],
                pending_orders=list(pending_ids),
                lines={
                    a.order_id: {line.batch_id: line.quantity for line in a.lines}
                    for a in allocations.values()
                },
            )
            return plan

    def _candidate_versions_for(self, order: Order) -> List[int]:
        """Versions able to cover this order in preference order."""
        if order.locked_version is not None:
            candidates = [order.locked_version]
        else:
            candidates = list(order.accept_versions)
        out: List[int] = []
        for version_id in candidates:
            if version_id in out:
                continue
            if not self._version_browseable_for_stock(version_id):
                continue
            mv = self.publisher.version(version_id)
            if any(not _page_in_version(mv, p) for p in order.pages):
                continue
            if not all(self._page_usable(version_id, p) for p in order.pages):
                continue
            if self._lines_for(order, version_id, {}) is None:
                continue
            out.append(version_id)
        return out

    def _lines_for(
        self, order: Order, version_id: int, taken: Dict[str, int]
    ) -> Optional[Dict[str, int]]:
        """Batch quantities needed to cover one order from a version.

        ``taken`` holds quantities already reserved by previously accepted
        orders.  Returns ``None`` when this version’s batches cannot cover the
        whole remainder.  Batches are visited in registration order.
        """
        lines: Dict[str, int] = {}
        for page in sorted(order.pages):
            remaining = order.remaining
            for batch_id in self._batch_order:
                batch = self._batches[batch_id]
                if batch.version_id != version_id or batch.page != page:
                    continue
                free = (
                    self._free_for_allocation(batch_id)
                    - taken.get(batch_id, 0)
                )
                if free <= 0:
                    continue
                take = min(remaining, free)
                lines[batch_id] = lines.get(batch_id, 0) + take
                remaining -= take
                if remaining == 0:
                    break
            if remaining != 0:
                return None
        return lines

    def _materialize(
        self, order: Order, version_id: int, usage: Dict[str, int]
    ) -> Optional[OrderAllocation]:
        """Reserve concrete batch quantities for every required page."""
        lines: List[AllocationLine] = []
        for page in sorted(order.pages):
            remaining = order.remaining
            for batch_id in self._batch_order:
                batch = self._batches[batch_id]
                if batch.version_id != version_id or batch.page != page:
                    continue
                free = self._free_for_allocation(batch_id) - usage.get(batch_id, 0)
                if free <= 0:
                    continue
                take = min(remaining, free)
                lines.append(
                    AllocationLine(batch_id=batch_id, page=page, quantity=take)
                )
                usage[batch_id] = usage.get(batch_id, 0) + take
                remaining -= take
                if remaining == 0:
                    break
            if remaining != 0:
                return None
        return OrderAllocation(
            order_id=order.order_id,
            version_id=version_id,
            copies=order.remaining,
            lines=lines,
        )

    # ------------------------------------------------------------- shipping
    def ship(
        self,
        plan_id: str,
        order_id: str,
        copies: int,
        batch_quantities: Mapping[str, int],
        request_id: str,
    ) -> OutboundReceipt:
        """Record an outbound delivery against a live allocation plan.

        All quantities are printed items.  The request must form whole albums,
        may use several batches for the same page, may not exceed the order's
        reserved album count, and may only use genuinely available batches
        (printed, not shipped, not quarantined, page not withdrawn).
        """
        with self._stock_guard():
            rid, plan_id, order_id, copies, normalized = self._check_ship_inputs(
                plan_id, order_id, copies, batch_quantities, request_id
            )
            # Content identity for idempotency: order, album count, batches
            # and quantities.  The plan id is deliberately excluded so a retry
            # that lands after the plan was superseded still returns the
            # original receipt instead of double-shipping.
            fingerprint = ("ship", order_id, copies, tuple(sorted(normalized.items())))
            receipt = self._idempotent_replay(rid, fingerprint)
            if receipt is not None:
                return receipt
            order, alloc, version_id = self._ship_validate(
                plan_id, order_id, copies, normalized
            )
            receipt = self._ship_apply(
                order, alloc, version_id, copies, normalized, rid, plan_id
            )
            self._request_fingerprints[rid] = (fingerprint, receipt)
            return receipt

    def ship_tracked(
        self,
        plan_id: str,
        order_id: str,
        copies: int,
        batch_quantities: Mapping[str, int],
        sources,
        first_holder: str,
        request_id: str,
    ) -> OutboundReceipt:
        """Record a *tracked* outbound delivery (可追踪出库).

        Same order / reservation / whole-album rules as :meth:`ship`, plus:

        * ``first_holder`` - the party physically receiving the albums; every
          copy starts the handover ledger as held by it;
        * ``sources`` - the actual binding origin, a list of
          ``{"page", "batch_id", "first", "last"}`` closed copy ranges.  Every
          required page must cover copies ``1..copies`` exactly once, each
          batch must print the page it is cited for, and the per-batch source
          totals must equal the declared ``batch_quantities``.

        Material usage, stock consumption, the outbound receipt and the first
        holder all commit in one atomic step; copies of the receipt are
        numbered ``1..copies`` and immediately queryable in the ledger.
        """
        with self._stock_guard():
            rid, plan_id, order_id, copies, normalized = self._check_ship_inputs(
                plan_id, order_id, copies, batch_quantities, request_id
            )
            try:
                holder = _nonempty_id(first_holder, "first_holder")
            except ValueError as exc:
                raise InvalidShipment(str(exc)) from None
            norm_sources = self._normalize_sources(sources, copies)
            fingerprint = (
                "ship_tracked",
                order_id,
                copies,
                tuple(sorted(normalized.items())),
                holder,
                norm_sources,
            )
            receipt = self._idempotent_replay(rid, fingerprint)
            if receipt is not None:
                return receipt
            order, alloc, version_id = self._ship_validate(
                plan_id, order_id, copies, normalized
            )
            checked_sources = self._check_sources(
                norm_sources, order, version_id, copies, normalized
            )
            receipt = self._ship_apply(
                order, alloc, version_id, copies, normalized, rid, plan_id,
                tracked=True,
            )
            self.ledger.register_outbound(
                receipt_id=receipt.receipt_id,
                order_id=receipt.order_id,
                plan_id=receipt.plan_id,
                version_id=receipt.version_id,
                copies=receipt.copies,
                shipped_at=receipt.shipped_at,
                sources=checked_sources,
                first_holder=holder,
            )
            self._request_fingerprints[rid] = (fingerprint, receipt)
            return receipt

    def _idempotent_replay(self, rid: str, fingerprint: tuple):
        """The stored receipt for an identical retry; conflict on reuse."""
        previous = self._request_fingerprints.get(rid)
        if previous is None:
            return None
        prior_fingerprint, receipt = previous
        if prior_fingerprint == fingerprint:
            return receipt
        raise IdempotencyConflict(
            f"outbound request {rid!r} was already used with different content"
        )

    def _check_ship_inputs(
        self, plan_id, order_id, copies, batch_quantities, request_id
    ):
        """Syntactic validation shared by plain and tracked outbound."""
        try:
            rid = _nonempty_id(request_id, "request_id")
        except ValueError as exc:
            raise InvalidShipment(str(exc)) from None
        try:
            plan_id = _nonempty_id(plan_id, "plan_id")
            order_id = _nonempty_id(order_id, "order_id")
        except ValueError as exc:
            raise InvalidShipment(str(exc)) from None
        if isinstance(copies, bool) or not isinstance(copies, int) or copies <= 0:
            raise InvalidShipment(
                f"copies must be a positive integer, got {copies!r}"
            )
        if not isinstance(batch_quantities, Mapping) or not batch_quantities:
            raise InvalidShipment(
                "batch_quantities must be a non-empty mapping of batch -> quantity"
            )
        normalized: Dict[str, int] = {}
        for batch_id, qty in batch_quantities.items():
            try:
                bid = _nonempty_id(batch_id, "batch_id")
                n = _positive_int(qty, "quantity")
            except ValueError as exc:
                raise InvalidShipment(str(exc)) from None
            normalized[bid] = n
        return rid, plan_id, order_id, copies, normalized

    def _ship_validate(
        self, plan_id: str, order_id: str, copies: int, normalized: Dict[str, int]
    ):
        """Every pre-commit check of an outbound request; no mutation."""
        if self._active_plan is None:
            raise PlanInvalid("there is no active allocation plan; allocate first")
        if self._active_plan.plan_id != plan_id:
            raise PlanInvalid(
                f"plan {plan_id!r} is not the current valid plan "
                f"({self._active_plan.plan_id!r})"
            )
        plan = self._active_plan
        order = self.order(order_id)
        alloc = plan.allocation_for(order_id)
        if (
            alloc is not None
            and order.shipped_copies > 0
            and alloc.version_id != order.locked_version
        ):
            raise VersionLocked(
                f"order {order_id!r} already shipped on version "
                f"{order.locked_version} and may not switch to "
                f"{alloc.version_id}"
            )
        if alloc is None or alloc.copies <= 0:
            raise ReservationExceeded(
                f"order {order_id!r} holds no reservation in plan {plan_id!r}"
            )
        if copies > alloc.copies:
            raise ReservationExceeded(
                f"order {order_id!r} has {alloc.copies} reserved album(s), "
                f"cannot ship {copies}"
            )
        if order.remaining <= 0:
            raise ReservationExceeded(f"order {order_id!r} is fully delivered")

        version_id = alloc.version_id
        if not self._version_browseable_for_stock(version_id):
            raise BatchNotAvailable(f"version {version_id} is withdrawn")

        # Validate batch ownership / page and check per-page completeness.
        per_page: Dict[str, int] = {}
        for batch_id, qty in normalized.items():
            batch = self.batch(batch_id)
            if batch.version_id != version_id:
                raise InvalidShipment(
                    f"batch {batch_id!r} prints version {batch.version_id}, "
                    f"but order {order_id!r} is reserved on version {version_id}"
                )
            if batch.page not in order.pages:
                raise InvalidShipment(
                    f"batch {batch_id!r} prints page {batch.page!r}, which is "
                    f"not required by order {order_id!r}"
                )
            if not self._page_usable(batch.version_id, batch.page):
                raise BatchNotAvailable(
                    f"batch {batch_id!r} prints withdrawn page {batch.page!r}"
                )
            per_page[batch.page] = per_page.get(batch.page, 0) + qty
        for page in order.pages:
            if per_page.get(page, 0) != copies:
                raise InvalidShipment(
                    f"delivery is not whole albums: page {page!r} has "
                    f"{per_page.get(page, 0)} item(s) for {copies} album(s)"
                )

        own = alloc.batch_quantities()
        for batch_id, qty in normalized.items():
            free = self._free_physical(
                batch_id, reserved_own=own.get(batch_id, 0)
            )
            if qty > free:
                raise BatchNotAvailable(
                    f"batch {batch_id!r} has only {free} item(s) available "
                    f"for this order, cannot ship {qty}"
                )
        return order, alloc, version_id

    def _ship_apply(
        self,
        order: Order,
        alloc: OrderAllocation,
        version_id: int,
        copies: int,
        normalized: Dict[str, int],
        rid: str,
        plan_id: str,
        tracked: bool = False,
    ) -> OutboundReceipt:
        """Commit an outbound delivery: stock, reservation, receipt, audit."""
        order_id = order.order_id
        lines = tuple(
            ShipmentLine(batch_id=bid, page=self._batches[bid].page, quantity=qty)
            for bid, qty in sorted(normalized.items())
        )
        for line in lines:
            self._shipped_by_batch[line.batch_id] = (
                self._shipped_by_batch.get(line.batch_id, 0) + line.quantity
            )
            order.shipped_by_batch[line.batch_id] = (
                order.shipped_by_batch.get(line.batch_id, 0) + line.quantity
            )
        # `copies` counts albums, not items: each delivered album also
        # consumes one reserved item of every required page.
        order.shipped_copies += copies
        order.shipped_by_version[version_id] = order.shipped_copies
        alloc.release(copies)

        self._receipt_seq += 1
        receipt = OutboundReceipt(
            receipt_id=f"s{self._receipt_seq}",
            request_id=rid,
            order_id=order_id,
            plan_id=plan_id,
            version_id=version_id,
            copies=copies,
            lines=lines,
            shipped_at=self.clock.now(),
        )
        self._receipts[receipt.receipt_id] = receipt
        order.receipts.append(receipt.receipt_id)
        self._record(
            "shipped",
            receipt_id=receipt.receipt_id,
            request_id=rid,
            order_id=order_id,
            plan_id=plan_id,
            version_id=version_id,
            copies=copies,
            batches={
                line.batch_id: line.quantity for line in lines
            },
            tracked=tracked,
        )
        return receipt

    # ---------------------------------------------------- tracked outbound
    def _normalize_sources(self, sources, copies: int) -> Tuple[SourceEntry, ...]:
        """Syntactic validation of binding sources; sorted, hashable form."""
        if isinstance(sources, (str, bytes)) or not isinstance(sources, (list, tuple)):
            raise InvalidSource("sources must be a list of page/batch/copy ranges")
        if not sources:
            raise InvalidSource("a tracked outbound must declare binding sources")
        normalized: List[SourceEntry] = []
        for raw in sources:
            if not isinstance(raw, Mapping):
                raise InvalidSource(f"source entry must be a mapping, got {raw!r}")
            page = raw.get("page")
            if not isinstance(page, str):
                raise InvalidSource(f"source entry needs a page id, got {page!r}")
            parse_page(page)  # canonical page id shape
            batch_id = raw.get("batch_id")
            try:
                bid = _nonempty_id(batch_id, "batch_id")
            except ValueError as exc:
                raise InvalidSource(str(exc)) from None
            first, last = raw.get("first"), raw.get("last")
            for value, what in ((first, "first"), (last, "last")):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise InvalidCopyRange(
                        f"source {what} must be an integer copy number, got {value!r}"
                    )
            if first < 1 or last < first or last > copies:
                raise InvalidCopyRange(
                    f"source range [{first}, {last}] is outside this delivery's "
                    f"copies 1..{copies}"
                )
            normalized.append(
                SourceEntry(page=page, batch_id=bid, first=first, last=last)
            )
        normalized.sort(key=lambda e: (e.page, e.first, e.last, e.batch_id))
        return tuple(normalized)

    def _check_sources(
        self,
        sources: Tuple[SourceEntry, ...],
        order: Order,
        version_id: int,
        copies: int,
        declared: Dict[str, int],
    ) -> Tuple[SourceEntry, ...]:
        """Semantic source checks against the committed delivery.

        Every required page must cover copies ``1..copies`` exactly once,
        each cited batch must print that page of this version, and per-batch
        source totals must equal the declared outbound quantities.
        """
        by_page: Dict[str, List[SourceEntry]] = {page: [] for page in order.pages}
        by_batch: Dict[str, int] = {}
        for entry in sources:
            if entry.page not in order.pages:
                raise InvalidSource(
                    f"page {entry.page!r} is not required by order "
                    f"{order.order_id!r}"
                )
            batch = self.batch(entry.batch_id)
            if batch.page != entry.page:
                raise InvalidSource(
                    f"batch {entry.batch_id!r} prints page {batch.page!r}, "
                    f"not {entry.page!r}"
                )
            if batch.version_id != version_id:
                raise InvalidSource(
                    f"batch {entry.batch_id!r} prints version "
                    f"{batch.version_id}, but this delivery is on version "
                    f"{version_id}"
                )
            by_page[entry.page].append(entry)
            by_batch[entry.batch_id] = (
                by_batch.get(entry.batch_id, 0) + entry.last - entry.first + 1
            )
        for page in sorted(by_page):
            entries = sorted(by_page[page], key=lambda e: (e.first, e.last))
            cursor = 1
            for entry in entries:
                if entry.first != cursor:
                    raise InvalidSource(
                        f"page {page!r} sources do not cover copies 1..{copies} "
                        f"exactly once: copy {cursor} is "
                        f"{'covered twice' if entry.first < cursor else 'missing'}"
                    )
                cursor = entry.last + 1
            if cursor != copies + 1:
                raise InvalidSource(
                    f"page {page!r} sources end at copy {cursor - 1}, "
                    f"but this delivery has {copies} album(s)"
                )
        for batch_id, total in sorted(by_batch.items()):
            if declared.get(batch_id, 0) != total:
                raise InvalidSource(
                    f"batch {batch_id!r} sources total {total} item(s), but the "
                    f"outbound declaration uses {declared.get(batch_id, 0)}"
                )
        for batch_id, qty in sorted(declared.items()):
            if by_batch.get(batch_id, 0) != qty:
                raise InvalidSource(
                    f"batch {batch_id!r} declares {qty} item(s) but has no "
                    f"matching binding sources"
                )
        return sources

    # -------------------------------------------------------------- history
    def shipment_history(
        self,
        order_id: Optional[str] = None,
        batch_id: Optional[str] = None,
    ) -> List[dict]:
        """Outbound history by order and / or print batch.

        History is immutable and remains visible after withdrawal or
        quarantine; those receipts are evidence of what was actually delivered
        and are never treated as available stock.
        """
        with self._lock:
            if order_id is not None:
                self.order(order_id)
            results: List[dict] = []
            for receipt in sorted(
                self._receipts.values(), key=lambda r: int(r.receipt_id[1:])
            ):
                if order_id is not None and receipt.order_id != order_id:
                    continue
                lines = [
                    {
                        "batch_id": line.batch_id,
                        "page": line.page,
                        "quantity": line.quantity,
                    }
                    for line in receipt.lines
                    if batch_id is None or line.batch_id == batch_id
                ]
                if batch_id is not None and not lines:
                    continue
                results.append(
                    {
                        "receipt_id": receipt.receipt_id,
                        "request_id": receipt.request_id,
                        "order_id": receipt.order_id,
                        "plan_id": receipt.plan_id,
                        "version_id": receipt.version_id,
                        "copies": receipt.copies,
                        "shipped_at": receipt.shipped_at,
                        "lines": lines,
                        "quantity": sum(line["quantity"] for line in lines),
                    }
                )
            return results

    def receipt(self, request_id: str) -> Optional[OutboundReceipt]:
        with self._lock:
            entry = self._request_fingerprints.get(request_id)
            return entry[1] if entry is not None else None

    def receipts(self) -> List[OutboundReceipt]:
        """Every committed outbound receipt, in acceptance order."""
        with self._lock:
            return [
                self._receipts[rid]
                for rid in sorted(self._receipts, key=lambda r: int(r[1:]))
            ]

    # ------------------------------------------------------------- internals
    def _known_version(self, version_id: int, exc_type):
        if isinstance(version_id, bool) or not isinstance(version_id, int):
            raise exc_type(f"version id must be an integer, got {version_id!r}")
        try:
            return self.publisher.version(version_id)
        except UnknownVersion:
            raise exc_type(f"version {version_id} was never published") from None

    def _reserved_quantities(self) -> Dict[str, int]:
        reserved: Dict[str, int] = {}
        if self._active_plan is not None:
            for alloc in self._active_plan.allocations.values():
                for line in alloc.lines:
                    reserved[line.batch_id] = (
                        reserved.get(line.batch_id, 0) + line.quantity
                    )
        return reserved

    def _free_physical(self, batch_id: str, reserved_own: int = 0) -> int:
        """Uncommitted physical items of one batch.

        ``reserved_own`` adds back items the caller itself currently reserves,
        so an order may consume its own reservation.
        """
        batch = self._batches[batch_id]
        used = (
            self._shipped_by_batch.get(batch_id, 0)
            + self._quarantine_by_batch.get(batch_id, 0)
            + self._reserved_quantities().get(batch_id, 0)
        )
        return batch.printed - used + reserved_own

    def _free_for_allocation(self, batch_id: str) -> int:
        """Items available to a *fresh* plan (old reservations are replaced)."""
        batch = self._batches[batch_id]
        used = (
            self._shipped_by_batch.get(batch_id, 0)
            + self._quarantine_by_batch.get(batch_id, 0)
        )
        return batch.printed - used

    def _version_browseable_for_stock(self, version_id: int) -> bool:
        return not self.publisher.is_whole_version_withdrawn(version_id)

    def _page_usable(self, version_id: int, page: str) -> bool:
        """True when the page and all its sources are still live."""
        if self.publisher.is_whole_version_withdrawn(version_id):
            return False
        try:
            mv = self.publisher.version(version_id)
        except UnknownVersion:
            return False
        kind, detail = parse_page(page)
        withheld = self.publisher.withdrawn_tiles(version_id)
        if kind == PAGE_TILE:
            return detail in mv.tiles and detail not in withheld
        if kind == PAGE_INDEX:
            ix = mv.indexes.get(detail)
            return ix is not None and not (ix.sources & withheld)
        image = mv.derived.get(detail)
        return image is not None and not (image.sources & withheld)
