"""Printer reconciliation and tiered billing (印厂对账).

The album operator pays printers for the printed pages *actually used* for
outbound deliveries.  Within one billing week a printer's used quantity
reaches a contracted tier, and every further page is charged at the lower
unit price.  Finance sometimes learns about a batch re-assignment or a
corrected price table only after a statement has been signed, and must then
collect or pay back the difference exactly.

Model
-----
* **weeks** - from the simulated clock: consecutive blocks of ``WEEK_SECONDS``
  (604800 s = 7 days) starting at second 0.  The outbound receipt's
  ``shipped_at`` decides the week; the week index is
  ``floor(shipped_at / WEEK_SECONDS)``.
* **printer registration** - an existing print batch is attributed to one
  printer (印刷厂).  A weekly price table may be registered for a printer; it
  covers every page type.  Either can be corrected at any time.
* **billing** - only lines of *successfully committed* outbound receipts
  count.  Reserved / quarantined items never do, and a later withdrawal of
  tiles never removes already-incurred usage.  Within one printer-week the
  usage is ordered by actual delivery time, then by batch id ascending
  within one receipt.  A line crossing a tier boundary is charged per tier
  on the actual quantity in each tier.
* **corrections** - re-assigning a batch charges all its outbound lines under
  the new printer; correcting a price table recomputes the affected week.
  Either correction can move other lines into a different tier, so the whole
  printer-week is re-priced.
* **statements** - per week, listing every printer with a change in that
  week (even a zero net, as long as some line still needs a difference).  A
  week missing a printer / price table for an outbound line reports those
  lines and refuses to open a new bill until configured.
* **statements are per line and printer** - a batch moved from printer A to
  printer B leaves A with a negative reversal line for what was already
  signed, and B with the correct new charge; every other line of the week is
  re-priced under its (possibly new) tier.
* **signed amounts** - confirmation records exactly the differences listed on
  the pending bill as signed.  Later queries / bills show only the still
  unsigned difference.  Voiding records nothing; the bill stays queryable.
* **request ids** - every finance operation is idempotent by business request
  id; identical replay returns the first result, a reused id with different
  content is rejected.  All operations are serialised by one lock in receipt
  order; a query never sees a partly-signed bill, and a replay never signs
  twice.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .errors import (
    BillNotPending,
    BillPending,
    IdempotencyConflict,
    InvalidFactory,
    InvalidPriceSchedule,
    InvalidWeek,
    MissingConfiguration,
    ReconciliationError,
    UnknownBatch,
    UnknownBill,
)
from .fulfillment import FulfillmentService

WEEK_SECONDS = 604800  # exactly 7 days


# --------------------------------------------------------------- helpers
def week_of(t: float) -> int:
    """Billing week index for a simulated-clock instant (0-based)."""
    return int(float(t) // WEEK_SECONDS)


def _check_week(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidWeek(f"week must be a non-negative integer, got {value!r}")
    return value


def _check_factory(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidFactory(f"factory must be a non-empty string, got {value!r}")
    return value


def _check_request_id(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReconciliationError(
            f"request_id must be a non-empty string, got {value!r}"
        )
    return value


def _check_tiers(tiers) -> Tuple[Tuple[int, int], ...]:
    """Validate / normalise a tiered price table.

    ``tiers`` is a non-empty sequence of ``(cumulative_quantity, unit_cents)``.
    The cumulative quantity of every non-final tier is its inclusive upper
    bound; the last tier has no upper bound (its threshold is ignored).  Every
    non-final boundary must be strictly increasing and each unit price a
    non-negative integer number of cents.
    """
    if isinstance(tiers, (str, bytes)) or not isinstance(tiers, Sequence):
        raise InvalidPriceSchedule(
            "tiers must be a sequence of (cumulative_quantity, unit_cents) pairs"
        )
    if not tiers:
        raise InvalidPriceSchedule("a price table must have at least one tier")
    parsed: List[Tuple[object, int]] = []
    for index, entry in enumerate(tiers):
        if (
            isinstance(entry, (str, bytes))
            or not isinstance(entry, Sequence)
            or len(entry) != 2
        ):
            raise InvalidPriceSchedule(f"malformed tier {entry!r}")
        upto, price = entry
        if index == len(tiers) - 1:
            # The final tier is unbounded: ``None`` (or any value) is
            # accepted and ignored when pricing.
            if upto is not None and (
                isinstance(upto, bool) or not isinstance(upto, int)
            ):
                raise InvalidPriceSchedule(
                    f"final tier cumulative quantity must be None or an integer, "
                    f"got {upto!r}"
                )
        else:
            if (
                isinstance(upto, bool)
                or not isinstance(upto, int)
                or upto <= 0
            ):
                raise InvalidPriceSchedule(
                    f"every non-final tier needs a positive cumulative quantity, "
                    f"got {upto!r}"
                )
        if isinstance(price, bool) or not isinstance(price, int) or price < 0:
            raise InvalidPriceSchedule(
                f"tier unit cents must be a non-negative integer, got {price!r}"
            )
        parsed.append((upto, price))
    for index in range(len(parsed) - 2):
        if parsed[index + 1][0] <= parsed[index][0]:
            raise InvalidPriceSchedule(
                "tier cumulative quantities must strictly increase"
            )
    parsed[-1] = (None, parsed[-1][1])
    return tuple(parsed)


def _price_quantity(
    tiers: Tuple[Tuple[object, int], ...], quantity: int, start: int = 0
) -> Tuple[int, List[dict]]:
    """Price ``quantity`` pages starting after ``start`` already-used pages.

    Tier boundaries are cumulative positions within the printer-week, so a
    line that crosses a boundary pays that tier's price for the pages actually
    inside it.  Returns ``(total_cents, breakdown)``.
    """
    total = 0
    parts: List[dict] = []
    end = start + quantity
    previous = 0
    for index, (upto, unit) in enumerate(tiers):
        last = index == len(tiers) - 1
        hi = end if (last or upto is None) else upto
        lo = previous + 1
        seg_lo = max(lo, start + 1)
        seg_hi = min(hi, end)
        if seg_lo <= seg_hi:
            count = seg_hi - seg_lo + 1
            amount = count * unit
            total += amount
            parts.append(
                {
                    "tier": index,
                    "quantity": count,
                    "unit_cents": unit,
                    "amount_cents": amount,
                }
            )
        previous = hi
        if not (last or upto is None) and end <= hi:
            break
    return total, parts


# ------------------------------------------------------------- data model
@dataclass(frozen=True)
class FactoryAttribution:
    batch_id: str
    factory: str


@dataclass(frozen=True)
class PriceSchedule:
    week: int
    factory: str
    tiers: Tuple[Tuple[int, int], ...]


@dataclass(frozen=True)
class _Line:
    """One outbound line (batch × quantity) of one receipt."""

    receipt_id: str
    receipt_no: int
    batch_id: str
    page: str
    quantity: int
    shipped_at: float
    week: int


@dataclass(frozen=True)
class BillLine:
    """One reconciliation line, identified by printer + outbound line."""

    factory: str
    receipt_id: str
    batch_id: str
    page: str
    quantity: int
    week_quantity: int  # cumulative quantity through this line in the week
    amount_cents: int  # current price for this line under this printer
    signed_cents: int  # already signed for this line under this printer
    difference_cents: int  # amount_cents - signed_cents
    tiers: Tuple[dict, ...] = ()

    def as_dict(self) -> dict:
        return {
            "factory": self.factory,
            "receipt_id": self.receipt_id,
            "batch_id": self.batch_id,
            "page": self.page,
            "quantity": self.quantity,
            "week_quantity": self.week_quantity,
            "amount_cents": self.amount_cents,
            "signed_cents": self.signed_cents,
            "difference_cents": self.difference_cents,
            "tiers": list(self.tiers),
        }


@dataclass
class Bill:
    """A weekly reconciliation bill (at most one pending per week)."""

    bill_id: str
    week: int
    created_at: float
    request_id: str
    lines: Tuple[BillLine, ...]
    changed_factories: Tuple[str, ...]
    status: str = "pending"  # pending | confirmed | voided
    confirmed_at: Optional[float] = None

    def as_dict(self) -> dict:
        return {
            "bill_id": self.bill_id,
            "week": self.week,
            "created_at": self.created_at,
            "request_id": self.request_id,
            "status": self.status,
            "confirmed_at": self.confirmed_at,
            "changed_factories": list(self.changed_factories),
            "lines": [line.as_dict() for line in self.lines],
            "total_difference_cents": sum(
                line.difference_cents for line in self.lines
            ),
        }


# ---------------------------------------------------------------- service
class ReconciliationService:
    """Printer attribution, tiered pricing, weekly bills and corrections."""

    def __init__(self, fulfillment: FulfillmentService) -> None:
        self.fulfillment = fulfillment
        self.clock = fulfillment.clock
        self._lock = threading.RLock()
        self._attributions: Dict[str, FactoryAttribution] = {}
        self._price_tables: Dict[Tuple[int, str], PriceSchedule] = {}
        # signed amount per (week, factory, receipt_id, batch_id)
        self._signed: Dict[Tuple[int, str, str, str], int] = {}
        # page / quantity of signed lines, for reversal-only statements
        self._signed_meta: Dict[Tuple[int, str, str, str], Tuple[str, int]] = {}
        self._bills: Dict[str, Bill] = {}
        self._week_bill: Dict[int, str] = {}
        self._bill_seq = 0
        self._audit: List[dict] = []
        self._request_fingerprints: Dict[str, tuple] = {}

    # ----------------------------------------------------------- auditing
    def audit_log(self) -> List[dict]:
        with self._lock:
            return [dict(entry) for entry in self._audit]

    def _record(self, event: str, **fields) -> None:
        self._audit.append(
            {"seq": len(self._audit) + 1, "event": event, "at": self.clock.now(), **fields}
        )

    def current_week(self) -> int:
        """Billing week of the current simulated time."""
        with self._lock:
            return week_of(self.clock.now())

    # ------------------------------------------------ attribution / tables
    def register_factory(
        self, batch_id: str, factory: str, request_id: Optional[str] = None
    ) -> dict:
        """Attribute one existing print batch to a printer (a correction)."""
        with self._lock:
            return self._idempotent(
                request_id,
                ("register_factory", batch_id, factory),
                lambda: self._do_register_factory(batch_id, factory),
            )

    def _do_register_factory(self, batch_id: str, factory: str) -> dict:
        factory = _check_factory(factory)
        try:
            self.fulfillment.batch(batch_id)
        except UnknownBatch as exc:
            raise UnknownBatch(str(exc)) from None
        previous = self._attributions.get(batch_id)
        before = previous.factory if previous is not None else None
        self._attributions[batch_id] = FactoryAttribution(
            batch_id=batch_id, factory=factory
        )
        self._record(
            "factory_registered", batch_id=batch_id, factory=factory, before=before
        )
        return {"batch_id": batch_id, "factory": factory, "previous_factory": before}

    def register_price_table(
        self,
        week,
        factory: str,
        tiers: Sequence[Tuple[int, int]],
        request_id: Optional[str] = None,
    ) -> dict:
        """Register / correct a printer's tiered table for one billing week."""
        with self._lock:
            return self._idempotent(
                request_id,
                (
                    "register_price_table",
                    _check_week(week),
                    _check_factory(factory),
                    _check_tiers(tiers),
                ),
                lambda: self._do_register_price_table(week, factory, tiers),
            )

    def _do_register_price_table(self, week, factory, tiers) -> dict:
        week = _check_week(week)
        factory = _check_factory(factory)
        parsed = _check_tiers(tiers)
        previous = self._price_tables.get((week, factory))
        self._price_tables[(week, factory)] = PriceSchedule(
            week=week, factory=factory, tiers=parsed
        )
        self._record(
            "price_table_registered",
            week=week,
            factory=factory,
            tiers=[list(t) for t in parsed],
            before=[list(t) for t in previous.tiers] if previous is not None else None,
        )
        return {
            "week": week,
            "factory": factory,
            "tiers": [list(t) for t in parsed],
            "previous_tiers": (
                [list(t) for t in previous.tiers] if previous is not None else None
            ),
        }

    def factory_for(self, batch_id: str) -> Optional[str]:
        with self._lock:
            entry = self._attributions.get(batch_id)
            return entry.factory if entry is not None else None

    def price_table(self, week, factory: str) -> Optional[PriceSchedule]:
        with self._lock:
            return self._price_tables.get((_check_week(week), factory))

    # ----------------------------------------------------------- pricing
    def _lines(self) -> List[_Line]:
        """Every outbound line of every committed receipt, in billing order.

        Billing order is: week, actual delivery time, receipt acceptance
        order; within one receipt, batch id ascending.
        """
        lines: List[_Line] = []
        for receipt in self.fulfillment.receipts():
            week = week_of(receipt.shipped_at)
            receipt_no = int(receipt.receipt_id[1:])
            for line in sorted(receipt.lines, key=lambda l: l.batch_id):
                lines.append(
                    _Line(
                        receipt_id=receipt.receipt_id,
                        receipt_no=receipt_no,
                        batch_id=line.batch_id,
                        page=line.page,
                        quantity=line.quantity,
                        shipped_at=receipt.shipped_at,
                        week=week,
                    )
                )
        lines.sort(
            key=lambda l: (l.week, l.shipped_at, l.receipt_no, l.batch_id)
        )
        return lines

    def _week_lines(self, week: int) -> List[_Line]:
        return [line for line in self._lines() if line.week == week]

    def _missing_for_week(self, week: int) -> List[dict]:
        missing: List[dict] = []
        for line in self._week_lines(week):
            factory = self.factory_for(line.batch_id)
            missing_factory = factory is None
            missing_table = factory is not None and (
                (week, factory) not in self._price_tables
            )
            if missing_factory or missing_table:
                missing.append(
                    {
                        "week": week,
                        "receipt_id": line.receipt_id,
                        "batch_id": line.batch_id,
                        "page": line.page,
                        "quantity": line.quantity,
                        "shipped_at": line.shipped_at,
                        "factory": factory,
                        "missing": "factory" if missing_factory else "price_table",
                    }
                )
        return missing

    def _price_week(self, week: int) -> Tuple[List[BillLine], List[str]]:
        """Price every outbound line of one week under current configuration."""
        lines = self._week_lines(week)
        by_factory: Dict[str, List[_Line]] = {}
        for line in lines:
            factory = self.factory_for(line.batch_id)
            if factory is not None:
                by_factory.setdefault(factory, []).append(line)
        priced: List[BillLine] = []
        changed: set = set()
        for factory in sorted(by_factory):
            schedule = self._price_tables.get((week, factory))
            if schedule is None:
                continue
            cumulative = 0
            for line in by_factory[factory]:
                amount, parts = _price_quantity(
                    schedule.tiers, line.quantity, start=cumulative
                )
                cumulative += line.quantity
                signed = self._signed.get(
                    (week, factory, line.receipt_id, line.batch_id), 0
                )
                difference = amount - signed
                if difference != 0:
                    changed.add(factory)
                priced.append(
                    BillLine(
                        factory=factory,
                        receipt_id=line.receipt_id,
                        batch_id=line.batch_id,
                        page=line.page,
                        quantity=line.quantity,
                        week_quantity=cumulative,
                        amount_cents=amount,
                        signed_cents=signed,
                        difference_cents=difference,
                        tiers=tuple(parts),
                    )
                )
        # Signed amounts recorded under a printer the line has since left must
        # be reversed on that old printer (amount 0, difference negative).
        current_factory = {
            (line.receipt_id, line.batch_id): self.factory_for(line.batch_id)
            for line in lines
        }
        reversals: Dict[str, List[BillLine]] = {}
        for (signed_week, factory, receipt_id, batch_id), amount in self._signed.items():
            if signed_week != week or amount == 0:
                continue
            if current_factory.get((receipt_id, batch_id)) == factory:
                continue  # still charged under the same printer: no reversal
            page, quantity = self._signed_meta.get(
                (signed_week, factory, receipt_id, batch_id), ("", 0)
            )
            reversals.setdefault(factory, []).append(
                BillLine(
                    factory=factory,
                    receipt_id=receipt_id,
                    batch_id=batch_id,
                    page=page,
                    quantity=quantity,
                    week_quantity=0,
                    amount_cents=0,
                    signed_cents=amount,
                    difference_cents=-amount,
                )
            )
        for factory, items in reversals.items():
            items.sort(key=lambda l: (int(l.receipt_id[1:]), l.batch_id))
            priced.extend(items)
            changed.add(factory)
        return priced, sorted(changed)

    # ---------------------------------------------------------- statements
    def statement(self, week) -> dict:
        """Every actual outbound line of ``week``: current price, signed, due.

        Also reports lines missing a printer / price table, and whether a new
        bill may currently be opened for the week.
        """
        with self._lock:
            return self._statement(week)

    def _statement(self, week) -> dict:
        week = _check_week(week)
        missing = self._missing_for_week(week)
        priced, changed = self._price_week(week)
        factories: Dict[str, dict] = {}
        for line in priced:
            entry = factories.setdefault(
                line.factory,
                {
                    "factory": line.factory,
                    "lines": [],
                    "amount_cents": 0,
                    "signed_cents": 0,
                    "difference_cents": 0,
                },
            )
            entry["lines"].append(line.as_dict())
            entry["amount_cents"] += line.amount_cents
            entry["signed_cents"] += line.signed_cents
            entry["difference_cents"] += line.difference_cents
        return {
            "week": week,
            "start": week * WEEK_SECONDS,
            "end": (week + 1) * WEEK_SECONDS,
            "missing": missing,
            "can_open_bill": not missing,
            "changed_factories": changed,
            "factories": sorted(factories.values(), key=lambda f: f["factory"]),
        }

    def missing_configuration(self, week) -> List[dict]:
        with self._lock:
            return self._missing_for_week(_check_week(week))

    def lines(self, week) -> List[dict]:
        """Current price / signed / difference of every outbound line."""
        with self._lock:
            return [line.as_dict() for line in self._price_week(_check_week(week))[0]]

    def changes(self, week) -> dict:
        """Changed printers and per-line differences of one week."""
        with self._lock:
            return self._statement(week)

    # --------------------------------------------------------------- bills
    def pending_bill(self, week) -> Optional[Bill]:
        with self._lock:
            return self._pending_bill_for(_check_week(week))

    def _pending_bill_for(self, week: int) -> Optional[Bill]:
        bill_id = self._week_bill.get(week)
        if bill_id is None:
            return None
        bill = self._bills[bill_id]
        return bill if bill.status == "pending" else None

    def open_bill(self, week, request_id: Optional[str] = None) -> Optional[Bill]:
        """Open the week's pending bill, or ``None`` when nothing differs.

        Raises :class:`MissingConfiguration` while any outbound line of the
        week lacks a printer or a price table; the week may not open a new
        bill then.
        """
        with self._lock:
            return self._idempotent(
                request_id,
                ("open_bill", _check_week(week)),
                lambda: self._do_open_bill(week, request_id),
            )

    def _do_open_bill(self, week, request_id: Optional[str] = None) -> Optional[Bill]:
        week = _check_week(week)
        missing = self._missing_for_week(week)
        if missing:
            raise MissingConfiguration(week, missing)
        pending = self._pending_bill_for(week)
        if pending is not None:
            raise BillPending(
                f"week {week} already has pending bill {pending.bill_id!r}"
            )
        priced, changed = self._price_week(week)
        if not changed:
            return None
        lines = tuple(line for line in priced if line.difference_cents != 0)
        self._bill_seq += 1
        bill = Bill(
            bill_id=f"bill{self._bill_seq}",
            week=week,
            created_at=self.clock.now(),
            request_id=request_id or "",
            lines=lines,
            changed_factories=tuple(changed),
        )
        self._bills[bill.bill_id] = bill
        self._week_bill[week] = bill.bill_id
        self._record(
            "bill_opened",
            bill_id=bill.bill_id,
            week=week,
            factories=list(bill.changed_factories),
            total_difference_cents=sum(l.difference_cents for l in lines),
            lines={f"{l.receipt_id}/{l.batch_id}": l.difference_cents for l in lines},
        )
        return bill

    def confirm_bill(self, bill_id: str, request_id: Optional[str] = None) -> Bill:
        """Sign exactly the differences listed on this pending bill."""
        with self._lock:
            return self._idempotent(
                request_id, ("confirm_bill", bill_id),
                lambda: self._do_confirm_bill(bill_id),
            )

    def _require_pending(self, bill_id: str) -> Bill:
        try:
            bill = self._bills[bill_id]
        except KeyError:
            raise UnknownBill(f"unknown reconciliation bill {bill_id!r}") from None
        if bill.status != "pending":
            raise BillNotPending(bill.bill_id, bill.status)
        return bill

    def _do_confirm_bill(self, bill_id: str) -> Bill:
        bill = self._require_pending(bill_id)
        for line in bill.lines:
            key = (bill.week, line.factory, line.receipt_id, line.batch_id)
            self._signed[key] = self._signed.get(key, 0) + line.difference_cents
            self._signed_meta[key] = (line.page, line.quantity)
        bill.status = "confirmed"
        bill.confirmed_at = self.clock.now()
        self._record(
            "bill_confirmed",
            bill_id=bill.bill_id,
            week=bill.week,
            total_difference_cents=sum(l.difference_cents for l in bill.lines),
        )
        return bill

    def void_bill(self, bill_id: str, request_id: Optional[str] = None) -> Bill:
        """Void a pending bill; nothing is signed and the bill stays viewable."""
        with self._lock:
            return self._idempotent(
                request_id, ("void_bill", bill_id),
                lambda: self._do_void_bill(bill_id),
            )

    def _do_void_bill(self, bill_id: str) -> Bill:
        bill = self._require_pending(bill_id)
        bill.status = "voided"
        if self._week_bill.get(bill.week) == bill.bill_id:
            del self._week_bill[bill.week]
        self._record("bill_voided", bill_id=bill.bill_id, week=bill.week)
        return bill

    def bill(self, bill_id: str) -> Bill:
        with self._lock:
            try:
                return self._bills[bill_id]
            except KeyError:
                raise UnknownBill(f"unknown reconciliation bill {bill_id!r}") from None

    def bills(self, week: Optional[int] = None) -> List[Bill]:
        with self._lock:
            if week is not None:
                week = _check_week(week)
            return [
                bill
                for bill in sorted(
                    self._bills.values(), key=lambda b: int(b.bill_id[4:])
                )
                if week is None or bill.week == week
            ]

    # ---------------------------------------------------------- idempotency
    def _idempotent(self, request_id, fingerprint: tuple, action):
        """Run ``action`` once per business request id.

        A replay with identical content returns the first result object; a
        reused id with different content raises :class:`IdempotencyConflict`.
        """
        if request_id is None:
            return action()
        request_id = _check_request_id(request_id)
        prior = self._request_fingerprints.get(request_id)
        if prior is not None:
            prior_fingerprint, result = prior
            if prior_fingerprint != fingerprint:
                raise IdempotencyConflict(
                    f"request {request_id!r} was already used with different content"
                )
            return result
        result = action()
        self._request_fingerprints[request_id] = (fingerprint, result)
        return result

    def request_result(self, request_id: str) -> Optional[dict]:
        """First result recorded for a business request id, if any.

        Lets finance look up the original outcome of a request without
        re-sending it.  Returns ``None`` for an unknown id.
        """
        with self._lock:
            request_id = _check_request_id(request_id)
            entry = self._request_fingerprints.get(request_id)
            if entry is None:
                return None
            _fingerprint, result = entry
            return self._result_dict(result)

    @staticmethod
    def _result_dict(result) -> dict:
        if isinstance(result, Bill):
            return result.as_dict()
        if result is None:
            return {"bill": None}
        if isinstance(result, dict):
            return dict(result)
        return {"result": result}
