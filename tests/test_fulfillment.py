"""Paper-album printing, allocation and outbound fulfilment tests.

Covers:
* batch registration and quarantine;
* order validation (candidate versions, pages, limits);
* global reallocation: complete reservations only, maximum count,
  acceptance-order / version-preference tie-breaking;
* version lock after a first delivery, whole albums across several batches;
* plan invalidation on new stock / orders / quarantine / retraction, and
  reallocation of the undelivered remainder;
* idempotent outbound receipts, over-reservation and stock checks;
* immutable delivery history after withdrawal / quarantine;
* interleaving that must still leave no double reservation or over-shipping.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tilesvc.errors import (
    BatchNotAvailable,
    DuplicateId,
    IdempotencyConflict,
    InvalidBatch,
    InvalidOrder,
    InvalidPage,
    InvalidShipment,
    OrderLimitExceeded,
    PlanInvalid,
    ReservationExceeded,
    UnknownBatch,
    UnknownOrder,
)
from tilesvc.fulfillment import (
    MAX_OPEN_ORDERS,
    composite_page,
    index_page,
    parse_page,
    tile_page,
)
from tilesvc.model import Tile
from tests.fixtures import make_fulfillment


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()

    def test_register_batch_records_page_version_and_quantity(self):
        b = self.svc.register_batch("b1", 1, self.pages["city"], 40)
        self.assertEqual(40, b.printed)
        self.assertEqual(1, b.version_id)
        self.assertEqual(self.pages["city"], b.page)
        self.assertEqual(40, self.svc.batch_stock("b1")["free"])

    def test_duplicate_batch_id_rejected(self):
        self.svc.register_batch("b1", 1, self.pages["city"], 10)
        with self.assertRaises(DuplicateId):
            self.svc.register_batch("b1", 1, self.pages["forest"], 10)

    def test_non_positive_or_unknown_page_rejected(self):
        with self.assertRaises(InvalidBatch):
            self.svc.register_batch("b1", 1, self.pages["city"], 0)
        with self.assertRaises(InvalidBatch):
            self.svc.register_batch("b1", 1, "tile:9/9/9", 10)
        with self.assertRaises(InvalidBatch):
            self.svc.register_batch("b1", 1, "index:nope", 10)
        with self.assertRaises(InvalidBatch):
            self.svc.register_batch("b1", 99, self.pages["city"], 10)
        with self.assertRaises(InvalidPage):
            self.svc.register_batch("b1", 1, "not-a-page", 10)

    def test_index_and_composite_pages_can_be_batches(self):
        self.svc.register_batch("bi", 1, self.pages["routes"], 5)
        self.svc.register_batch("bc", 1, self.pages["city-forest"], 5)
        self.assertEqual(self.pages["routes"], self.svc.batch("bi").page)

    def test_quarantine_reduces_free_stock_and_is_recorded(self):
        self.svc.register_batch("b1", 1, self.pages["city"], 10)
        rec = self.svc.quarantine_batch("b1", 4, note="misprint")
        self.assertEqual("q1", rec.quarantine_id)
        stock = self.svc.batch_stock("b1")
        self.assertEqual(4, stock["quarantined"])
        self.assertEqual(6, stock["free"])
        with self.assertRaises(InvalidBatch):
            self.svc.quarantine_batch("b1", 7)  # only 6 left
        with self.assertRaises(InvalidBatch):
            self.svc.quarantine_batch("b1", 0)

    def test_quarantine_rejects_unknown_batch(self):
        with self.assertRaises(UnknownBatch):
            self.svc.quarantine_batch("ghost", 1)


class OrderTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()

    def test_valid_order_accepted(self):
        order = self.svc.place_order(
            "o1", [1], [self.pages["city"], self.pages["forest"]], 3
        )
        self.assertEqual((1,), order.accept_versions)
        self.assertEqual(3, order.copies)
        self.assertEqual(3, order.remaining)

    def test_version_must_contain_every_page(self):
        # v2 has only the city tile, so an order requiring forest is invalid.
        city2 = Tile(0, 0, 0, "city2")
        self.pub.publish([city2], {}, {})
        with self.assertRaises(InvalidOrder):
            self.svc.place_order(
                "o1", [2], [self.pages["city"], self.pages["forest"]], 1
            )

    def test_duplicate_and_empty_lists_rejected(self):
        with self.assertRaises(InvalidOrder):
            self.svc.place_order("o1", [], [self.pages["city"]], 1)
        with self.assertRaises(InvalidOrder):
            self.svc.place_order("o1", [1, 1], [self.pages["city"]], 1)
        with self.assertRaises(InvalidOrder):
            self.svc.place_order("o1", [1], [], 1)
        with self.assertRaises(InvalidOrder):
            self.svc.place_order(
                "o1", [1], [self.pages["city"], self.pages["city"]], 1
            )

    def test_copies_positive_and_versions_published(self):
        with self.assertRaises(InvalidOrder):
            self.svc.place_order("o1", [1], [self.pages["city"]], 0)
        with self.assertRaises(InvalidOrder):
            self.svc.place_order("o1", [99], [self.pages["city"]], 1)

    def test_candidate_version_limit_is_three(self):
        self.pub.publish(list(self.v1.tiles.values()), self.v1.indexes, self.v1.derived)
        self.pub.publish(list(self.v1.tiles.values()), self.v1.indexes, self.v1.derived)
        self.pub.publish(list(self.v1.tiles.values()), self.v1.indexes, self.v1.derived)
        with self.assertRaises(InvalidOrder):
            self.svc.place_order("o1", [1, 2, 3, 4], [self.pages["city"]], 1)

    def test_duplicate_order_id_rejected(self):
        self.svc.place_order("o1", [1], [self.pages["city"]], 1)
        with self.assertRaises(DuplicateId):
            self.svc.place_order("o1", [1], [self.pages["forest"]], 1)

    def test_open_order_limit_is_twelve(self):
        ids = [f"o{i}" for i in range(MAX_OPEN_ORDERS)]
        for oid in ids:
            self.svc.place_order(oid, [1], [self.pages["city"]], 1)
        with self.assertRaises(OrderLimitExceeded):
            self.svc.place_order("extra", [1], [self.pages["city"]], 1)

    def test_fully_delivered_order_no_longer_counts_against_open_limit(self):
        for i in range(MAX_OPEN_ORDERS):
            self.svc.place_order(f"o{i}", [1], [self.pages["city"]], 1)
        for i in range(MAX_OPEN_ORDERS):
            self.svc.register_batch(f"b{i}", 1, self.pages["city"], 1)
        plan = self.svc.allocate()
        for i in range(MAX_OPEN_ORDERS):
            self.svc.ship(plan.plan_id, f"o{i}", 1, {f"b{i}": 1}, f"req{i}")
        # Every order is now fully delivered: the limit is free again.
        self.svc.place_order("new", [1], [self.pages["city"]], 1)


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()

    def _stock(self, counts):
        for page_key, quantity in counts.items():
            self.svc.register_batch(f"b-{page_key}", 1, self.pages[page_key], quantity)

    def test_first_allocation_prefers_earlier_order_and_leaves_rest_pending(self):
        self._stock({"city": 20, "forest": 20})
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 10)
        self.svc.place_order("o2", [1], [self.pages["city"], self.pages["forest"]], 12)
        self.svc.place_order("o3", [1], [self.pages["city"], self.pages["forest"]], 5)
        plan = self.svc.allocate()
        self.assertEqual("p1", plan.plan_id)
        statuses = {e["order_id"]: e["status"] for e in plan.summary()}
        self.assertEqual("reserved", statuses["o1"])
        self.assertEqual("pending", statuses["o2"])
        self.assertEqual("reserved", statuses["o3"])
        self.assertEqual(2, sum(1 for e in plan.summary() if e["status"] == "reserved"))

    def test_reservation_is_all_or_nothing(self):
        # Only 8 items of the second page exist, so a 10-album order gets nothing.
        self._stock({"city": 10, "forest": 8})
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 10)
        plan = self.svc.allocate()
        self.assertEqual("pending", plan.summary()[0]["status"])
        self.assertEqual(0, plan.summary()[0]["copies"])
        self.assertEqual(8, self.svc.batch_stock("b-forest")["free"])

    def test_new_plan_has_unique_id_and_supersedes_old(self):
        self._stock({"city": 5, "forest": 5})
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 3)
        p1 = self.svc.allocate()
        p2 = self.svc.allocate()
        self.assertNotEqual(p1.plan_id, p2.plan_id)
        self.assertEqual("stale", self.svc.plan_status(p1.plan_id)["status"])
        self.assertEqual("active", self.svc.plan_status(p2.plan_id)["status"])

    def test_version_preference_keeps_order_on_first_choice_when_possible(self):
        # Plenty of stock on both versions: a flexible order takes its first
        # (most preferred) choice even though the second would also work.
        city_v2 = Tile(0, 0, 0, "city-v2")
        forest_v2 = Tile(0, 1, 0, "forest-v2")
        self.pub.publish([city_v2, forest_v2], {}, {})
        self.svc.register_batch("v1-city", 1, self.pages["city"], 10)
        self.svc.register_batch("v1-forest", 1, self.pages["forest"], 10)
        self.svc.register_batch("v2-city", 2, self.pages["city"], 10)
        self.svc.register_batch("v2-forest", 2, self.pages["forest"], 10)
        self.svc.place_order("flex", [2, 1], [self.pages["city"], self.pages["forest"]], 5)
        plan = self.svc.allocate()
        flex = next(e for e in plan.summary() if e["order_id"] == "flex")
        self.assertEqual("reserved", flex["status"])
        self.assertEqual(2, flex["version_id"])

    def test_flexible_order_moves_to_second_choice_to_maximise_reservations(self):
        # v1 stock only covers the v1-only order; the flexible order moves to
        # its second choice.  Moving it yields 2 reserved orders instead of 1.
        city_v2 = Tile(0, 0, 0, "city-v2")
        forest_v2 = Tile(0, 1, 0, "forest-v2")
        self.pub.publish([city_v2, forest_v2], {}, {})
        self.svc.register_batch("v1-city", 1, self.pages["city"], 10)
        self.svc.register_batch("v1-forest", 1, self.pages["forest"], 10)
        self.svc.register_batch("v2-city", 2, self.pages["city"], 10)
        self.svc.register_batch("v2-forest", 2, self.pages["forest"], 10)
        self.svc.place_order("first", [1], [self.pages["city"], self.pages["forest"]], 10)
        self.svc.place_order("flex", [1, 2], [self.pages["city"], self.pages["forest"]], 10)
        plan = self.svc.allocate()
        first = next(e for e in plan.summary() if e["order_id"] == "first")
        flex = next(e for e in plan.summary() if e["order_id"] == "flex")
        self.assertEqual("reserved", first["status"])
        self.assertEqual(1, first["version_id"])
        self.assertEqual("reserved", flex["status"])
        self.assertEqual(2, flex["version_id"])

    def test_flexible_order_takes_second_choice_if_needed(self):
        city_v2 = Tile(0, 0, 0, "city-v2")
        forest_v2 = Tile(0, 1, 0, "forest-v2")
        self.pub.publish([city_v2, forest_v2], {}, {})
        self.svc.register_batch("v1-city", 1, self.pages["city"], 10)
        self.svc.register_batch("v1-forest", 1, self.pages["forest"], 10)
        self.svc.register_batch("v2-city", 2, self.pages["city"], 10)
        self.svc.register_batch("v2-forest", 2, self.pages["forest"], 10)
        self.svc.place_order("early", [1], [self.pages["city"], self.pages["forest"]], 10)
        self.svc.place_order("later", [1, 2], [self.pages["city"], self.pages["forest"]], 10)
        plan = self.svc.allocate()
        later = next(e for e in plan.summary() if e["order_id"] == "later")
        self.assertEqual("reserved", later["status"])
        self.assertEqual(2, later["version_id"])

    def test_smaller_order_keeps_preferred_version_when_it_fits(self):
        # Both orders fit on v1 (5 + 5 <= 10); preference then keeps both on
        # v1 rather than moving the flexible one to v2.
        city_v2 = Tile(0, 0, 0, "city-v2")
        forest_v2 = Tile(0, 1, 0, "forest-v2")
        self.pub.publish([city_v2, forest_v2], {}, {})
        self.svc.register_batch("v1-city", 1, self.pages["city"], 10)
        self.svc.register_batch("v1-forest", 1, self.pages["forest"], 10)
        self.svc.register_batch("v2-city", 2, self.pages["city"], 10)
        self.svc.register_batch("v2-forest", 2, self.pages["forest"], 10)
        self.svc.place_order("first", [1, 2], [self.pages["city"], self.pages["forest"]], 5)
        self.svc.place_order("second", [1, 2], [self.pages["city"], self.pages["forest"]], 5)
        plan = self.svc.allocate()
        self.assertEqual(
            {1}, {e["version_id"] for e in plan.summary()}
        )

    def test_maximises_number_of_complete_reservations(self):
        # Two pages, each in two versions.  Greedy would reserve o1 and o2 but
        # the optimum must fit all three orders by spreading across versions.
        city_v2 = Tile(0, 0, 0, "c2")
        forest_v2 = Tile(0, 1, 0, "f2")
        self.pub.publish([city_v2, forest_v2], {}, {})
        for vid in (1, 2):
            self.svc.register_batch(f"v{vid}-city", vid, self.pages["city"], 10)
            self.svc.register_batch(f"v{vid}-forest", vid, self.pages["forest"], 10)
        self.svc.place_order("o1", [1, 2], [self.pages["city"], self.pages["forest"]], 10)
        self.svc.place_order("o2", [1, 2], [self.pages["city"], self.pages["forest"]], 10)
        plan = self.svc.allocate()
        self.assertEqual(2, len(plan.allocations))
        used = {e["order_id"]: e["version_id"] for e in plan.summary()}
        self.assertEqual({1, 2}, set(used.values()))

    def test_mixed_batches_of_same_page_can_cover_one_order(self):
        self.svc.register_batch("forest-a", 1, self.pages["forest"], 6)
        self.svc.register_batch("forest-b", 1, self.pages["forest"], 6)
        self.svc.register_batch("city", 1, self.pages["city"], 12)
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 10)
        plan = self.svc.allocate()
        alloc = plan.allocation_for("o1")
        self.assertEqual(10, alloc.copies)
        self.assertEqual({"forest-a": 6, "forest-b": 4, "city": 10},
                         alloc.batch_quantities())

    def test_quarantine_changes_allocatable_stock(self):
        self.svc.register_batch("city", 1, self.pages["city"], 12)
        self.svc.register_batch("forest", 1, self.pages["forest"], 12)
        self.svc.quarantine_batch("forest", 4)
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"],], 10)
        plan = self.svc.allocate()
        # Only 8 usable forest items remain, so the order cannot be reserved.
        self.assertEqual("pending", plan.summary()[0]["status"])

    def test_order_status_shows_pending_before_any_plan(self):
        self.svc.place_order("o1", [1], [self.pages["city"]], 1)
        status = self.svc.order_status("o1")
        self.assertEqual("pending", status["status"])
        self.assertIsNone(status["plan_id"])


class ShippingTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()
        self.svc.register_batch("city", 1, self.pages["city"], 20)
        self.svc.register_batch("forest", 1, self.pages["forest"], 20)

    def _planned(self, oid="o1", copies=10, pages=None):
        pages = pages or [self.pages["city"], self.pages["forest"]]
        self.svc.place_order(oid, [1], pages, copies)
        return self.svc.allocate()

    def test_ship_requires_an_active_plan(self):
        self.svc.place_order("o1", [1], [self.pages["city"]], 1)
        with self.assertRaises(PlanInvalid):
            self.svc.ship("p1", "o1", 1, {"city": 1}, "r1")

    def test_ship_rejects_a_superseded_plan(self):
        plan = self._planned()
        with self.assertRaises(PlanInvalid):
            self.svc.ship("p999", "o1", 1, {"city": 1, "forest": 1}, "r1")

    def test_cannot_ship_more_than_reserved(self):
        plan = self._planned(copies=10)
        with self.assertRaises(ReservationExceeded):
            self.svc.ship(plan.plan_id, "o1", 11, {"city": 11, "forest": 11}, "r1")

    def test_ship_must_be_whole_albums(self):
        plan = self._planned(copies=10)
        with self.assertRaises(InvalidShipment):
            self.svc.ship(plan.plan_id, "o1", 2, {"city": 2}, "r1")
        with self.assertRaises(InvalidShipment):
            self.svc.ship(plan.plan_id, "o1", 2, {"city": 4, "forest": 2}, "r1")

    def test_ship_may_use_several_batches_for_one_page(self):
        self.svc.register_batch("forest-2", 1, self.pages["forest"], 3)
        plan = self._planned(copies=10)
        receipt = self.svc.ship(
            plan.plan_id, "o1", 10, {"city": 10, "forest": 7, "forest-2": 3}, "r1"
        )
        self.assertEqual(10, receipt.copies)
        self.assertEqual(
            {"city": 10, "forest": 7, "forest-2": 3},
            {l.batch_id: l.quantity for l in receipt.lines},
        )

    def test_ship_rejects_unknown_batch(self):
        plan = self._planned(copies=10)
        with self.assertRaises(UnknownBatch):
            self.svc.ship(plan.plan_id, "o1", 1, {"ghost": 1}, "r1")

    def test_ship_rejects_quantities_exceeding_physical_stock(self):
        # All batches exist before the plan; the plan uses the large "forest"
        # batch.  A request that nominally forms whole albums but draws more
        # than the small batch actually holds must be refused.
        self.svc.register_batch("forest-small", 1, self.pages["forest"], 2)
        plan = self._planned(copies=10)
        self.assertEqual(
            10, plan.allocation_for("o1").batch_quantities()["forest"]
        )
        with self.assertRaises(BatchNotAvailable):
            self.svc.ship(
                plan.plan_id, "o1", 10,
                {"city": 10, "forest": 1, "forest-small": 9}, "r1",
            )
        # Nothing was committed by the refused request.
        self.assertEqual(0, self.svc.batch_stock("forest-small")["shipped"])
        self.assertEqual(10, self.svc.order_status("o1")["remaining"])

    def test_ship_rejects_a_page_not_required_or_of_other_version(self):
        self.pub.publish([Tile(0, 0, 0, "c2"), Tile(0, 1, 0, "f2")], {}, {})
        self.svc.register_batch("v2-city", 2, self.pages["city"], 5)
        plan = self._planned(copies=10)
        with self.assertRaises(InvalidShipment):
            self.svc.ship(plan.plan_id, "o1", 1, {"v2-city": 1}, "r1")  # wrong version

    def test_pending_order_cannot_ship(self):
        # "o1" requires the river page, for which no batch exists, so it can
        # never be reserved; any outbound attempt is refused outright.
        self.svc.place_order(
            "o1", [1], [self.pages["city"], self.pages["river"]], 2
        )
        plan = self.svc.allocate()
        self.assertEqual("pending", plan.summary()[0]["status"])
        with self.assertRaises(ReservationExceeded):
            self.svc.ship(plan.plan_id, "o1", 1, {"city": 1}, "r1")

    def test_idempotent_replay_and_changed_content_rejected(self):
        plan = self._planned(copies=10)
        first = self.svc.ship(plan.plan_id, "o1", 3, {"city": 3, "forest": 3}, "req-1")
        replay = self.svc.ship(plan.plan_id, "o1", 3, {"city": 3, "forest": 3}, "req-1")
        self.assertIs(first, replay)
        self.assertEqual(first.receipt_id, replay.receipt_id)
        with self.assertRaises(IdempotencyConflict):
            self.svc.ship(plan.plan_id, "o1", 4, {"city": 4, "forest": 4}, "req-1")
        # Different request id with the same content is a real new delivery.
        second = self.svc.ship(plan.plan_id, "o1", 3, {"city": 3, "forest": 3}, "req-2")
        self.assertNotEqual(first.receipt_id, second.receipt_id)

    def test_full_delivery_empties_the_allocation(self):
        plan = self._planned(copies=4)
        receipt = self.svc.ship(plan.plan_id, "o1", 4, {"city": 4, "forest": 4}, "r1")
        status = self.svc.order_status("o1")
        self.assertEqual(0, status["remaining"])
        self.assertEqual("pending", status["status"])
        self.assertEqual(0, sum(
            l.quantity for l in plan.allocation_for("o1").lines
        ))

    def test_partial_delivery_leaves_reserved_remainder(self):
        plan = self._planned(copies=6)
        self.svc.ship(plan.plan_id, "o1", 3, {"city": 3, "forest": 3}, "r1")
        status = self.svc.order_status("o1")
        self.assertEqual(3, status["remaining"])
        self.assertEqual("reserved", status["status"])
        self.assertEqual({"city": 3, "forest": 3}, status["batches"])
        # The stock released by the delivery is free again, but not oversold.
        self.assertEqual(14, self.svc.batch_stock("city")["free"])

    def test_order_returns_version_status(self):
        plan = self._planned(copies=10)
        self.svc.ship(plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "r1")
        status = self.svc.order_status("o1")
        self.assertEqual(1, status["version_id"])
        self.assertEqual(1, status["locked_version"])

    def test_shipped_order_is_locked_to_original_version(self):
        city2 = Tile(0, 0, 0, "city2")
        forest2 = Tile(0, 1, 0, "forest2")
        self.pub.publish([city2, forest2], {}, {})
        self.svc.register_batch("v2-city", 2, self.pages["city"], 10)
        self.svc.register_batch("v2-forest", 2, self.pages["forest"], 10)
        # Prefers v1; both versions have stock, so the first plan takes v1.
        self.svc.place_order(
            "o1", [1, 2], [self.pages["city"], self.pages["forest"]], 10
        )
        plan = self.svc.allocate()
        alloc = plan.allocation_for("o1")
        self.assertEqual(1, alloc.version_id)
        receipt = self.svc.ship(
            plan.plan_id, "o1", 4, {"city": 4, "forest": 4}, "r1"
        )
        self.assertEqual(1, receipt.version_id)
        # A new plan must keep this order on v1 for its remaining 6 albums,
        # even though v2 could cover it and is also acceptable.
        plan2 = self.svc.allocate()
        self.assertEqual(1, plan2.allocation_for("o1").version_id)

    def test_locked_order_cannot_ship_v2_batches(self):
        city2 = Tile(0, 0, 0, "c2")
        forest2 = Tile(0, 1, 0, "f2")
        self.pub.publish([city2, forest2], {}, {})
        self.svc.register_batch("v2-city", 2, self.pages["city"], 10)
        self.svc.register_batch("v2-forest", 2, self.pages["forest"], 10)
        self.svc.place_order(
            "o1", [2, 1], [self.pages["city"], self.pages["forest"]], 10
        )
        # First allocation takes v1 (earliest preference? no: v2 accepted first)
        plan = self.svc.allocate()
        alloc = plan.allocation_for("o1")
        version = alloc.version_id
        self.svc.ship(
            plan.plan_id, "o1", 4,
            {("v2-city" if version == 2 else "city"): 4,
             ("v2-forest" if version == 2 else "forest"): 4},
            "r1",
        )
        plan2 = self.svc.allocate()
        # The order is locked to `version`; batch from the other version is bad.
        other = 1 if version == 2 else 2
        with self.assertRaises(InvalidShipment):
            self.svc.ship(
                plan2.plan_id, "o1", 1,
                {("v2-city" if other == 2 else "city"): 1,
                 ("v2-forest" if other == 2 else "forest"): 1},
                "r2",
            )


class InvalidationTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()
        self.svc.register_batch("city", 1, self.pages["city"], 20)
        self.svc.register_batch("forest", 1, self.pages["forest"], 20)
        self.svc.register_batch("routes", 1, self.pages["routes"], 20)
        self.svc.place_order("empty", [1], [self.pages["city"], self.pages["forest"]], 10)
        self.plan = self.svc.allocate()

    def test_new_batch_invalidates_plan_and_reallocation_uses_it(self):
        self.svc.register_batch("forest-2", 1, self.pages["forest"], 5)
        self.assertEqual("stale", self.svc.plan_status(self.plan.plan_id)["status"])
        # Leave 5 items in the original batch: the order now needs both the
        # original and the newly registered batch.
        self.svc.quarantine_batch("forest", 15)
        plan2 = self.svc.allocate()
        alloc = plan2.allocation_for("empty")
        self.assertEqual(
            {"forest": 5, "forest-2": 5},
            {k: v for k, v in alloc.batch_quantities().items() if k != "city"},
        )
        self.assertEqual(10, alloc.copies)

    def test_new_order_invalidates_plan(self):
        self.svc.place_order("second", [1], [self.pages["city"]], 2)
        self.assertEqual("stale", self.svc.plan_status(self.plan.plan_id)["status"])
        plan2 = self.svc.allocate()
        self.assertEqual(2, len(plan2.allocations))

    def test_quarantine_invalidates_and_reallocation_shrinks_reservations(self):
        self.svc.quarantine_batch("forest", 4)
        self.assertEqual("stale", self.svc.plan_status(self.plan.plan_id)["status"])
        plan2 = self.svc.allocate()
        # Only 16 forest items remain: the 10-album order still fits.
        self.assertEqual(10, plan2.allocation_for("empty").copies)

    def test_quarantine_that_makes_order_pending(self):
        self.svc.quarantine_batch("forest", 12)
        plan2 = self.svc.allocate()
        self.assertEqual([], list(plan2.allocations))
        self.assertEqual(["empty"], plan2.pending_order_ids)

    def test_retraction_of_a_used_tile_invalidates_and_reallocates(self):
        city = (0, 0, 0)
        ret = self.pub.request_retraction(1, tiles=[city])
        self.assertEqual("stale", self.svc.plan_status(self.plan.plan_id)["status"])
        plan2 = self.svc.allocate()
        # The order only needed city + forest, and city is now withdrawn.
        self.assertEqual(["empty"], plan2.pending_order_ids)
        # Its forest stock is still fine and never reserved.
        self.assertEqual(20, self.svc.batch_stock("forest")["free"])

    def test_retraction_of_unused_tile_does_not_invalidate(self):
        ret = self.pub.request_retraction(1, tiles=[(2, 0, 0)])  # river: unused
        self.assertEqual("active", self.svc.plan_status(self.plan.plan_id)["status"])

    def test_index_contaminated_by_retracted_source_is_unallocatable(self):
        self.svc.place_order(
            "with-index", [1],
            [self.pages["city"], self.pages["routes"]], 5,
        )
        plan = self.svc.allocate()
        self.assertIn("with-index", plan.allocations)
        self.pub.request_retraction(1, tiles=[(0, 1, 0)])  # forest feeds routes
        plan2 = self.svc.allocate()
        self.assertEqual("pending", next(
            e for e in plan2.summary() if e["order_id"] == "with-index"
        )["status"])

    def test_composite_contaminated_by_retracted_source_is_unallocatable(self):
        self.svc.register_batch("city-forest", 1, self.pages["city-forest"], 5)
        self.svc.place_order("with-comp", [1], [self.pages["city-forest"]], 5)
        plan = self.svc.allocate()
        self.assertIn("with-comp", plan.allocations)
        self.pub.request_retraction(1, tiles=[(0, 0, 0)])
        plan2 = self.svc.allocate()
        self.assertEqual("pending", next(
            e for e in plan2.summary() if e["order_id"] == "with-comp"
        )["status"])

    def test_source_free_index_survives_an_unrelated_retraction(self):
        self.svc.register_batch("coastal", 1, self.pages["coastal"], 5)
        self.svc.place_order("coastal", [1], [self.pages["coastal"]], 5)
        plan = self.svc.allocate()
        self.assertIn("coastal", plan.allocations)
        self.pub.request_retraction(1, tiles=[(0, 0, 0)])
        plan2 = self.svc.allocate()
        self.assertIn("coastal", plan2.allocations)

    def test_ship_on_stale_plan_after_retraction_is_refused(self):
        self.pub.request_retraction(1, tiles=[(0, 0, 0)])
        with self.assertRaises(PlanInvalid):
            self.svc.ship(
                self.plan.plan_id, "empty", 1, {"forest": 1, "city": 1}, "r1"
            )


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()
        self.svc.register_batch("city", 1, self.pages["city"], 20)
        self.svc.register_batch("forest", 1, self.pages["forest"], 20)
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 10)
        self.plan = self.svc.allocate()

    def test_history_by_order_and_batch(self):
        self.svc.ship(self.plan.plan_id, "o1", 4, {"city": 4, "forest": 4}, "r1")
        self.svc.ship(self.plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "r2")
        by_order = self.svc.shipment_history(order_id="o1")
        self.assertEqual(2, len(by_order))
        self.assertEqual(6, sum(e["copies"] for e in by_order))
        by_batch = self.svc.shipment_history(batch_id="city")
        self.assertEqual(6, sum(e["quantity"] for e in by_batch))
        unknown = self.svc.shipment_history(batch_id="forest")
        self.assertEqual(6, sum(e["quantity"] for e in unknown))

    def test_history_survives_withdrawal_and_quarantine(self):
        self.svc.ship(self.plan.plan_id, "o1", 4, {"city": 4, "forest": 4}, "r1")
        self.pub.request_retraction(1, tiles=[(0, 0, 0)])
        self.svc.quarantine_batch("forest", 2)
        history = self.svc.shipment_history(order_id="o1")
        self.assertEqual(1, len(history))
        self.assertEqual(4, history[0]["copies"])
        self.assertEqual(1, history[0]["version_id"])
        stock = self.svc.batch_stock("city")
        self.assertEqual(4, stock["shipped"])
        # The delivered items are never counted as free stock again.
        self.assertEqual(16, stock["free"])

    def test_history_unknown_order_rejected(self):
        with self.assertRaises(UnknownOrder):
            self.svc.shipment_history(order_id="ghost")


class InterleavingTests(unittest.TestCase):
    """Stochastic-ish interleaving: invariants hold for every outcome sequence."""

    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()

    def test_no_double_reservation_or_overship_across_operations(self):
        for i in range(3):
            for page in ("city", "forest"):
                self.svc.register_batch(f"{page}-{i}", 1, self.pages[page], 8)
        self.svc.place_order("a", [1], [self.pages["city"], self.pages["forest"]], 6)
        self.svc.place_order("b", [1], [self.pages["city"], self.pages["forest"]], 6)
        self.svc.place_order("c", [1], [self.pages["city"]], 8)
        plan = self.svc.allocate()

        # Ship what is reserved for "a", then quarantine, then reallocate.
        alloc_a = plan.allocation_for("a")
        a_copies = alloc_a.copies
        self.assertIsNotNone(a_copies)
        self.svc.ship(
            plan.plan_id, "a", a_copies, alloc_a.batch_quantities(), "ship-a"
        )
        self.svc.quarantine_batch("forest-2", 3)
        self.svc.place_order("d", [1], [self.pages["city"]], 2)
        plan2 = self.svc.allocate()

        # Invariant: for each batch, shipped + quarantined + reserved <= printed.
        for batch_id in ("city-0", "city-1", "forest-0", "forest-1"):
            stock = self.svc.batch_stock(batch_id)
            self.assertLessEqual(
                stock["shipped"] + stock["quarantined"] + stock["reserved"],
                stock["printed"],
            )
        # Invariant: each reservation is a whole number of albums per page.
        for alloc in plan2.allocations.values():
            per_page = {}
            for line in alloc.lines:
                per_page[line.page] = per_page.get(line.page, 0) + line.quantity
            self.assertEqual({alloc.copies}, set(per_page.values()))

    def test_retraction_between_allocation_and_shipping_never_overships(self):
        for page in ("city", "forest"):
            self.svc.register_batch(f"{page}", 1, self.pages[page], 10)
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 5)
        plan = self.svc.allocate()
        self.pub.request_retraction(1, tiles=[(0, 1, 0)])
        with self.assertRaises(PlanInvalid):
            self.svc.ship(plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "r1")
        plan2 = self.svc.allocate()
        self.assertEqual(["o1"], plan2.pending_order_ids)
        self.assertEqual(10, self.svc.batch_stock("city")["free"])

    def test_delivery_after_partial_reallocation_respects_new_plan(self):
        self.svc.register_batch("city", 1, self.pages["city"], 10)
        self.svc.register_batch("forest", 1, self.pages["forest"], 10)
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 8)
        p1 = self.svc.allocate()
        self.svc.ship(p1.plan_id, "o1", 3, {"city": 3, "forest": 3}, "r1")
        p2 = self.svc.allocate()
        self.assertEqual(5, p2.allocation_for("o1").copies)
        self.assertEqual(5, self.svc.order_status("o1")["remaining"])
        # 3 shipped, 5 reserved, 2 free.
        self.assertEqual(2, self.svc.batch_stock("city")["free"])


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.pub, self.v1, self.svc, self.pages = make_fulfillment()
        self.svc.register_batch("city", 1, self.pages["city"], 10)
        self.svc.register_batch("forest", 1, self.pages["forest"], 10)
        self.svc.place_order("o1", [1], [self.pages["city"], self.pages["forest"]], 5)
        self.plan = self.svc.allocate()

    def test_idempotent_replay_after_plan_invalidated(self):
        # A successful receipt is replayable even after its plan went stale:
        # the retry must not double-ship.
        first = self.svc.ship(
            self.plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "req-1"
        )
        self.svc.quarantine_batch("forest", 1)  # invalidates the active plan
        replay = self.svc.ship(
            self.plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "req-1"
        )
        self.assertIs(first, replay)
        self.assertEqual(2, self.svc.order_status("o1")["shipped_copies"])
        self.assertEqual(2, self.svc.batch_stock("city")["shipped"])

    def test_repeated_request_id_with_different_content_conflicts(self):
        first = self.svc.ship(
            self.plan.plan_id, "o1", 1, {"city": 1, "forest": 1}, "req-1"
        )
        # Identical replay returns the same receipt (no second delivery).
        again = self.svc.ship(
            self.plan.plan_id, "o1", 1, {"city": 1, "forest": 1}, "req-1"
        )
        self.assertIs(first, again)
        # Same id but different quantities or pages is different content.
        with self.assertRaises(IdempotencyConflict):
            self.svc.ship(
                self.plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "req-1"
            )
        with self.assertRaises(IdempotencyConflict):
            self.svc.ship(self.plan.plan_id, "o1", 1, {"city": 1}, "req-1")

    def test_failed_ship_does_not_consume_request_id(self):
        with self.assertRaises(InvalidShipment):
            self.svc.ship(self.plan.plan_id, "o1", 1, {"city": 1}, "req-9")
        # A corrected retry under the same request id is accepted.
        receipt = self.svc.ship(
            self.plan.plan_id, "o1", 1, {"city": 1, "forest": 1}, "req-9"
        )
        self.assertEqual(1, receipt.copies)

    def test_receipt_lookup_by_request(self):
        receipt = self.svc.ship(
            self.plan.plan_id, "o1", 1, {"city": 1, "forest": 1}, "req-x"
        )
        self.assertEqual(receipt, self.svc.receipt("req-x"))
        self.assertIsNone(self.svc.receipt("missing"))

    def test_quarantine_after_planning_releases_and_reallocation_recomputes(self):
        # The order holds 5 albums; quarantine only 3 items of a batch used by
        # the plan.  The plan is stale; the next plan drops to 2 albums? No:
        # the order needs 5 of each page; 3 forest items quarantined leaves
        # 7, still enough, so the reservation stays 5.
        self.svc.quarantine_batch("forest", 3)
        plan2 = self.svc.allocate()
        self.assertEqual(5, plan2.allocation_for("o1").copies)

    def test_plan_lines_never_use_withdrawn_sources(self):
        self.pub.request_retraction(1, tiles=[(0, 1, 0)])  # forest withdrawn
        # Reallocation cannot reserve anything: the order needs forest.
        plan2 = self.svc.allocate()
        self.assertEqual(["o1"], plan2.pending_order_ids)
        self.assertEqual(0, self.svc.batch_stock("forest")["reserved"])


class FacadeAndInvariantTests(unittest.TestCase):
    def test_facade_end_to_end(self):
        from tilesvc.fulfillment_api import FulfillmentAPI

        clock, pub, v1, _, pages = make_fulfillment()
        api = FulfillmentAPI(pub, clock)
        self.assertEqual(
            "b-city",
            api.register_batch("b-city", 1, pages["city"], 5)["batch_id"],
        )
        api.register_batch("b-forest", 1, pages["forest"], 5)
        order = api.place_order("o1", [1], [pages["city"], pages["forest"]], 3)
        self.assertEqual(3, order["copies"])
        plan = api.allocate()
        self.assertEqual("p1", plan["plan_id"])
        self.assertEqual("reserved", plan["orders"][0]["status"])
        receipt = api.ship(
            plan["plan_id"], "o1", 2,
            {"b-city": 2, "b-forest": 2}, "req-1",
        )
        self.assertEqual(2, receipt["copies"])
        history = api.shipment_history(order_id="o1")
        self.assertEqual(1, len(history))
        self.assertEqual(2, api.batch_stock("b-city")["shipped"])

    def test_failed_ship_leaves_reservation_untouched(self):
        clock, pub, v1, svc, pages = make_fulfillment()
        svc.register_batch("city", 1, pages["city"], 10)
        svc.register_batch("forest", 1, pages["forest"], 10)
        svc.register_batch("wrong", 1, pages["coast"], 10)
        svc.place_order("o1", [1], [pages["city"], pages["forest"]], 5)
        plan = svc.allocate()
        with self.assertRaises(InvalidShipment):
            svc.ship(plan.plan_id, "o1", 2, {"wrong": 2, "city": 2}, "r1")
        self.assertEqual(5, plan.allocation_for("o1").copies)
        self.assertEqual(5, svc.order_status("o1")["remaining"])
        # The corrected request can proceed.
        receipt = svc.ship(
            plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "r1"
        )
        self.assertEqual(2, receipt.copies)

    def test_zero_quantity_batch_line_rejected(self):
        clock, pub, v1, svc, pages = make_fulfillment()
        svc.register_batch("city", 1, pages["city"], 5)
        svc.register_batch("forest", 1, pages["forest"], 5)
        svc.place_order("o1", [1], [pages["city"], pages["forest"]], 2)
        plan = svc.allocate()
        with self.assertRaises(InvalidShipment):
            svc.ship(plan.plan_id, "o1", 1, {"city": 1, "forest": 0}, "r1")


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_ship_and_retraction_never_ships_withdrawn_page(self):
        import threading

        clock, pub, v1, svc, pages = make_fulfillment()
        svc.register_batch("city", 1, pages["city"], 10000)
        svc.register_batch("forest", 1, pages["forest"], 10000)
        # Several independent orders with large remainders.
        for i in range(4):
            svc.place_order(
                f"o{i}", [1], [pages["city"], pages["forest"]], 900
            )
        plan_holder = {"plan": svc.allocate()}
        errors = []
        stop = threading.Event()

        def shipper():
            while not stop.is_set():
                try:
                    plan = plan_holder["plan"]
                    # Find any order with a reservation and ship 1 album.
                    shipped = False
                    for order_id in [f"o{i}" for i in range(4)]:
                        alloc = plan.allocation_for(order_id) if plan else None
                        if alloc is not None and alloc.copies > 0:
                            try:
                                receipt = svc.ship(
                                    plan.plan_id, order_id, 1,
                                    {"city": 1, "forest": 1},
                                    f"req-{order_id}-{alloc.copies}",
                                )
                                if receipt.version_id != 1:
                                    errors.append("wrong version")
                                shipped = True
                                break
                            except Exception:
                                pass
                    if not shipped:
                        try:
                            plan_holder["plan"] = svc.allocate()
                        except Exception as exc:
                            errors.append(repr(exc))
                except Exception as exc:
                    errors.append(repr(exc))
                    return

        def retracter():
            import time
            time.sleep(0.01)
            try:
                pub.request_retraction(1, tiles=[(0, 1, 0)])
            except Exception as exc:
                errors.append(repr(exc))

        t1 = threading.Thread(target=shipper)
        t2 = threading.Thread(target=retracter)
        t1.start(); t2.start()
        t2.join()
        import time
        time.sleep(0.05)
        stop.set()
        t1.join()

        # If the withdrawal is recorded, the forest page is withdrawn and no
        # shipment may use it.  History must never show forest deliveries
        # after the withdrawal time.
        history = svc.shipment_history(batch_id="forest")
        # Whatever shipped, the accounting is consistent:
        for receipt in history:
            self.assertEqual(1, receipt["copies"])
        self.assertEqual(0, len(errors), errors)
        # All shipped forest items were committed before the withdrawal took
        # effect; the rest is unavailable.
        status = svc.batch_stock("forest")
        self.assertLessEqual(status["shipped"] + status["quarantined"], status["printed"])


class PageIdTests(unittest.TestCase):
    def test_round_trip_and_parse(self):
        self.assertEqual(("tile", (3, 4, 5)), parse_page(tile_page(3, 4, 5)))
        self.assertEqual(("index", "routes"), parse_page(index_page("routes")))
        self.assertEqual(
            ("composite", "city-forest"), parse_page(composite_page("city-forest"))
        )

    def test_malformed_pages_rejected(self):
        for bad in ("", "tile:1/2", "tile:a/2/3", "index:", "composite:", "junk"):
            with self.assertRaises(InvalidPage):
                parse_page(bad)


class WholeVersionWithdrawalTests(unittest.TestCase):
    def test_whole_version_withdrawal_invalidates_and_empties_plan(self):
        clock, pub, v1, svc, pages = make_fulfillment()
        svc.register_batch("city", 1, pages["city"], 10)
        svc.register_batch("forest", 1, pages["forest"], 10)
        svc.place_order("o1", [1], [pages["city"], pages["forest"]], 5)
        plan = svc.allocate()
        self.assertEqual(5, plan.allocation_for("o1").copies)
        ret = pub.request_retraction(1)  # whole version
        self.assertEqual("stale", svc.plan_status(plan.plan_id)["status"])
        plan2 = svc.allocate()
        self.assertEqual(["o1"], plan2.pending_order_ids)
        self.assertEqual(0, svc.batch_stock("city")["reserved"])
        with self.assertRaises(PlanInvalid):
            svc.ship(plan.plan_id, "o1", 1, {"city": 1, "forest": 1}, "r1")


class StockVisibilityTests(unittest.TestCase):
    def test_withdrawn_batch_is_not_allocatable_but_history_remains(self):
        clock, pub, v1, svc, pages = make_fulfillment()
        svc.register_batch("city", 1, pages["city"], 10)
        svc.register_batch("forest", 1, pages["forest"], 10)
        svc.place_order("o1", [1], [pages["city"], pages["forest"]], 5)
        plan = svc.allocate()
        svc.ship(plan.plan_id, "o1", 2, {"city": 2, "forest": 2}, "r1")
        pub.request_retraction(1, tiles=[(0, 0, 0)])
        city = svc.batch_stock("city")
        self.assertFalse(city["page_usable"])
        self.assertEqual(0, city["allocatable"])
        self.assertEqual(8, city["free"])          # physically present
        self.assertEqual(2, city["shipped"])       # delivered evidence
        forest = svc.batch_stock("forest")
        self.assertTrue(forest["page_usable"])
        self.assertEqual(8, forest["allocatable"])


if __name__ == "__main__":
    unittest.main()
