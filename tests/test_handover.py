"""Physical handover ledger (实物交接台账) tests.

Covers:
* the interval map: merge / split / clip mechanics that keep cost
  proportional to the number of intervals, never to the copy count;
* tracked outbound (可追踪出库): existing order / reservation / whole-album
  rules reused, exact per-page source coverage, batch-page correspondence,
  declared totals, atomic commit of stock + receipt + first holder,
  idempotent replay and conflict rejection;
* untracked receipts: history stays queryable but there are no copy records
  and none can be fabricated from totals;
* waybills (运单): held-only shipping, multi-receipt manifests, partial
  signing / returns / loss registration, old waybills unable to reprocess
  copies, whole-request rejection when any range is invalid, idempotency;
* queries: waybill manifest by status, per-copy origin and responsibility,
  adjacent copies with equal state / source merged;
* scale: tens of millions of copies stay interval-priced;
* integration: withdrawal and quarantine never rewrite handover facts,
  printer reconciliation bills tracked receipts, concurrent handovers
  serialise with no copy on two waybills.
"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tilesvc.errors import (
    HandoverConflict,
    IdempotencyConflict,
    InvalidCopyRange,
    InvalidShipment,
    InvalidSource,
    InvalidWaybill,
    PlanInvalid,
    ReservationExceeded,
    UnknownWaybill,
    UntrackedReceipt,
)
from tilesvc.fulfillment_api import FulfillmentAPI
from tilesvc.handover import IntervalMap
from tests.fixtures import make_fulfillment


# ------------------------------------------------------------- interval map
class IntervalMapTests(unittest.TestCase):
    def test_assign_and_lookup(self):
        m = IntervalMap()
        m.assign(1, 10, "a")
        self.assertEqual([(1, 10, "a")], m.items())
        self.assertEqual("a", m.value_at(1))
        self.assertEqual("a", m.value_at(10))
        self.assertIsNone(m.value_at(0))
        self.assertIsNone(m.value_at(11))

    def test_adjacent_equal_values_merge(self):
        m = IntervalMap()
        m.assign(1, 10, "a")
        m.assign(11, 20, "a")
        self.assertEqual([(1, 20, "a")], m.items())
        m.assign(5, 15, "b")
        self.assertEqual([(1, 4, "a"), (5, 15, "b"), (16, 20, "a")], m.items())

    def test_assign_bridges_equal_neighbours(self):
        m = IntervalMap()
        m.assign(1, 4, "a")
        m.assign(10, 15, "a")
        m.assign(5, 9, "a")
        self.assertEqual([(1, 15, "a")], m.items())

    def test_overwrite_straddling_interval_keeps_remainders(self):
        m = IntervalMap()
        m.assign(1, 100, "a")
        m.assign(40, 60, "b")
        self.assertEqual([(1, 39, "a"), (40, 60, "b"), (61, 100, "a")], m.items())
        m.assign(40, 60, "a")
        self.assertEqual([(1, 100, "a")], m.items())

    def test_ranges_clips_to_query_window(self):
        m = IntervalMap()
        m.assign(1, 10, "a")
        m.assign(20, 30, "b")
        self.assertEqual([(5, 10, "a"), (20, 25, "b")], list(m.ranges(5, 25)))
        self.assertEqual([], list(m.ranges(11, 19)))

    def test_matches_naive_model_under_random_ops(self):
        import random

        rng = random.Random(20261203)
        m = IntervalMap()
        model = {}
        for _ in range(400):
            lo = rng.randint(1, 200)
            hi = lo + rng.randint(0, 40)
            value = rng.choice(("a", "b", "c"))
            m.assign(lo, hi, value)
            for x in range(lo, hi + 1):
                model[x] = value
            items = m.items()
            for (a1, b1, v1), (a2, b2, v2) in zip(items, items[1:]):
                self.assertLess(b1, a2)  # disjoint, ordered
                if b1 + 1 == a2:
                    self.assertNotEqual(v1, v2)  # maximal merging
            for x in range(1, 201):
                self.assertEqual(model.get(x), m.value_at(x))


# ------------------------------------------------------------- shared base
class TrackedCase(unittest.TestCase):
    """World with two pages (city / forest), stock and tracked-ship helpers."""

    def setUp(self):
        clock, self.pub, self.v1, _svc, self.pages = make_fulfillment()
        self.clock = clock
        self.api = FulfillmentAPI(self.pub, self.clock)
        self.svc = self.api.service  # the service the API operates on

    def add_stock(self, city=100, forest=100):
        self.api.register_batch("b-city", 1, self.pages["city"], city)
        self.api.register_batch("b-forest", 1, self.pages["forest"], forest)

    def plan_for(self, copies, order_id="o1"):
        self.api.place_order(
            order_id, [1], [self.pages["city"], self.pages["forest"]], copies
        )
        return self.api.allocate()["plan_id"]

    def sources(self, first, last, city_batch="b-city", forest_batch="b-forest"):
        return [
            {
                "page": self.pages["city"],
                "batch_id": city_batch,
                "first": first,
                "last": last,
            },
            {
                "page": self.pages["forest"],
                "batch_id": forest_batch,
                "first": first,
                "last": last,
            },
        ]

    def tracked_ship(
        self,
        copies,
        request_id,
        holder="hub",
        order_id="o1",
        plan_id=None,
        sources=None,
        batches=None,
    ):
        if plan_id is None:
            plan_id = self.plan_for(copies, order_id)
        if batches is None:
            batches = {"b-city": copies, "b-forest": copies}
        if sources is None:
            sources = self.sources(1, copies)
        return self.api.ship_tracked(
            plan_id, order_id, copies, batches, sources, holder, request_id
        )

    def holder_states(self, receipt_id, copies):
        """(first, last, state) triples covering the whole receipt."""
        view = self.api.copies_query(receipt_id, 1, copies)
        return [(h["first"], h["last"], h["state"]) for h in view["holders"]]

    def assert_partition(self, receipt_id, copies):
        """Every copy is in exactly one state: ranges tile 1..copies."""
        view = self.api.copies_query(receipt_id, 1, copies)
        cursor = 1
        for entry in view["holders"]:
            self.assertEqual(cursor, entry["first"])
            cursor = entry["last"] + 1
        self.assertEqual(copies + 1, cursor)


# ---------------------------------------------------------- tracked outbound
class TrackedOutboundTests(TrackedCase):
    def test_tracked_ship_commits_stock_receipt_and_holder_together(self):
        self.add_stock(city=50, forest=50)
        receipt = self.tracked_ship(40, "req-1")
        self.assertEqual("s1", receipt["receipt_id"])
        self.assertTrue(receipt["tracked"])
        self.assertEqual("hub", receipt["first_holder"])
        self.assertEqual(40, receipt["copies"])
        # Stock consumed and reservation released exactly like a plain ship.
        self.assertEqual(40, self.api.batch_stock("b-city")["shipped"])
        self.assertEqual(10, self.api.batch_stock("b-city")["free"])
        self.assertEqual(40, self.api.order_status("o1")["shipped_copies"])
        # The receipt is an ordinary outbound receipt for history / billing.
        history = self.api.shipment_history(order_id="o1")
        self.assertEqual(1, len(history))
        self.assertEqual("s1", history[0]["receipt_id"])
        # Copies 1..40 are held by the first holder with per-page sources.
        view = self.api.copies_query("s1", 1, 40)
        self.assertEqual("o1", view["order_id"])
        self.assertEqual(1, view["version_id"])
        self.assertEqual(
            [(1, 40, "held")],
            [(h["first"], h["last"], h["state"]) for h in view["holders"]],
        )
        self.assertEqual("hub", view["holders"][0]["holder"])
        self.assertEqual(
            {
                (self.pages["city"], "b-city", 1, 40),
                (self.pages["forest"], "b-forest", 1, 40),
            },
            {(s["page"], s["batch_id"], s["first"], s["last"]) for s in view["sources"]},
        )

    def test_sources_may_split_copies_across_batches(self):
        self.add_stock()
        self.api.register_batch("b-city-2", 1, self.pages["city"], 50)
        plan_id = self.plan_for(10)
        receipt = self.api.ship_tracked(
            plan_id,
            "o1",
            10,
            {"b-city": 4, "b-city-2": 6, "b-forest": 10},
            [
                {"page": self.pages["city"], "batch_id": "b-city", "first": 1, "last": 4},
                {"page": self.pages["city"], "batch_id": "b-city-2", "first": 5, "last": 10},
                {"page": self.pages["forest"], "batch_id": "b-forest", "first": 1, "last": 10},
            ],
            "hub",
            "req-split",
        )
        view = self.api.copies_query(receipt["receipt_id"], 3, 7)
        city_sources = [s for s in view["sources"] if s["page"] == self.pages["city"]]
        self.assertEqual(
            [("b-city", 3, 4), ("b-city-2", 5, 7)],
            [(s["batch_id"], s["first"], s["last"]) for s in city_sources],
        )

    def test_sources_must_cover_every_copy_exactly_once_per_page(self):
        self.add_stock()
        plan_id = self.plan_for(10)
        base = {"b-city": 10, "b-forest": 10}
        # A gap: forest copies 5..10 uncovered.
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10, base,
                [
                    {"page": self.pages["city"], "batch_id": "b-city", "first": 1, "last": 10},
                    {"page": self.pages["forest"], "batch_id": "b-forest", "first": 1, "last": 4},
                ],
                "hub", "req-gap",
            )
        # An overlap: forest copy 6 covered twice.
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10, base,
                [
                    {"page": self.pages["city"], "batch_id": "b-city", "first": 1, "last": 10},
                    {"page": self.pages["forest"], "batch_id": "b-forest", "first": 1, "last": 6},
                    {"page": self.pages["forest"], "batch_id": "b-forest", "first": 6, "last": 10},
                ],
                "hub", "req-overlap",
            )
        # A whole page missing.
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10, base,
                [{"page": self.pages["city"], "batch_id": "b-city", "first": 1, "last": 10}],
                "hub", "req-missing",
            )
        # Nothing was committed by the failed attempts.
        self.assertEqual(0, self.api.batch_stock("b-city")["shipped"])
        self.assertEqual([], self.api.shipment_history(order_id="o1"))

    def test_source_batch_must_print_the_cited_page(self):
        self.add_stock()
        plan_id = self.plan_for(10)
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10, {"b-city": 10, "b-forest": 10},
                [
                    {"page": self.pages["city"], "batch_id": "b-forest", "first": 1, "last": 10},
                    {"page": self.pages["forest"], "batch_id": "b-forest", "first": 1, "last": 10},
                ],
                "hub", "req-wrong-page",
            )

    def test_source_page_must_be_required_by_the_order(self):
        self.add_stock()
        plan_id = self.plan_for(10)
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10, {"b-city": 10, "b-forest": 10},
                self.sources(1, 10)
                + [{"page": self.pages["coast"], "batch_id": "b-city", "first": 1, "last": 10}],
                "hub", "req-extra-page",
            )

    def test_source_totals_must_match_the_declaration(self):
        self.add_stock()
        self.api.register_batch("b-city-2", 1, self.pages["city"], 50)
        plan_id = self.plan_for(10)
        # Declared 6 + 4 city items, but sources draw all 10 from b-city.
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10,
                {"b-city": 6, "b-city-2": 4, "b-forest": 10},
                [
                    {"page": self.pages["city"], "batch_id": "b-city", "first": 1, "last": 10},
                    {"page": self.pages["forest"], "batch_id": "b-forest", "first": 1, "last": 10},
                ],
                "hub", "req-totals",
            )
        # A batch in the sources that was never declared.
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10, {"b-city": 10, "b-forest": 10},
                [
                    {"page": self.pages["city"], "batch_id": "b-city", "first": 1, "last": 10},
                    {"page": self.pages["forest"], "batch_id": "b-forest", "first": 1, "last": 5},
                    {"page": self.pages["forest"], "batch_id": "b-city-2", "first": 6, "last": 10},
                ],
                "hub", "req-undeclared",
            )

    def test_source_copy_numbers_must_stay_inside_the_delivery(self):
        self.add_stock()
        plan_id = self.plan_for(10)
        with self.assertRaises(InvalidCopyRange):
            self.api.ship_tracked(
                plan_id, "o1", 10, {"b-city": 10, "b-forest": 10},
                self.sources(0, 9), "hub", "req-zero",
            )
        with self.assertRaises(InvalidCopyRange):
            self.api.ship_tracked(
                plan_id, "o1", 10, {"b-city": 10, "b-forest": 10},
                self.sources(1, 11), "hub", "req-overflow",
            )

    def test_existing_outbound_rules_still_apply(self):
        self.add_stock(city=50, forest=50)
        # No plan at all.
        with self.assertRaises(PlanInvalid):
            self.api.ship_tracked(
                "p1", "o1", 10, {"b-city": 10, "b-forest": 10},
                self.sources(1, 10), "hub", "req-noplan",
            )
        plan_id = self.plan_for(20)
        # More albums than reserved.
        with self.assertRaises(ReservationExceeded):
            self.api.ship_tracked(
                plan_id, "o1", 21, {"b-city": 21, "b-forest": 21},
                self.sources(1, 21), "hub", "req-over",
            )
        # Not whole albums: forest page short.
        with self.assertRaises(InvalidShipment):
            self.api.ship_tracked(
                plan_id, "o1", 10, {"b-city": 10, "b-forest": 9},
                self.sources(1, 10), "hub", "req-partial",
            )
        # Declared items must form whole albums on every page.
        with self.assertRaises(InvalidShipment):
            self.api.ship_tracked(
                plan_id, "o1", 20, {"b-city": 20, "b-forest": 60},
                self.sources(1, 20), "hub", "req-short",
            )

    def test_tracked_ship_with_a_single_page_order(self):
        self.api.register_batch("b-city", 1, self.pages["city"], 30)
        self.api.place_order("o1", [1], [self.pages["city"]], 12)
        plan_id = self.api.allocate()["plan_id"]
        receipt = self.api.ship_tracked(
            plan_id, "o1", 12, {"b-city": 12},
            [{"page": self.pages["city"], "batch_id": "b-city", "first": 1, "last": 12}],
            "hub", "req-single",
        )
        view = self.api.copies_query(receipt["receipt_id"], 1, 12)
        self.assertEqual("hub", view["holders"][0]["holder"])
        self.assertEqual(
            [(self.pages["city"], "b-city", 1, 12)],
            [(s["page"], s["batch_id"], s["first"], s["last"]) for s in view["sources"]],
        )

    def test_tracked_ship_is_idempotent_by_request_id(self):
        self.add_stock()
        plan_id = self.plan_for(10)
        first = self.tracked_ship(10, "req-1", plan_id=plan_id)
        # A quarantine invalidates the plan; the replay must still return the
        # original receipt instead of failing or double-shipping.
        self.api.quarantine("b-forest", 5)
        replay = self.tracked_ship(10, "req-1", plan_id=plan_id)
        self.assertEqual(first, replay)
        self.assertEqual(10, self.api.batch_stock("b-city")["shipped"])
        self.assertEqual(1, len(self.api.shipment_history(order_id="o1")))
        # Same request id with different content is rejected.
        with self.assertRaises(IdempotencyConflict):
            self.tracked_ship(5, "req-1", plan_id=plan_id)
        with self.assertRaises(IdempotencyConflict):
            self.api.ship(plan_id, "o1", 10, {"b-city": 10, "b-forest": 10}, "req-1")

    def test_failed_tracked_ship_does_not_pin_the_request_id(self):
        self.add_stock()
        plan_id = self.plan_for(10)
        with self.assertRaises(InvalidSource):
            self.api.ship_tracked(
                plan_id, "o1", 10, {"b-city": 10, "b-forest": 10},
                self.sources(1, 9), "hub", "req-retry",
            )
        fixed = self.tracked_ship(10, "req-retry", plan_id=plan_id)
        self.assertEqual("s1", fixed["receipt_id"])

    def test_untracked_receipt_has_no_copy_records_and_no_backfill(self):
        self.add_stock()
        plan_id = self.plan_for(10)
        receipt = self.api.ship(plan_id, "o1", 10, {"b-city": 10, "b-forest": 10}, "r1")
        # The plain receipt stays queryable as delivery evidence...
        self.assertEqual(1, len(self.api.shipment_history(order_id="o1")))
        # ...but copy numbers / sources cannot be reconstructed from totals.
        with self.assertRaises(UntrackedReceipt):
            self.api.copies_query(receipt["receipt_id"], 1, 10)
        with self.assertRaises(UntrackedReceipt):
            self.api.receipt_tracking(receipt["receipt_id"])
        with self.assertRaises(UntrackedReceipt):
            self.api.create_waybill(
                "hub", "c1", "store",
                [{"receipt_id": receipt["receipt_id"], "first": 1, "last": 10}],
                "req-w",
            )

    def test_tracked_receipts_feed_printer_reconciliation(self):
        self.add_stock()
        self.api.register_factory("b-city", "printer-A")
        self.api.register_factory("b-forest", "printer-A")
        self.api.register_price_table(0, "printer-A", [(None, 90)])
        receipt = self.tracked_ship(10, "req-1")
        lines = self.api.billing_lines(0)
        billed = {
            (line["receipt_id"], line["batch_id"]): line["amount_cents"]
            for line in lines
        }
        self.assertEqual(10 * 90, billed[(receipt["receipt_id"], "b-city")])
        self.assertEqual(10 * 90, billed[(receipt["receipt_id"], "b-forest")])
        bill = self.api.open_bill(0)
        self.assertEqual(2 * 10 * 90, bill["total_difference_cents"])


# ------------------------------------------------------------------ waybills
class WaybillTests(TrackedCase):
    def setUp(self):
        super().setUp()
        self.add_stock(city=200, forest=200)
        self.receipt = self.tracked_ship(100, "req-ship")
        self.rid = self.receipt["receipt_id"]

    def item(self, first, last, receipt_id=None):
        return {"receipt_id": receipt_id or self.rid, "first": first, "last": last}

    def test_create_waybill_moves_copies_to_the_carrier(self):
        wb = self.api.create_waybill(
            "hub", "carrier-1", "store-9", [self.item(1, 60), self.item(61, 100)], "req-w1"
        )
        self.assertEqual("w1", wb["waybill_id"])
        self.assertEqual(100, wb["copies"])
        # Adjacent ranges of one manifest merge into one item.
        self.assertEqual([{"receipt_id": self.rid, "first": 1, "last": 100}], wb["items"])
        view = self.api.copies_query(self.rid, 1, 100)
        self.assertEqual(1, len(view["holders"]))
        holder = view["holders"][0]
        self.assertEqual("in_transit", holder["state"])
        self.assertEqual("w1", holder["waybill_id"])
        self.assertEqual("carrier-1", holder["carrier"])
        self.assertEqual("carrier-1", holder["responsible"])
        # The waybill view lists the manifest as pending.
        manifest = self.api.waybill("w1")
        self.assertEqual(
            [{"receipt_id": self.rid, "first": 1, "last": 100, "status": "pending"}],
            manifest["items"],
        )
        self.assertEqual(
            {"pending": 100, "signed": 0, "returned": 0, "lost": 0},
            manifest["summary"],
        )

    def test_only_actually_held_copies_can_ship(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 40)], "req-w1")
        # Copies 1..40 are in transit; "hub" cannot ship them again.
        with self.assertRaises(HandoverConflict):
            self.api.create_waybill("hub", "c2", "store-b", [self.item(20, 50)], "req-w2")
        # Someone else never held anything.
        with self.assertRaises(HandoverConflict):
            self.api.create_waybill("store-a", "c2", "store-b", [self.item(41, 50)], "req-w3")
        # The failed attempts changed nothing.
        self.assertEqual(
            [(1, 40, "in_transit"), (41, 100, "held")],
            self.holder_states(self.rid, 100),
        )
        self.assertEqual(1, self.svc.ledger.stats()["waybills"])

    def test_waybill_may_span_receipts(self):
        plan_id = self.plan_for(60, order_id="o2")
        second = self.api.ship_tracked(
            plan_id, "o2", 60, {"b-city": 60, "b-forest": 60},
            self.sources(1, 60), "hub", "req-ship-2",
        )
        wb = self.api.create_waybill(
            "hub", "c1", "store-a",
            [self.item(1, 100), self.item(20, 60, second["receipt_id"])],
            "req-w-span",
        )
        self.assertEqual(100 + 41, wb["copies"])
        self.assertEqual(
            [(self.rid, 1, 100), (second["receipt_id"], 20, 60)],
            [(i["receipt_id"], i["first"], i["last"]) for i in wb["items"]],
        )

    def test_malformed_waybill_requests_are_rejected(self):
        with self.assertRaises(InvalidWaybill):
            self.api.create_waybill("", "c1", "store", [self.item(1, 1)], "req-a")
        with self.assertRaises(InvalidWaybill):
            self.api.create_waybill("hub", "c1", "store", [], "req-b")
        with self.assertRaises(InvalidWaybill):
            self.api.create_waybill(
                "hub", "c1", "store", [self.item(1, 5), self.item(4, 9)], "req-c"
            )
        with self.assertRaises(InvalidCopyRange):
            self.api.create_waybill("hub", "c1", "store", [self.item(1, 101)], "req-d")
        with self.assertRaises(InvalidCopyRange):
            self.api.create_waybill("hub", "c1", "store", [self.item(0, 5)], "req-e")
        with self.assertRaises(UntrackedReceipt):
            self.api.create_waybill("hub", "c1", "store", [self.item(1, 5, "s99")], "req-f")

    def test_partial_sign_gives_the_recipient_those_copies(self):
        wb = self.api.create_waybill("hub", "c1", "store-9", [self.item(1, 100)], "req-w1")
        result = self.api.sign_waybill(wb["waybill_id"], [self.item(1, 30)], "req-s1")
        self.assertEqual("signed", result["action"])
        self.assertEqual("store-9", result["holder"])
        self.assertEqual(
            [(1, 30, "held"), (31, 100, "in_transit")],
            self.holder_states(self.rid, 100),
        )
        view = self.api.copies_query(self.rid, 1, 30)
        self.assertEqual("store-9", view["holders"][0]["holder"])
        manifest = self.api.waybill("w1")
        self.assertEqual(
            [
                (1, 30, "signed"),
                (31, 100, "pending"),
            ],
            [(i["first"], i["last"], i["status"]) for i in manifest["items"]],
        )
        self.assertEqual(
            {"pending": 70, "signed": 30, "returned": 0, "lost": 0},
            manifest["summary"],
        )

    def test_recipient_can_forward_signed_copies_before_rest_is_signed(self):
        # 门店在余货补签前把收到的图册转给别家。
        wb1 = self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        self.api.sign_waybill("w1", [self.item(1, 40)], "req-s1")
        wb2 = self.api.create_waybill(
            "store-a", "c2", "store-b", [self.item(1, 40)], "req-w2"
        )
        self.api.sign_waybill(wb2["waybill_id"], [self.item(1, 40)], "req-s2")
        # The remainder of the first waybill is still the first carrier's.
        self.assertEqual(
            [(1, 40, "held"), (41, 100, "in_transit")],
            self.holder_states(self.rid, 100),
        )
        view = self.api.copies_query(self.rid, 1, 40)
        self.assertEqual("store-b", view["holders"][0]["holder"])
        late = self.api.sign_waybill(wb1["waybill_id"], [self.item(41, 100)], "req-s3")
        self.assertEqual("store-a", late["holder"])
        self.assertEqual([(1, 40, "held"), (41, 100, "held")], self.holder_states(self.rid, 100))
        merged = self.api.copies_query(self.rid, 1, 100)["holders"]
        self.assertEqual(2, len(merged))  # different holders: not merged

    def test_return_gives_the_sender_those_copies_back(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        result = self.api.return_waybill("w1", [self.item(60, 100)], "req-r1")
        self.assertEqual("returned", result["action"])
        self.assertEqual("hub", result["holder"])
        self.assertEqual(
            [(1, 59, "in_transit"), (60, 100, "held")],
            self.holder_states(self.rid, 100),
        )
        # The sender may ship the returned copies again on a *new* waybill.
        wb2 = self.api.create_waybill("hub", "c2", "store-b", [self.item(60, 100)], "req-w2")
        self.api.sign_waybill(wb2["waybill_id"], [self.item(60, 100)], "req-s2")
        view = self.api.copies_query(self.rid, 60, 100)
        self.assertEqual("store-b", view["holders"][0]["holder"])

    def test_loss_leaves_no_holder_but_keeps_the_responsible_carrier(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        result = self.api.lose_waybill("w1", [self.item(11, 20)], "req-l1")
        self.assertEqual("lost", result["action"])
        self.assertEqual("c1", result["carrier"])
        view = self.api.copies_query(self.rid, 1, 100)
        self.assertEqual(
            [(1, 10, "in_transit"), (11, 20, "lost"), (21, 100, "in_transit")],
            [(h["first"], h["last"], h["state"]) for h in view["holders"]],
        )
        lost = view["holders"][1]
        self.assertEqual("w1", lost["waybill_id"])  # the waybill that registered it
        self.assertEqual("c1", lost["carrier"])
        self.assertEqual("c1", lost["responsible"])
        # Lost copies can never ship again.
        with self.assertRaises(HandoverConflict):
            self.api.create_waybill("hub", "c2", "store-b", [self.item(11, 20)], "req-w2")
        manifest = self.api.waybill("w1")
        self.assertEqual(10, manifest["summary"]["lost"])

    def test_processed_copies_are_closed_for_the_old_waybill(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        self.api.return_waybill("w1", [self.item(1, 100)], "req-r1")
        # The copies are back with the original sender, yet the old waybill
        # may not process them again.
        with self.assertRaises(HandoverConflict):
            self.api.sign_waybill("w1", [self.item(1, 100)], "req-s1")
        with self.assertRaises(HandoverConflict):
            self.api.return_waybill("w1", [self.item(1, 100)], "req-r2")
        with self.assertRaises(HandoverConflict):
            self.api.lose_waybill("w1", [self.item(1, 100)], "req-l1")

    def test_one_invalid_range_rejects_the_whole_processing(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        self.api.sign_waybill("w1", [self.item(1, 10)], "req-s1")
        # [11, 20] is still pending but [1, 10] is already signed: the whole
        # request fails and the pending range stays untouched.
        with self.assertRaises(HandoverConflict):
            self.api.sign_waybill(
                "w1", [self.item(11, 20), self.item(1, 10)], "req-s2"
            )
        manifest = self.api.waybill("w1")
        self.assertEqual(
            [(1, 10, "signed"), (11, 100, "pending")],
            [(i["first"], i["last"], i["status"]) for i in manifest["items"]],
        )

    def test_unprocessed_copies_remain_the_original_carriers_duty(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        self.api.sign_waybill("w1", [self.item(1, 25)], "req-s1")
        self.api.return_waybill("w1", [self.item(26, 50)], "req-r1")
        self.api.lose_waybill("w1", [self.item(51, 60)], "req-l1")
        view = self.api.copies_query(self.rid, 61, 100)
        self.assertEqual(1, len(view["holders"]))
        pending = view["holders"][0]
        self.assertEqual("in_transit", pending["state"])
        self.assertEqual("w1", pending["waybill_id"])
        self.assertEqual("c1", pending["responsible"])

    def test_waybill_operations_are_idempotent_by_request_id(self):
        wb = self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        again = self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        self.assertEqual(wb, again)
        self.assertEqual(1, self.svc.ledger.stats()["waybills"])
        with self.assertRaises(IdempotencyConflict):
            self.api.create_waybill("hub", "c1", "store-b", [self.item(1, 100)], "req-w1")
        signed = self.api.sign_waybill("w1", [self.item(1, 40)], "req-s1")
        # Replaying the same sign returns the first result even though the
        # copies are no longer pending.
        self.assertEqual(signed, self.api.sign_waybill("w1", [self.item(1, 40)], "req-s1"))
        self.assertEqual(40, self.api.waybill("w1")["summary"]["signed"])
        with self.assertRaises(IdempotencyConflict):
            self.api.sign_waybill("w1", [self.item(41, 50)], "req-s1")
        # The stored result is also directly queryable.
        self.assertEqual(signed, self.api.handover_request_result("req-s1"))
        self.assertIsNone(self.api.handover_request_result("req-unknown"))

    def test_unknown_waybill_rejected(self):
        with self.assertRaises(UnknownWaybill):
            self.api.waybill("w99")
        with self.assertRaises(UnknownWaybill):
            self.api.sign_waybill("w99", [self.item(1, 1)], "req-x")


# ------------------------------------------------------------------- queries
class QueryTests(TrackedCase):
    def setUp(self):
        super().setUp()
        self.add_stock()
        self.receipt = self.tracked_ship(100, "req-ship")
        self.rid = self.receipt["receipt_id"]

    def item(self, first, last):
        return {"receipt_id": self.rid, "first": first, "last": last}

    def test_waybill_view_merges_adjacent_equal_statuses(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        self.api.sign_waybill("w1", [self.item(1, 30)], "req-s1")
        self.api.sign_waybill("w1", [self.item(31, 60)], "req-s2")
        self.api.return_waybill("w1", [self.item(61, 70)], "req-r1")
        self.api.lose_waybill("w1", [self.item(71, 80)], "req-l1")
        manifest = self.api.waybill("w1")
        self.assertEqual(
            [
                (1, 60, "signed"),  # two separate signs merged
                (61, 70, "returned"),
                (71, 80, "lost"),
                (81, 100, "pending"),
            ],
            [(i["first"], i["last"], i["status"]) for i in manifest["items"]],
        )

    def test_copies_query_merges_adjacent_equal_states(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(30, 60)], "req-w1")
        self.api.sign_waybill("w1", [self.item(40, 60)], "req-s1")
        view = self.api.copies_query(self.rid, 1, 100)
        self.assertEqual(
            [
                (1, 29, "held", "hub"),
                (30, 39, "in_transit", "c1"),
                (40, 60, "held", "store-a"),
                (61, 100, "held", "hub"),
            ],
            [(h["first"], h["last"], h["state"], h["responsible"]) for h in view["holders"]],
        )

    def test_copies_query_reports_origin_and_sources(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 10)], "req-w1")
        view = self.api.copies_query(self.rid, 5, 15)
        self.assertEqual("o1", view["order_id"])
        self.assertEqual(1, view["version_id"])
        self.assertEqual("hub", view["first_holder"])
        self.assertEqual(100, view["copies"])
        self.assertEqual(5, view["first"])
        self.assertEqual(15, view["last"])
        self.assertEqual(
            {
                (self.pages["city"], "b-city", 5, 15),
                (self.pages["forest"], "b-forest", 5, 15),
            },
            {(s["page"], s["batch_id"], s["first"], s["last"]) for s in view["sources"]},
        )
        self.assertEqual(
            [(5, 10, "in_transit"), (11, 15, "held")],
            [(h["first"], h["last"], h["state"]) for h in view["holders"]],
        )

    def test_copies_query_validates_the_range(self):
        with self.assertRaises(InvalidCopyRange):
            self.api.copies_query(self.rid, 0, 10)
        with self.assertRaises(InvalidCopyRange):
            self.api.copies_query(self.rid, 1, 101)
        with self.assertRaises(InvalidCopyRange):
            self.api.copies_query(self.rid, 20, 10)
        with self.assertRaises(UntrackedReceipt):
            self.api.copies_query("s99", 1, 1)

    def test_receipt_tracking_lists_full_sources(self):
        tracking = self.api.receipt_tracking(self.rid)
        self.assertTrue(tracking["tracked"])
        self.assertEqual("hub", tracking["first_holder"])
        self.assertEqual(100, tracking["copies"])
        self.assertEqual(
            {
                (self.pages["city"], "b-city", 1, 100),
                (self.pages["forest"], "b-forest", 1, 100),
            },
            {(s["page"], s["batch_id"], s["first"], s["last"]) for s in tracking["sources"]},
        )

    def test_audit_trail_records_the_handover_events(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 10)], "req-w1")
        self.api.sign_waybill("w1", [self.item(1, 10)], "req-s1")
        events = [entry["event"] for entry in self.api.handover_audit_log()]
        self.assertEqual(
            ["tracked_outbound", "waybill_created", "waybill_processed"], events
        )


# --------------------------------------------------------------------- scale
class ScaleTests(TrackedCase):
    def test_tens_of_millions_of_copies_stay_interval_priced(self):
        copies = 20_000_000
        self.add_stock(city=copies, forest=copies)
        receipt = self.tracked_ship(copies, "req-big")
        rid = receipt["receipt_id"]
        self.api.create_waybill(
            "hub", "c1", "store-a",
            [{"receipt_id": rid, "first": 1, "last": copies}], "req-w1",
        )
        self.api.sign_waybill(
            "w1", [{"receipt_id": rid, "first": 1, "last": 10_000_000}], "req-s1"
        )
        self.api.lose_waybill(
            "w1",
            [{"receipt_id": rid, "first": 10_000_001, "last": 10_000_100}],
            "req-l1",
        )
        # Storage stays proportional to the number of intervals.
        stats = self.svc.ledger.stats()
        self.assertLessEqual(stats["holder_intervals"], 4)
        self.assertLessEqual(stats["source_intervals"], 2)
        self.assertLessEqual(stats["disposition_intervals"], 2)
        # Queries return merged ranges, never one row per copy.
        view = self.api.copies_query(rid, 1, copies)
        self.assertEqual(
            [(1, 10_000_000, "held"), (10_000_001, 10_000_100, "lost"),
             (10_000_101, copies, "in_transit")],
            [(h["first"], h["last"], h["state"]) for h in view["holders"]],
        )
        self.assertEqual(2, len(view["sources"]))
        manifest = self.api.waybill("w1")
        self.assertEqual(
            {"pending": copies - 10_000_100, "signed": 10_000_000,
             "returned": 0, "lost": 100},
            manifest["summary"],
        )
        self.assertEqual(3, len(manifest["items"]))

    def test_many_small_ranges_cost_follows_range_count(self):
        copies = 1_000_000
        self.add_stock(city=copies, forest=copies)
        receipt = self.tracked_ship(copies, "req-many")
        rid = receipt["receipt_id"]
        # 200 disjoint waybills of 1000 copies each, spread far apart.
        for k in range(200):
            first = k * 5000 + 1
            self.api.create_waybill(
                "hub", f"c{k}", "store",
                [{"receipt_id": rid, "first": first, "last": first + 999}],
                f"req-w{k}",
            )
        stats = self.svc.ledger.stats()
        self.assertEqual(200, stats["waybills"])
        self.assertLessEqual(stats["holder_intervals"], 401)  # 200 transit + gaps
        view = self.api.copies_query(rid, 1, copies)
        self.assertLessEqual(len(view["holders"]), 401)


# --------------------------------------------------------------- integration
class IntegrationTests(TrackedCase):
    def setUp(self):
        super().setUp()
        self.add_stock(city=120, forest=120)
        self.receipt = self.tracked_ship(100, "req-ship")
        self.rid = self.receipt["receipt_id"]

    def item(self, first, last):
        return {"receipt_id": self.rid, "first": first, "last": last}

    def test_withdrawal_does_not_rewrite_handover_facts(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 60)], "req-w1")
        self.api.sign_waybill("w1", [self.item(1, 20)], "req-s1")
        # Emergency withdrawal of the printed pages afterwards.
        self.pub.request_retraction(1, tiles=[(0, 0, 0), (0, 1, 0)])
        # The physical facts stand: holders, sources, waybill duties.
        view = self.api.copies_query(self.rid, 1, 100)
        self.assertEqual(
            [(1, 20, "held"), (21, 60, "in_transit"), (61, 100, "held")],
            [(h["first"], h["last"], h["state"]) for h in view["holders"]],
        )
        self.assertEqual(2, len(view["sources"]))
        # And the remaining copies can still be handed over physically.
        self.api.sign_waybill("w1", [self.item(21, 60)], "req-s2")
        self.assertEqual("store-a", self.api.copies_query(self.rid, 21, 60)["holders"][0]["holder"])
        history = self.api.shipment_history(order_id="o1")
        self.assertEqual(1, len(history))

    def test_quarantine_does_not_change_shipped_copy_records(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 50)], "req-w1")
        self.api.quarantine("b-city", 10)
        self.api.quarantine("b-forest", 10)
        self.api.sign_waybill("w1", [self.item(1, 50)], "req-s1")
        view = self.api.copies_query(self.rid, 1, 50)
        self.assertEqual("store-a", view["holders"][0]["holder"])
        self.assertEqual(
            {
                (self.pages["city"], "b-city", 1, 50),
                (self.pages["forest"], "b-forest", 1, 50),
            },
            {(s["page"], s["batch_id"], s["first"], s["last"]) for s in view["sources"]},
        )

    def test_concurrent_overlapping_waybills_exactly_one_wins(self):
        results, conflicts = [], []

        def attempt(k):
            try:
                results.append(
                    self.api.create_waybill(
                        "hub", f"carrier-{k}", "store", [self.item(1, 100)], f"req-w{k}"
                    )
                )
            except HandoverConflict:
                conflicts.append(k)

        threads = [threading.Thread(target=attempt, args=(k,)) for k in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(1, len(results))
        self.assertEqual(7, len(conflicts))
        self.assertEqual(1, self.svc.ledger.stats()["waybills"])
        view = self.api.copies_query(self.rid, 1, 100)
        self.assertEqual(1, len(view["holders"]))
        self.assertEqual("in_transit", view["holders"][0]["state"])

    def test_concurrent_disjoint_processing_all_commits(self):
        self.api.create_waybill("hub", "c1", "store-a", [self.item(1, 100)], "req-w1")
        errors = []

        def sign(k):
            try:
                self.api.sign_waybill(
                    "w1", [self.item(k * 10 + 1, k * 10 + 10)], f"req-s{k}"
                )
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=sign, args=(k,)) for k in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        # Ten disjoint signs merge into one signed range on the waybill.
        manifest = self.api.waybill("w1")
        self.assertEqual(
            [(1, 100, "signed")],
            [(i["first"], i["last"], i["status"]) for i in manifest["items"]],
        )
        self.assert_partition(self.rid, 100)

    def test_concurrent_identical_replays_return_the_first_result(self):
        results, errors = [], []

        def create():
            try:
                results.append(
                    self.api.create_waybill(
                        "hub", "c1", "store-a", [self.item(1, 50)], "req-same"
                    )
                )
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=create) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        self.assertEqual(6, len(results))
        self.assertEqual({"w1"}, {r["waybill_id"] for r in results})
        self.assertEqual(1, self.svc.ledger.stats()["waybills"])

    def test_no_copy_is_ever_on_two_waybills(self):
        # Two holders chain: hub ships halves concurrently to two carriers.
        errors = []

        def ship_range(first, last, carrier, req):
            try:
                self.api.create_waybill("hub", carrier, "store", [self.item(first, last)], req)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=ship_range, args=(1, 50, "c1", "req-a")),
            threading.Thread(target=ship_range, args=(51, 100, "c2", "req-b")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        view = self.api.copies_query(self.rid, 1, 100)
        waybills = [h.get("waybill_id") for h in view["holders"]]
        self.assertEqual(["w1", "w2"], waybills)
        self.assert_partition(self.rid, 100)


if __name__ == "__main__":
    unittest.main()
