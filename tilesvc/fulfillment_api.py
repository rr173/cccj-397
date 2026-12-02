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
"""

from __future__ import annotations

from typing import Iterable, List, Mapping, Optional, Sequence

from .fulfillment import FulfillmentService
from .publisher import Publisher


class FulfillmentAPI:
    def __init__(self, publisher: Publisher, clock=None) -> None:
        self.service = FulfillmentService(publisher, clock)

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
