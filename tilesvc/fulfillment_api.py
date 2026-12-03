"""Small, callable facade for the paper-album fulfilment service.

`tilesvc.fulfillment.FulfillmentService` is the implementation.  This module
provides a thin, dict-based API for operators / other programs, so the
business operations can be invoked without importing internal classes.

Every method returns plain Python data (dicts / lists), except `ship`, which
returns the receipt mapping as well.

Example
-------
    from tilesvc.clock import ManualClock
    from tilesvc.publisher import Publisher
    from tests.fixtures import build_version_1
    from tilesvc.fulfillment_api import FulfillmentAPI

    clock = ManualClock()
    pub = Publisher(clock)
    v1 = build_version_1(pub)
    api = FulfillmentAPI(pub, clock)
    api.register_batch("b-city", 1, "tile:0/0/0", 50)
    api.register_batch("b-forest", 1, "tile:0/1/0", 50)
    api.place_order("order-7", [1], ["tile:0/0/0", "tile:0/1/0"], 10)
    plan = api.allocate()                       # {'plan_id': 'p1', 'orders': [...]}
    receipt = api.ship(plan["plan_id"], "order-7", 10,
                       {"b-city": 10, "b-forest": 10}, "req-7")

    # printer reconciliation (印厂对账)
    api.register_factory("b-city", "printer-A")
    api.register_factory("b-forest", "printer-A")
    api.register_price_table(0, "printer-A", [(10, 100), (None, 80)])
    bill = api.open_bill(0)                     # None when nothing differs
    api.confirm_bill(bill["bill_id"])           # signs only the listed lines

    # tracked outbound + physical handover ledger (实物交接台账)
    receipt = api.ship_tracked(
        plan["plan_id"], "order-7", 10, {"b-city": 10, "b-forest": 10},
        sources=[
            {"page": "tile:0/0/0", "batch_id": "b-city", "first": 1, "last": 10},
            {"page": "tile:0/1/0", "batch_id": "b-forest", "first": 1, "last": 10},
        ],
        first_holder="warehouse-east",
        request_id="req-8",
    )
    wb = api.create_waybill("warehouse-east", "carrier-1", "store-9",
                            [{"receipt_id": receipt["receipt_id"],
                              "first": 1, "last": 10}], "req-9")
    api.sign_waybill(wb["waybill_id"],
                     [{"receipt_id": receipt["receipt_id"], "first": 1, "last": 6}],
                     "req-10")
    api.waybill(wb["waybill_id"])               # pending / signed ranges
    api.copies_query(receipt["receipt_id"], 1, 10)  # holder + source per copy
"""

from __future__ import annotations

from typing import Iterable, List, Mapping, Optional, Sequence

from .fulfillment import FulfillmentService
from .publisher import Publisher
from .reconciliation import ReconciliationService, week_of


class FulfillmentAPI:
    def __init__(self, publisher: Publisher, clock=None) -> None:
        self.service = FulfillmentService(publisher, clock)
        self.reconciliation = ReconciliationService(self.service)

    # ---- printing ---------------------------------------------------------
    def register_batch(
        self, batch_id: str, version_id: int, page: str, printed: int, note: str = ""
    ) -> dict:
        b = self.service.register_batch(batch_id, version_id, page, printed, note)
        return {
            "batch_id": b.batch_id,
            "version_id": b.version_id,
            "page": b.page,
            "printed": b.printed,
        }

    def quarantine(self, batch_id: str, quantity: int, note: str = "") -> dict:
        q = self.service.quarantine_batch(batch_id, quantity, note)
        return {
            "quarantine_id": q.quarantine_id,
            "batch_id": q.batch_id,
            "quantity": q.quantity,
        }

    def batch_stock(self, batch_id: str) -> dict:
        return self.service.batch_stock(batch_id)

    # ---- orders -----------------------------------------------------------
    def place_order(
        self,
        order_id: str,
        accept_versions: Sequence[int],
        pages: Iterable[str],
        copies: int,
    ) -> dict:
        o = self.service.place_order(order_id, accept_versions, pages, copies)
        return {
            "order_id": o.order_id,
            "accept_versions": list(o.accept_versions),
            "pages": sorted(o.pages),
            "copies": o.copies,
        }

    def order_status(self, order_id: str) -> dict:
        return self.service.order_status(order_id)

    # ---- allocation -------------------------------------------------------
    def allocate(self) -> dict:
        plan = self.service.allocate()
        return {
            "plan_id": plan.plan_id,
            "orders": self.service.allocation_summary(),
            "pending_orders": list(plan.pending_order_ids),
        }

    def plan_status(self, plan_id: str) -> dict:
        return self.service.plan_status(plan_id)

    # ---- outbound ---------------------------------------------------------
    def ship(
        self,
        plan_id: str,
        order_id: str,
        copies: int,
        batch_quantities: Mapping[str, int],
        request_id: str,
    ) -> dict:
        return self.service.ship(
            plan_id, order_id, copies, batch_quantities, request_id
        ).as_dict()

    def shipment_history(
        self, order_id: Optional[str] = None, batch_id: Optional[str] = None
    ) -> List[dict]:
        return self.service.shipment_history(order_id=order_id, batch_id=batch_id)

    def audit_log(self) -> List[dict]:
        return self.service.audit_log()

    # ---- tracked outbound & handover ledger (实物交接台账) -----------------
    def ship_tracked(
        self,
        plan_id: str,
        order_id: str,
        copies: int,
        batch_quantities: Mapping[str, int],
        sources: Sequence[Mapping[str, object]],
        first_holder: str,
        request_id: str,
    ) -> dict:
        """Tracked outbound: whole-album rules plus per-copy binding sources.

        ``sources`` is a list of ``{"page", "batch_id", "first", "last"}``
        closed copy ranges; every required page must cover copies
        ``1..copies`` exactly once and per-batch totals must match
        ``batch_quantities``.  The receipt, the stock consumption and the
        first holder commit atomically.
        """
        receipt = self.service.ship_tracked(
            plan_id,
            order_id,
            copies,
            batch_quantities,
            sources,
            first_holder,
            request_id,
        )
        view = self.service.ledger.receipt_view(receipt.receipt_id)
        return {
            **receipt.as_dict(),
            "tracked": True,
            "first_holder": view["first_holder"],
            "sources": view["sources"],
        }

    def receipt_tracking(self, receipt_id: str) -> dict:
        """First holder and full binding sources of a tracked receipt."""
        return self.service.ledger.receipt_view(receipt_id)

    def create_waybill(
        self,
        sender: str,
        carrier: str,
        recipient: str,
        items: Sequence[Mapping[str, object]],
        request_id: str,
    ) -> dict:
        """Hand copy ranges held by ``sender`` to ``carrier`` for ``recipient``.

        ``items`` is a list of ``{"receipt_id", "first", "last"}`` ranges and
        may span several outbound receipts.  Only copies actually held by the
        sender ship; the carrier is responsible until each copy is signed,
        returned or registered lost.
        """
        return self.service.ledger.create_waybill(
            sender, carrier, recipient, items, request_id
        )

    def sign_waybill(
        self, waybill_id: str, items: Sequence[Mapping[str, object]], request_id: str
    ) -> dict:
        """Recipient signs for still-pending copies of the waybill."""
        return self.service.ledger.sign(waybill_id, items, request_id)

    def return_waybill(
        self, waybill_id: str, items: Sequence[Mapping[str, object]], request_id: str
    ) -> dict:
        """Carrier returns still-pending copies to the sender."""
        return self.service.ledger.return_to_sender(waybill_id, items, request_id)

    def lose_waybill(
        self, waybill_id: str, items: Sequence[Mapping[str, object]], request_id: str
    ) -> dict:
        """Carrier registers still-pending copies as lost (no holder left)."""
        return self.service.ledger.register_loss(waybill_id, items, request_id)

    def waybill(self, waybill_id: str) -> dict:
        """Manifest of the waybill split into pending/signed/returned/lost."""
        return self.service.ledger.waybill_view(waybill_id)

    def copies_query(self, receipt_id: str, first: int, last: int) -> dict:
        """Per-copy origin and current responsibility over a copy range."""
        return self.service.ledger.copies_query(receipt_id, first, last)

    def handover_audit_log(self) -> List[dict]:
        return self.service.ledger.audit_log()

    def handover_request_result(self, request_id: str) -> Optional[dict]:
        """First successful ledger result recorded for a request id."""
        return self.service.ledger.request_result(request_id)

    # ---- printer reconciliation (印厂对账) --------------------------------
    def register_factory(
        self, batch_id: str, factory: str, request_id: Optional[str] = None
    ) -> dict:
        return self.reconciliation.register_factory(batch_id, factory, request_id)

    def register_price_table(
        self,
        week: int,
        factory: str,
        tiers: Sequence[Sequence[int]],
        request_id: Optional[str] = None,
    ) -> dict:
        return self.reconciliation.register_price_table(
            week, factory, tiers, request_id
        )

    def factory_for(self, batch_id: str) -> Optional[str]:
        return self.reconciliation.factory_for(batch_id)

    def week_of(self, t: Optional[float] = None) -> int:
        """Billing week for ``t`` (default: current simulated time)."""
        return week_of(self.service.clock.now() if t is None else t)

    def statement(self, week: int) -> dict:
        return self.reconciliation.statement(week)

    def missing_configuration(self, week: int) -> List[dict]:
        return self.reconciliation.missing_configuration(week)

    def billing_lines(self, week: int) -> List[dict]:
        return self.reconciliation.lines(week)

    def open_bill(self, week: int, request_id: Optional[str] = None) -> Optional[dict]:
        bill = self.reconciliation.open_bill(week, request_id)
        return bill.as_dict() if bill is not None else None

    def pending_bill(self, week: int) -> Optional[dict]:
        bill = self.reconciliation.pending_bill(week)
        return bill.as_dict() if bill is not None else None

    def confirm_bill(self, bill_id: str, request_id: Optional[str] = None) -> dict:
        return self.reconciliation.confirm_bill(bill_id, request_id).as_dict()

    def void_bill(self, bill_id: str, request_id: Optional[str] = None) -> dict:
        return self.reconciliation.void_bill(bill_id, request_id).as_dict()

    def bill(self, bill_id: str) -> dict:
        return self.reconciliation.bill(bill_id).as_dict()

    def bills(self, week: Optional[int] = None) -> List[dict]:
        return [b.as_dict() for b in self.reconciliation.bills(week)]

    def reconciliation_audit_log(self) -> List[dict]:
        return self.reconciliation.audit_log()

    def request_result(self, request_id: str) -> Optional[dict]:
        """Look up the first recorded result of a finance request id."""
        return self.reconciliation.request_result(request_id)

