"""Physical handover ledger (实物交接台账) for shipped album copies.

This module tracks, per individual album copy (册), who is physically
responsible for it after a tracked outbound delivery, and how each copy was
bound (which print batch supplied each of its pages).

Model
-----
* **copies** - a tracked outbound receipt of ``N`` albums owns copy numbers
  ``1..N``; the pair ``(receipt_id, copy_no)`` identifies one physical album.
  Untracked receipts (the plain ``ship`` path) have no copy records here and
  can never grow them retroactively.
* **holders** - every copy is always in exactly one responsibility state:
  ``("held", party)`` while a party physically holds it,
  ``("in_transit", waybill_id)`` while a carrier is responsible for it, or
  ``("lost", waybill_id)`` after the carrier registered the loss (the ledger
  keeps the carrier who bore it; there is no usable holder any more).
  A query therefore never observes a copy on two waybills or in an unowned
  intermediate state.
* **waybills (运单)** - a holder hands closed copy-number intervals (possibly
  spanning several outbound receipts) to one carrier for one recipient.  The
  waybill's manifest is fixed at creation; processing (签收 / 退回 / 遗失)
  happens in batches and only ever applies to copies still pending on that
  waybill.  Signed copies become held by the recipient, returned copies by
  the original sender; either may ship again on a *new* waybill.  An old
  waybill can never touch copies already processed, even if they later come
  back to the original sender; copies never processed stay the original
  carrier's responsibility.
* **intervals, not copies** - one outbound / one handover routinely covers
  tens of millions of copies.  Every structure here is an interval map whose
  cost follows the number of *intervals submitted and formed*, never the
  number of copies inside an interval.  Query output merges adjacent copies
  that share state and source.
* **idempotency** - every write takes a business request id.  An identical
  replay returns the first successful result; reusing the id with different
  content raises :class:`IdempotencyConflict`.  A multi-range operation
  validates every range before mutating anything: one invalid range rejects
  the whole request.

The ledger never calls back into the fulfilment service; receipt metadata is
snapshotted at registration.  Lock order is always fulfilment lock -> ledger
lock (tracked outbound) or ledger lock alone (waybills, queries), so the two
never deadlock.
"""

from __future__ import annotations

import copy
import threading
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

from .errors import (
    HandoverConflict,
    HandoverError,
    IdempotencyConflict,
    InvalidCopyRange,
    InvalidWaybill,
    UnknownWaybill,
    UntrackedReceipt,
)

# Holder value states (first element of every holder-map value).
HELD = "held"
IN_TRANSIT = "in_transit"
LOST = "lost"

# Waybill disposition statuses (and the derived "pending" for the manifest
# remainder).
PENDING = "pending"
SIGNED = "signed"
RETURNED = "returned"
LOST_STATUS = "lost"

_ACTIONS = (SIGNED, RETURNED, LOST_STATUS)


# ------------------------------------------------------------- interval map
class IntervalMap:
    """Closed integer interval -> value map with automatic merging.

    Stored intervals are disjoint, sorted, and maximal: two adjacent stored
    intervals always carry different values (equal neighbours are merged on
    write).  Storage and every operation are proportional to the number of
    stored intervals, never to the copy numbers inside them.
    """

    __slots__ = ("_lo", "_hi", "_val")

    def __init__(self) -> None:
        self._lo: List[int] = []
        self._hi: List[int] = []
        self._val: List[object] = []

    def __len__(self) -> int:
        return len(self._lo)

    def items(self) -> List[Tuple[int, int, object]]:
        """Every stored interval as ``(first, last, value)``, in order."""
        return list(zip(self._lo, self._hi, self._val))

    def value_at(self, point: int, default=None):
        """The value covering ``point``, or ``default`` when uncovered."""
        i = bisect_left(self._hi, point)
        if i < len(self._lo) and self._lo[i] <= point:
            return self._val[i]
        return default

    def ranges(self, lo: int, hi: int) -> Iterator[Tuple[int, int, object]]:
        """Stored intervals clipped to ``[lo, hi]``, in ascending order."""
        i = bisect_left(self._hi, lo)
        j = bisect_right(self._lo, hi)
        for k in range(i, j):
            yield (max(self._lo[k], lo), min(self._hi[k], hi), self._val[k])

    def assign(self, lo: int, hi: int, value) -> None:
        """Set every point of ``[lo, hi]`` to ``value``, merging neighbours."""
        if lo > hi:
            raise ValueError(f"empty interval [{lo}, {hi}]")
        los, his, vals = self._lo, self._hi, self._val
        i = bisect_left(his, lo)  # first stored interval with hi >= lo
        j = bisect_right(los, hi)  # first stored interval with lo > hi
        new_lo, new_hi, new_val = los[:i], his[:i], vals[:i]
        # Left remainder of a straddling stored interval.
        if i < j and los[i] < lo:
            new_lo.append(los[i])
            new_hi.append(lo - 1)
            new_val.append(vals[i])
        m_lo, m_hi = lo, hi
        # Merge with the previous interval (possibly the left remainder).
        if new_lo and new_val[-1] == value and new_hi[-1] == m_lo - 1:
            m_lo = new_lo.pop()
            new_hi.pop()
            new_val.pop()
        # Right remainder of a straddling stored interval.
        right = None
        if i < j and his[j - 1] > hi:
            right = (hi + 1, his[j - 1], vals[j - 1])
        if right is not None and right[2] == value:
            m_hi = right[1]
            right = None
        elif j < len(los) and los[j] == m_hi + 1 and vals[j] == value:
            # Merge with the following stored interval.
            m_hi = his[j]
            j += 1
        new_lo.append(m_lo)
        new_hi.append(m_hi)
        new_val.append(value)
        if right is not None:
            new_lo.append(right[0])
            new_hi.append(right[1])
            new_val.append(right[2])
        self._lo = new_lo + los[j:]
        self._hi = new_hi + his[j:]
        self._val = new_val + vals[j:]


# ------------------------------------------------------------------- model
@dataclass(frozen=True)
class SourceEntry:
    """One binding source: copies ``first..last`` of ``page`` came from a batch."""

    page: str
    batch_id: str
    first: int
    last: int


class ReceiptLedger:
    """Copy-level state of one tracked outbound receipt."""

    __slots__ = (
        "receipt_id",
        "order_id",
        "plan_id",
        "version_id",
        "copies",
        "shipped_at",
        "first_holder",
        "holders",
        "sources",
    )

    def __init__(
        self,
        receipt_id: str,
        order_id: str,
        plan_id: str,
        version_id: int,
        copies: int,
        shipped_at: float,
        first_holder: str,
    ) -> None:
        self.receipt_id = receipt_id
        self.order_id = order_id
        self.plan_id = plan_id
        self.version_id = version_id
        self.copies = copies
        self.shipped_at = shipped_at
        self.first_holder = first_holder
        # copy_no -> ("held", party) | ("in_transit", waybill) | ("lost", waybill)
        self.holders = IntervalMap()
        self.holders.assign(1, copies, (HELD, first_holder))
        # page -> copy_no -> batch_id
        self.sources: Dict[str, IntervalMap] = {}


@dataclass
class Waybill:
    """One consignment of copy intervals from a sender via a carrier."""

    waybill_id: str
    sender: str
    carrier: str
    recipient: str
    created_at: float
    request_id: str
    # receipt_id -> IntervalMap(copy_no -> True): the fixed manifest.
    manifest: Dict[str, IntervalMap] = field(default_factory=dict)
    # receipt_id -> IntervalMap(copy_no -> "signed" | "returned" | "lost").
    dispositions: Dict[str, IntervalMap] = field(default_factory=dict)

    def manifest_items(self) -> List[Tuple[str, int, int]]:
        out: List[Tuple[str, int, int]] = []
        for receipt_id in sorted(self.manifest, key=_receipt_key):
            for lo, hi, _ in self.manifest[receipt_id].items():
                out.append((receipt_id, lo, hi))
        return out


# ------------------------------------------------------------------ helpers
def _check_party(value, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidWaybill(f"{what} must be a non-empty string, got {value!r}")
    return value


def _check_request_id(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HandoverError(f"request_id must be a non-empty string, got {value!r}")
    return value


def _check_copy_no(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidCopyRange(f"{what} must be an integer copy number, got {value!r}")
    return value


def _receipt_key(receipt_id: str):
    """Sort receipts by their numeric sequence (s2 before s10) when possible."""
    if receipt_id.startswith("s") and receipt_id[1:].isdigit():
        return (0, int(receipt_id[1:]))
    return (1, receipt_id)


# ------------------------------------------------------------------ ledger
class HandoverLedger:
    """Copy-level holders, binding sources and waybills for tracked receipts."""

    def __init__(self, clock) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self._receipts: Dict[str, ReceiptLedger] = {}
        self._waybills: Dict[str, Waybill] = {}
        self._waybill_seq = 0
        # request id -> (fingerprint, first successful result)
        self._requests: Dict[str, tuple] = {}
        self._audit: List[dict] = []

    # ------------------------------------------------------------ auditing
    def audit_log(self) -> List[dict]:
        with self._lock:
            return [dict(entry) for entry in self._audit]

    def _record(self, event: str, **fields) -> None:
        self._audit.append(
            {"seq": len(self._audit) + 1, "event": event, "at": self.clock.now(), **fields}
        )

    # ------------------------------------------------------------- lookups
    def _receipt(self, receipt_id: str) -> ReceiptLedger:
        try:
            return self._receipts[receipt_id]
        except KeyError:
            raise UntrackedReceipt(
                f"receipt {receipt_id!r} has no copy-level handover records; "
                f"copies and sources of an untracked outbound cannot be "
                f"reconstructed from totals"
            ) from None

    def _waybill(self, waybill_id: str) -> Waybill:
        try:
            return self._waybills[waybill_id]
        except KeyError:
            raise UnknownWaybill(f"unknown waybill {waybill_id!r}") from None

    def stats(self) -> dict:
        """Interval counts, proving cost follows intervals, not copies."""
        with self._lock:
            return {
                "receipts": len(self._receipts),
                "waybills": len(self._waybills),
                "holder_intervals": sum(len(r.holders) for r in self._receipts.values()),
                "source_intervals": sum(
                    len(m) for r in self._receipts.values() for m in r.sources.values()
                ),
                "manifest_intervals": sum(
                    len(m) for w in self._waybills.values() for m in w.manifest.values()
                ),
                "disposition_intervals": sum(
                    len(m)
                    for w in self._waybills.values()
                    for m in w.dispositions.values()
                ),
            }

    # ---------------------------------------------- registration (outbound)
    def register_outbound(
        self,
        receipt_id: str,
        order_id: str,
        plan_id: str,
        version_id: int,
        copies: int,
        shipped_at: float,
        sources: Tuple[SourceEntry, ...],
        first_holder: str,
    ) -> None:
        """Register copies 1..N of a fresh tracked receipt with its holder.

        Called by the fulfilment service inside its stock guard, in the same
        atomic step as the stock consumption and the outbound receipt.
        ``sources`` is already validated (exact per-page coverage, batch-page
        correspondence, declared totals).
        """
        with self._lock:
            ledger = ReceiptLedger(
                receipt_id=receipt_id,
                order_id=order_id,
                plan_id=plan_id,
                version_id=version_id,
                copies=copies,
                shipped_at=shipped_at,
                first_holder=first_holder,
            )
            for entry in sources:
                page_map = ledger.sources.setdefault(entry.page, IntervalMap())
                page_map.assign(entry.first, entry.last, entry.batch_id)
            self._receipts[receipt_id] = ledger
            self._record(
                "tracked_outbound",
                receipt_id=receipt_id,
                order_id=order_id,
                plan_id=plan_id,
                version_id=version_id,
                copies=copies,
                first_holder=first_holder,
                source_intervals=len(sources),
            )

    # -------------------------------------------------------- item parsing
    def _normalize_items(self, items) -> Tuple[Tuple[str, int, int], ...]:
        """Validate waybill items into sorted ``(receipt_id, first, last)``.

        Every range must reference a tracked receipt and lie inside its copy
        numbers; ranges of one receipt may not overlap.  Any invalid range
        rejects the whole request.
        """
        if isinstance(items, (str, bytes)) or not isinstance(items, (list, tuple)):
            raise InvalidWaybill("items must be a list of copy ranges")
        normalized: List[Tuple[str, int, int]] = []
        for raw in items:
            if not isinstance(raw, Mapping):
                raise InvalidWaybill(f"waybill item must be a mapping, got {raw!r}")
            receipt_id = raw.get("receipt_id")
            if not isinstance(receipt_id, str) or not receipt_id.strip():
                raise InvalidWaybill(
                    f"waybill item needs a non-empty receipt_id, got {receipt_id!r}"
                )
            ledger = self._receipt(receipt_id)
            first = _check_copy_no(raw.get("first"), "first")
            last = _check_copy_no(raw.get("last"), "last")
            if first < 1 or last < first or last > ledger.copies:
                raise InvalidCopyRange(
                    f"copy range [{first}, {last}] is outside receipt "
                    f"{receipt_id!r} copies 1..{ledger.copies}"
                )
            normalized.append((receipt_id, first, last))
        if not normalized:
            raise InvalidWaybill("a waybill must carry at least one copy range")
        normalized.sort()
        for k in range(1, len(normalized)):
            prev, cur = normalized[k - 1], normalized[k]
            if cur[0] == prev[0] and cur[1] <= prev[2]:
                raise InvalidWaybill(
                    f"overlapping copy ranges for receipt {cur[0]!r}: "
                    f"[{prev[1]}, {prev[2]}] and [{cur[1]}, {cur[2]}]"
                )
        return tuple(normalized)

    def _idempotent_replay(self, request_id: str, fingerprint: tuple):
        """Return the stored first result, or raise on conflicting reuse."""
        prior = self._requests.get(request_id)
        if prior is None:
            return None
        prior_fingerprint, result = prior
        if prior_fingerprint != fingerprint:
            raise IdempotencyConflict(
                f"request {request_id!r} was already used with different content"
            )
        return copy.deepcopy(result)

    # ------------------------------------------------------------- waybills
    def create_waybill(
        self,
        sender: str,
        carrier: str,
        recipient: str,
        items,
        request_id: str,
    ) -> dict:
        """Hand copy ranges held by ``sender`` to ``carrier`` for ``recipient``.

        Only copies currently held by the sender may ship; afterwards the
        carrier is responsible until each copy is signed, returned or lost.
        The whole request is rejected if any range is invalid or not held.
        """
        with self._lock:
            sender = _check_party(sender, "sender")
            carrier = _check_party(carrier, "carrier")
            recipient = _check_party(recipient, "recipient")
            request_id = _check_request_id(request_id)
            normalized = self._normalize_items(items)
            fingerprint = ("create_waybill", sender, carrier, recipient, normalized)
            replay = self._idempotent_replay(request_id, fingerprint)
            if replay is not None:
                return replay
            # Validate holdings for every range before touching anything.
            for receipt_id, first, last in normalized:
                ledger = self._receipts[receipt_id]
                for lo, hi, value in ledger.holders.ranges(first, last):
                    if value != (HELD, sender):
                        raise HandoverConflict(
                            f"copies {lo}..{hi} of receipt {receipt_id!r} are "
                            f"{self._describe(value)}, not held by {sender!r}"
                        )
            self._waybill_seq += 1
            waybill_id = f"w{self._waybill_seq}"
            waybill = Waybill(
                waybill_id=waybill_id,
                sender=sender,
                carrier=carrier,
                recipient=recipient,
                created_at=self.clock.now(),
                request_id=request_id,
            )
            for receipt_id, first, last in normalized:
                ledger = self._receipts[receipt_id]
                ledger.holders.assign(first, last, (IN_TRANSIT, waybill_id))
                manifest = waybill.manifest.setdefault(receipt_id, IntervalMap())
                manifest.assign(first, last, True)
            self._waybills[waybill_id] = waybill
            total = sum(last - first + 1 for _, first, last in normalized)
            self._record(
                "waybill_created",
                waybill_id=waybill_id,
                sender=sender,
                carrier=carrier,
                recipient=recipient,
                copies=total,
                items=[list(item) for item in normalized],
            )
            result = self._waybill_result(waybill, total)
            self._requests[request_id] = (fingerprint, result)
            return copy.deepcopy(result)

    def _waybill_result(self, waybill: Waybill, total: int) -> dict:
        return {
            "waybill_id": waybill.waybill_id,
            "sender": waybill.sender,
            "carrier": waybill.carrier,
            "recipient": waybill.recipient,
            "created_at": waybill.created_at,
            "request_id": waybill.request_id,
            "items": [
                {"receipt_id": receipt_id, "first": first, "last": last}
                for receipt_id, first, last in waybill.manifest_items()
            ],
            "copies": total,
        }

    @staticmethod
    def _describe(value) -> str:
        state = value[0]
        if state == HELD:
            return f"held by {value[1]!r}"
        if state == IN_TRANSIT:
            return f"in transit on waybill {value[1]!r}"
        return f"registered lost on waybill {value[1]!r}"

    # ----------------------------------------------------- waybill handling
    def sign(self, waybill_id: str, items, request_id: str) -> dict:
        """Recipient signs for still-pending copies; they become theirs."""
        return self._process(waybill_id, items, request_id, SIGNED)

    def return_to_sender(self, waybill_id: str, items, request_id: str) -> dict:
        """Carrier hands still-pending copies back; the sender holds them."""
        return self._process(waybill_id, items, request_id, RETURNED)

    def register_loss(self, waybill_id: str, items, request_id: str) -> dict:
        """Carrier registers still-pending copies as lost (no holder left)."""
        return self._process(waybill_id, items, request_id, LOST_STATUS)

    def _process(self, waybill_id: str, items, request_id: str, action: str) -> dict:
        with self._lock:
            waybill = self._waybill(waybill_id)
            request_id = _check_request_id(request_id)
            normalized = self._normalize_items(items)
            fingerprint = (action, waybill_id, normalized)
            replay = self._idempotent_replay(request_id, fingerprint)
            if replay is not None:
                return replay
            # Every copy must still be pending on *this* waybill.  Copies
            # already processed (signed / returned / lost) - or never on it -
            # reject the whole request, even if they meanwhile came back to
            # the original sender.
            for receipt_id, first, last in normalized:
                ledger = self._receipts[receipt_id]
                for lo, hi, value in ledger.holders.ranges(first, last):
                    if value != (IN_TRANSIT, waybill_id):
                        raise HandoverConflict(
                            f"copies {lo}..{hi} of receipt {receipt_id!r} are "
                            f"{self._describe(value)}, not pending on waybill "
                            f"{waybill_id!r}"
                        )
            if action == SIGNED:
                new_value = (HELD, waybill.recipient)
            elif action == RETURNED:
                new_value = (HELD, waybill.sender)
            else:
                new_value = (LOST, waybill_id)
            for receipt_id, first, last in normalized:
                ledger = self._receipts[receipt_id]
                ledger.holders.assign(first, last, new_value)
                dispositions = waybill.dispositions.setdefault(
                    receipt_id, IntervalMap()
                )
                dispositions.assign(first, last, action)
            total = sum(last - first + 1 for _, first, last in normalized)
            self._record(
                "waybill_processed",
                waybill_id=waybill_id,
                action=action,
                copies=total,
                items=[list(item) for item in normalized],
            )
            result = {
                "waybill_id": waybill_id,
                "action": action,
                "processed_at": self.clock.now(),
                "request_id": request_id,
                "items": [
                    {"receipt_id": receipt_id, "first": first, "last": last}
                    for receipt_id, first, last in normalized
                ],
                "copies": total,
            }
            if action == SIGNED:
                result["holder"] = waybill.recipient
            elif action == RETURNED:
                result["holder"] = waybill.sender
            else:
                result["carrier"] = waybill.carrier
            self._requests[request_id] = (fingerprint, result)
            return copy.deepcopy(result)

    # -------------------------------------------------------------- queries
    def waybill_view(self, waybill_id: str) -> dict:
        """The waybill's manifest split into pending / signed / returned / lost.

        Ranges are merged: adjacent copies with the same disposition form one
        range.  Copies never processed stay ``pending`` under the original
        carrier's responsibility.
        """
        with self._lock:
            waybill = self._waybill(waybill_id)
            items: List[dict] = []
            summary = {PENDING: 0, SIGNED: 0, RETURNED: 0, LOST_STATUS: 0}
            for receipt_id in sorted(waybill.manifest, key=_receipt_key):
                manifest = waybill.manifest[receipt_id]
                dispositions = waybill.dispositions.get(receipt_id)
                for lo, hi, _ in manifest.items():
                    cursor = lo
                    if dispositions is not None:
                        for dlo, dhi, status in dispositions.ranges(lo, hi):
                            if cursor < dlo:
                                items.append(
                                    self._view_item(receipt_id, cursor, dlo - 1, PENDING)
                                )
                                summary[PENDING] += dlo - cursor
                            items.append(
                                self._view_item(receipt_id, dlo, dhi, status)
                            )
                            summary[status] += dhi - dlo + 1
                            cursor = dhi + 1
                    if cursor <= hi:
                        items.append(
                            self._view_item(receipt_id, cursor, hi, PENDING)
                        )
                        summary[PENDING] += hi - cursor + 1
            return {
                "waybill_id": waybill.waybill_id,
                "sender": waybill.sender,
                "carrier": waybill.carrier,
                "recipient": waybill.recipient,
                "created_at": waybill.created_at,
                "request_id": waybill.request_id,
                "items": items,
                "summary": summary,
            }

    @staticmethod
    def _view_item(receipt_id: str, first: int, last: int, status: str) -> dict:
        return {
            "receipt_id": receipt_id,
            "first": first,
            "last": last,
            "status": status,
        }

    def copies_query(self, receipt_id: str, first: int, last: int) -> dict:
        """Per-copy origin and current responsibility over ``[first, last]``.

        Returns the original outbound (order / plan / version / time), the
        print batch of every page, and merged holder ranges: current holder,
        responsible in-transit waybill + carrier, or the waybill that
        registered the loss.
        """
        with self._lock:
            ledger = self._receipt(receipt_id)
            first = _check_copy_no(first, "first")
            last = _check_copy_no(last, "last")
            if first < 1 or last < first or last > ledger.copies:
                raise InvalidCopyRange(
                    f"copy range [{first}, {last}] is outside receipt "
                    f"{receipt_id!r} copies 1..{ledger.copies}"
                )
            holders: List[dict] = []
            for lo, hi, value in ledger.holders.ranges(first, last):
                holders.append(self._holder_entry(lo, hi, value))
            sources: List[dict] = []
            for page in sorted(ledger.sources):
                for lo, hi, batch_id in ledger.sources[page].ranges(first, last):
                    sources.append(
                        {
                            "page": page,
                            "batch_id": batch_id,
                            "first": lo,
                            "last": hi,
                        }
                    )
            return {
                "receipt_id": receipt_id,
                "order_id": ledger.order_id,
                "plan_id": ledger.plan_id,
                "version_id": ledger.version_id,
                "copies": ledger.copies,
                "shipped_at": ledger.shipped_at,
                "first_holder": ledger.first_holder,
                "first": first,
                "last": last,
                "holders": holders,
                "sources": sources,
            }

    def _holder_entry(self, first: int, last: int, value) -> dict:
        state = value[0]
        if state == HELD:
            return {
                "first": first,
                "last": last,
                "state": HELD,
                "holder": value[1],
                "responsible": value[1],
            }
        waybill = self._waybills[value[1]]
        if state == IN_TRANSIT:
            return {
                "first": first,
                "last": last,
                "state": IN_TRANSIT,
                "waybill_id": waybill.waybill_id,
                "carrier": waybill.carrier,
                "sender": waybill.sender,
                "recipient": waybill.recipient,
                "responsible": waybill.carrier,
            }
        return {
            "first": first,
            "last": last,
            "state": LOST,
            "waybill_id": waybill.waybill_id,
            "carrier": waybill.carrier,
            "responsible": waybill.carrier,
        }

    def receipt_view(self, receipt_id: str) -> dict:
        """Tracking record of one receipt: first holder and full sources."""
        with self._lock:
            ledger = self._receipt(receipt_id)
            sources: List[dict] = []
            for page in sorted(ledger.sources):
                for lo, hi, batch_id in ledger.sources[page].items():
                    sources.append(
                        {
                            "page": page,
                            "batch_id": batch_id,
                            "first": lo,
                            "last": hi,
                        }
                    )
            return {
                "receipt_id": receipt_id,
                "order_id": ledger.order_id,
                "plan_id": ledger.plan_id,
                "version_id": ledger.version_id,
                "copies": ledger.copies,
                "shipped_at": ledger.shipped_at,
                "tracked": True,
                "first_holder": ledger.first_holder,
                "sources": sources,
            }

    def request_result(self, request_id: str) -> Optional[dict]:
        """First successful result recorded for a business request id."""
        with self._lock:
            request_id = _check_request_id(request_id)
            entry = self._requests.get(request_id)
            if entry is None:
                return None
            return copy.deepcopy(entry[1])
