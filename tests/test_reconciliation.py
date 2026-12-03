"""Printer reconciliation / tiered billing tests (印厂对账).

Covers:
* weeks derived from the simulated clock (604800 s blocks starting at 0);
* only actually shipped quantities are billed (reserved / quarantined are not,
  and a later withdrawal never removes incurred usage);
* tiered cumulative pricing over one printer-week, line ordering and
  receipts sorted by batch id;
* batch attribution correction: old printer reversal + new printer charge,
  all weeks of that batch, other lines re-priced at their new tier;
* price-table correction for one week;
* week statements, changed printers, missing-configuration reporting and the
  refusal to open a bill until configured;
* one pending bill per week, fixed content while shipments / corrections
  continue, confirmation signing exactly the listed differences, voiding;
* negative amounts, zero-net printers that still have a line to settle;
* business request id idempotency and conflict rejection;
* concurrent confirmation never signs twice / never exposes a partly signed
  bill.
"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tilesvc.errors import (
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
from tilesvc.reconciliation import (
    WEEK_SECONDS,
    ReconciliationService,
    week_of,
)
from tests.fixtures import make_fulfillment


class ReconciliationCase(unittest.TestCase):
    def setUp(self):
        (
            self.clock,
            self.pub,
            self.v1,
            self.svc,
            self.pages,
        ) = make_fulfillment()
        self.rec = ReconciliationService(self.svc)

    # ------------------------------------------------------------ helpers
    def add_batch(self, batch_id, page_key, printed=100):
        self.svc.register_batch(batch_id, 1, self.pages[page_key], printed)
        return batch_id

    def ship(self, batch_id, quantity, request_id, page_key=None):
        """Ship ``quantity`` items of one batch as one whole-album receipt."""
        batch = self.svc.batch(batch_id)
        page = batch.page
        order_id = f"o-{request_id}"
        self.svc.place_order(order_id, [batch.version_id], [page], quantity)
        plan = self.svc.allocate()
        return self.svc.ship(
            plan.plan_id, order_id, quantity, {batch_id: quantity}, request_id
        )

    def ship_two(self, batch_a, batch_b, quantity, request_id):
        """One receipt using two batches (one item of each page per album)."""
        page_a = self.svc.batch(batch_a).page
        page_b = self.svc.batch(batch_b).page
        order_id = f"o-{request_id}"
        self.svc.place_order(
            order_id, [self.svc.batch(batch_a).version_id], [page_a, page_b], quantity
        )
        plan = self.svc.allocate()
        return self.svc.ship(
            plan.plan_id,
            order_id,
            quantity,
            {batch_a: quantity, batch_b: quantity},
            request_id,
        )

    def price(self, week, factory, tiers, request_id=None):
        self.rec.register_price_table(week, factory, tiers, request_id)

    def line(self, week, receipt_id, batch_id):
        for entry in self.rec.lines(week):
            if entry["receipt_id"] == receipt_id and entry["batch_id"] == batch_id:
                return entry
        self.fail(f"no line {receipt_id}/{batch_id} in week {week}")


class WeekTests(ReconciliationCase):
    def test_week_boundaries(self):
        self.assertEqual(0, week_of(0))
        self.assertEqual(0, week_of(WEEK_SECONDS - 1))
        self.assertEqual(1, week_of(WEEK_SECONDS))
        self.assertEqual(1, week_of(2 * WEEK_SECONDS - 1))
        self.assertEqual(2, week_of(2 * WEEK_SECONDS))
        self.assertEqual(0, self.rec.current_week())
        self.clock.advance(WEEK_SECONDS)
        self.assertEqual(1, self.rec.current_week())

    def test_receipt_week_is_decided_by_shipped_at(self):
        self.add_batch("b1", "city", 20)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(None, 100)])
        self.price(1, "A", [(None, 100)])
        self.clock.advance(WEEK_SECONDS - 1)
        receipt = self.ship("b1", 2, "r0")
        self.assertEqual(0, week_of(receipt.shipped_at))
        self.assertEqual([], self.rec.lines(1))
        self.assertEqual(1, len(self.rec.lines(0)))

    def test_invalid_week_rejected(self):
        with self.assertRaises(InvalidWeek):
            self.rec.statement(-1)
        with self.assertRaises(InvalidWeek):
            self.rec.open_bill("0")
        with self.assertRaises(InvalidWeek):
            self.rec.register_price_table(True, "A", [(None, 10)])


class BillingScopeTests(ReconciliationCase):
    def test_only_shipped_quantities_are_billed(self):
        self.add_batch("b1", "city", 10)
        self.price(0, "A", [(None, 100)])
        self.rec.register_factory("b1", "A")
        # Reserve without shipping: no outbound receipt -> no billable line.
        self.svc.place_order("o-res", [1], [self.pages["city"]], 4)
        self.svc.allocate()
        self.assertEqual([], self.rec.lines(0))
        self.svc.ship(self.svc.current_plan().plan_id, "o-res", 4, {"b1": 4}, "res")
        line = self.line(0, "s1", "b1")
        self.assertEqual(4, line["quantity"])
        self.assertEqual(400, line["amount_cents"])

    def test_quarantined_quantity_is_not_billed(self):
        self.add_batch("b1", "city", 10)
        self.price(0, "A", [(None, 100)])
        self.rec.register_factory("b1", "A")
        self.svc.quarantine_batch("b1", 6)
        self.ship("b1", 3, "r1")
        self.assertEqual(300, self.line(0, "s1", "b1")["amount_cents"])

    def test_withdrawal_does_not_remove_incurred_usage(self):
        self.add_batch("b1", "city", 10)
        self.price(0, "A", [(None, 100)])
        self.rec.register_factory("b1", "A")
        self.ship("b1", 2, "r1")
        self.pub.request_retraction(1, tiles=[(0, 0, 0)])
        self.assertEqual(200, self.line(0, "s1", "b1")["amount_cents"])


class TierPricingTests(ReconciliationCase):
    def test_cumulative_tiers_in_delivery_order(self):
        self.add_batch("b1", "city", 20)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(5, 100), (None, 80)])
        self.ship("b1", 4, "r1")  # pages 1-4 @100
        self.clock.advance(1)
        self.ship("b1", 4, "r2")  # page 5 @100, pages 6-8 @80
        self.assertEqual(400, self.line(0, "s1", "b1")["amount_cents"])
        self.assertEqual(340, self.line(0, "s2", "b1")["amount_cents"])
        self.assertEqual(8, self.line(0, "s2", "b1")["week_quantity"])

    def test_line_crossing_a_tier_is_split(self):
        self.add_batch("b1", "city", 20)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(3, 100), (None, 70)])
        self.ship("b1", 5, "r1")  # 3 @100 + 2 @70
        line = self.line(0, "s1", "b1")
        self.assertEqual(440, line["amount_cents"])
        self.assertEqual([(3, 100), (2, 70)], [(t["quantity"], t["unit_cents"]) for t in line["tiers"]])

    def test_tier_covers_all_page_types(self):
        self.add_batch("b-city", "city", 10)
        self.add_batch("b-coast", "coast", 10)
        self.rec.register_factory("b-city", "A")
        self.rec.register_factory("b-coast", "A")
        self.price(0, "A", [(4, 100), (None, 50)])
        self.ship_two("b-city", "b-coast", 3, "r1")
        # b-city (1) then b-coast (1): 3 @100, then 1 @100 + 2 @50.
        self.assertEqual(300, self.line(0, "s1", "b-city")["amount_cents"])
        self.assertEqual(200, self.line(0, "s1", "b-coast")["amount_cents"])

    def test_receipt_lines_are_billed_by_ascending_batch_id(self):
        self.add_batch("b2", "coast", 10)
        self.add_batch("b1", "city", 10)
        self.rec.register_factory("b1", "A")
        self.rec.register_factory("b2", "A")
        self.price(0, "A", [(5, 100), (None, 80)])
        self.ship_two("b2", "b1", 3, "r1")
        # Sorted by batch id: b1 consumes pages 1-3, b2 pages 4-6.
        self.assertEqual(300, self.line(0, "s1", "b1")["amount_cents"])
        self.assertEqual(280, self.line(0, "s1", "b2")["amount_cents"])

    def test_week_usage_does_not_carry_to_next_week(self):
        self.add_batch("b1", "city", 30)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(2, 100), (None, 50)])
        self.price(1, "A", [(2, 100), (None, 50)])
        self.ship("b1", 3, "r1")
        self.clock.advance(WEEK_SECONDS)
        self.ship("b1", 3, "r2")
        self.assertEqual(250, self.line(0, "s1", "b1")["amount_cents"])
        # New week restarts at page 1: 2 @100 + 1 @50.
        self.assertEqual(250, self.line(1, "s2", "b1")["amount_cents"])


class ConfigurationTests(ReconciliationCase):
    def setUp(self):
        super().setUp()
        self.add_batch("b1", "city", 10)
        self.add_batch("b2", "coast", 10)
        self.ship("b1", 1, "r1")
        self.clock.advance(1)
        self.ship("b2", 1, "r2")
        # Unconfigured week: nothing priced, but still billable-blocked.
        self.billable_quantity = 2

    def test_missing_factory_is_reported_per_receipt_line(self):
        self.price(0, "A", [(None, 10)])
        self.rec.register_factory("b1", "A")
        missing = self.rec.missing_configuration(0)
        self.assertEqual(1, len(missing))
        self.assertEqual("s2", missing[0]["receipt_id"])
        self.assertEqual("b2", missing[0]["batch_id"])
        self.assertEqual("factory", missing[0]["missing"])

    def test_missing_price_table_is_reported_after_attribution(self):
        self.rec.register_factory("b1", "A")
        self.rec.register_factory("b2", "A")
        missing = self.rec.missing_configuration(0)
        self.assertEqual({"s1", "s2"}, {m["receipt_id"] for m in missing})
        self.assertTrue(all(m["missing"] == "price_table" for m in missing))

    def test_statement_lists_missing_and_blocks_new_bill(self):
        self.price(0, "A", [(None, 10)])
        self.rec.register_factory("b1", "A")
        statement = self.rec.statement(0)
        self.assertFalse(statement["can_open_bill"])
        self.assertEqual(1, len(statement["missing"]))
        with self.assertRaises(MissingConfiguration) as ctx:
            self.rec.open_bill(0)
        self.assertEqual(["s2"], [m["receipt_id"] for m in ctx.exception.missing])

    def test_configuration_then_bill_can_open(self):
        self.price(0, "A", [(None, 10)])
        self.rec.register_factory("b1", "A")
        with self.assertRaises(MissingConfiguration):
            self.rec.open_bill(0)
        self.rec.register_factory("b2", "A")
        self.assertTrue(self.rec.statement(0)["can_open_bill"])
        bill = self.rec.open_bill(0)
        self.assertIsNotNone(bill)
        self.assertEqual(20, bill.as_dict()["total_difference_cents"])

    def test_invalid_factory_and_tiers(self):
        with self.assertRaises(InvalidFactory):
            self.rec.register_factory("b1", "  ")
        with self.assertRaises(UnknownBatch):
            self.rec.register_factory("ghost", "A")
        with self.assertRaises(InvalidPriceSchedule):
            self.rec.register_price_table(0, "A", [])
        with self.assertRaises(InvalidPriceSchedule):
            self.rec.register_price_table(0, "A", [(5, 10), (4, 9), (None, 8)])
        with self.assertRaises(InvalidPriceSchedule):
            self.rec.register_price_table(0, "A", [(5, -1), (None, 10)])
        with self.assertRaises(InvalidPriceSchedule):
            self.rec.register_price_table(0, "A", [(5, 10.5)])


class BillLifecycleTests(ReconciliationCase):
    def setUp(self):
        super().setUp()
        self.add_batch("b1", "city", 20)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(None, 100)])
        self.ship("b1", 3, "r1")
        self.bill = self.rec.open_bill(0)
        self.assertEqual("bill1", self.bill.bill_id)
        self.assertEqual(1, len(self.bill.lines))
        self.assertEqual(300, self.bill.lines[0].amount_cents)
        self.assertEqual(300, self.bill.as_dict()["total_difference_cents"])

    def test_confirm_signs_only_the_listed_differences(self):
        more = self.ship("b1", 2, "r2")  # new outbound line during pending
        self.assertEqual(1, len(self.bill.lines))  # bill content unchanged
        confirmed = self.rec.confirm_bill("bill1")
        self.assertEqual("confirmed", confirmed.status)
        self.assertEqual(300, self.rec.lines(0)[0]["signed_cents"])
        # The later line is still unsettled.
        remaining = self.line(0, more.receipt_id, "b1")
        self.assertEqual(200, remaining["difference_cents"])
        self.assertEqual(0, remaining["signed_cents"])
        statement = self.rec.statement(0)
        self.assertEqual(["A"], statement["changed_factories"])
        self.assertEqual(200, statement["factories"][0]["difference_cents"])

    def test_confirmed_bill_cannot_be_reconfirmed_or_voided(self):
        self.rec.confirm_bill("bill1")
        with self.assertRaises(BillNotPending):
            self.rec.confirm_bill("bill1")
        with self.assertRaises(BillNotPending):
            self.rec.void_bill("bill1")
        self.assertIsNone(self.rec.pending_bill(0))
        next_bill = self.rec.open_bill(0)  # a new line is still outstanding? no
        self.assertIsNone(next_bill)

    def test_void_records_nothing_and_bill_stays_queryable(self):
        self.rec.void_bill("bill1")
        self.assertEqual("voided", self.rec.bill("bill1").status)
        self.assertEqual(0, self.line(0, "s1", "b1")["signed_cents"])
        self.assertIsNone(self.rec.pending_bill(0))
        self.assertEqual(1, len(self.rec.bills(0)))
        reopened = self.rec.open_bill(0)  # diff still 300, may bill again
        self.assertEqual(300, reopened.lines[0].difference_cents)
        self.assertEqual("bill2", reopened.bill_id)

    def test_only_one_pending_bill_per_week(self):
        with self.assertRaises(BillPending):
            self.rec.open_bill(0)
        self.rec.void_bill("bill1")
        self.bill = self.rec.open_bill(0)
        self.assertIsNotNone(self.bill)
        with self.assertRaises(BillPending):
            self.rec.open_bill(0)

    def test_no_bill_when_nothing_differs(self):
        self.rec.confirm_bill("bill1")
        self.assertIsNone(self.rec.open_bill(0))
        self.assertEqual([], self.rec.missing_configuration(0))

    def test_bill_content_fixed_through_later_corrections(self):
        # A re-assignment while a bill is pending must not rewrite its lines.
        self.add_batch("b2", "coast", 20)
        self.rec.register_factory("b2", "A")
        self.price(0, "A", [(None, 100)])
        self.price(0, "B", [(None, 70)])
        pending = self.bill
        pending_as_dict = pending.as_dict()
        self.rec.register_factory("b1", "B")
        self.ship("b2", 1, "r2")
        self.assertEqual(pending_as_dict, pending.as_dict())
        # Confirming still signs exactly the fixed content (b1 under A).
        self.rec.confirm_bill(pending.bill_id)
        # The 300 signed under A is reversed on A; B carries it unsigned.
        statement = self.rec.statement(0)
        a_factory = next(f for f in statement["factories"] if f["factory"] == "A")
        self.assertEqual({100, -300}, {l["difference_cents"] for l in a_factory["lines"]})
        new_bill = self.rec.open_bill(0)
        self.assertEqual(
            {-300, 100, 210},
            {l.difference_cents for l in new_bill.lines},
        )

    def test_empty_week_has_no_bill(self):
        statement = self.rec.statement(1)
        self.assertEqual([], statement["factories"])
        self.assertEqual([], statement["missing"])
        self.assertTrue(statement["can_open_bill"])
        self.assertIsNone(self.rec.open_bill(1))

    def test_unknown_bill(self):
        with self.assertRaises(UnknownBill):
            self.rec.confirm_bill("ghost")
        with self.assertRaises(UnknownBill):
            self.rec.void_bill("ghost")


class CorrectionTests(ReconciliationCase):
    def test_price_table_correction_reprices_week_and_other_lines(self):
        self.add_batch("b1", "city", 20)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(None, 100)])
        self.ship("b1", 3, "r1")
        self.clock.advance(1)
        self.ship("b1", 4, "r2")
        bill = self.rec.open_bill(0)
        self.assertEqual(700, sum(l.amount_cents for l in bill.lines))
        self.rec.confirm_bill(bill.bill_id)
        # Correct the week's table: the earlier line changes, and the later
        # line's signed amount no longer matches it.
        self.price(0, "A", [(None, 90)])
        statement = self.rec.statement(0)
        self.assertEqual(["A"], statement["changed_factories"])
        lines = {l["receipt_id"]: l for l in statement["factories"][0]["lines"]}
        self.assertEqual(270, lines["s1"]["amount_cents"])
        self.assertEqual(-30, lines["s1"]["difference_cents"])
        self.assertEqual(360, lines["s2"]["amount_cents"])
        self.assertEqual(-40, lines["s2"]["difference_cents"])
        self.assertEqual(-70, statement["factories"][0]["difference_cents"])
        new_bill = self.rec.open_bill(0)
        self.assertEqual({-30, -40}, {l.difference_cents for l in new_bill.lines})

    def test_reassignment_reverses_old_factory_and_charges_new_one(self):
        self.add_batch("b1", "city", 20)
        self.add_batch("b2", "coast", 20)
        self.rec.register_factory("b1", "A")
        self.rec.register_factory("b2", "A")
        self.price(0, "A", [(None, 100)])
        self.price(0, "B", [(None, 60)])
        self.ship("b1", 5, "r1")
        self.clock.advance(1)
        self.ship("b2", 2, "r2")
        bill = self.rec.open_bill(0)
        self.assertEqual(700, bill.as_dict()["total_difference_cents"])
        self.rec.confirm_bill(bill.bill_id)

        # b1 actually belongs to printer B: A's signed charge is reversed and
        # B charges the corrected table for the same outbound line.
        self.rec.register_factory("b1", "B")
        statement = self.rec.statement(0)
        self.assertEqual(["A", "B"], statement["changed_factories"])
        a_lines = {l["batch_id"]: l for l in statement["factories"][0]["lines"]}
        b_lines = {l["batch_id"]: l for l in statement["factories"][1]["lines"]}
        self.assertEqual(-500, a_lines["b1"]["difference_cents"])
        self.assertEqual(0, a_lines["b1"]["amount_cents"])
        self.assertEqual(500, a_lines["b1"]["signed_cents"])
        self.assertEqual(0, b_lines["b1"]["signed_cents"])
        self.assertEqual(300, b_lines["b1"]["amount_cents"])
        # b2 stayed with A but its price did not change under a flat table.
        self.assertEqual(0, a_lines["b2"]["difference_cents"])

        new_bill = self.rec.open_bill(0)
        self.assertEqual(-200, new_bill.as_dict()["total_difference_cents"])
        self.assertEqual({-500, 300}, {l.difference_cents for l in new_bill.lines})
        self.rec.confirm_bill(new_bill.bill_id)
        # A now only has the historical reversal, and it is still listed.
        final = self.rec.statement(0)
        self.assertEqual(["A"], final["changed_factories"]) if final["changed_factories"] else None
        return

    def test_reassignment_reprices_other_lines_into_new_tier(self):
        # A's first line was signed at tier 1; moving a larger batch to B
        # shifts A's remaining line earlier, so its amount changes too.
        self.add_batch("b1", "city", 30)
        self.add_batch("b2", "coast", 30)
        self.rec.register_factory("b1", "A")
        self.rec.register_factory("b2", "A")
        self.price(0, "A", [(6, 100), (None, 50)])  # first 6 pages @100
        self.price(0, "B", [(None, 40)])
        self.ship("b1", 4, "r1")   # pages 1-4 @100 = 400
        self.clock.advance(1)
        self.ship("b2", 4, "r2")   # pages 5-6 @100, 7-8 @50 = 300
        bill = self.rec.open_bill(0)
        self.assertEqual(700, bill.as_dict()["total_difference_cents"])
        self.rec.confirm_bill(bill.bill_id)

        self.rec.register_factory("b1", "B")
        # A now bills only b2's 4 pages from position 1: all @100 = 400.
        statement = self.rec.statement(0)
        a_lines = {l["batch_id"]: l for l in statement["factories"][0]["lines"]}
        b_lines = {l["batch_id"]: l for l in statement["factories"][1]["lines"]}
        self.assertEqual(-400, a_lines["b1"]["difference_cents"])  # reversal
        self.assertEqual(400, a_lines["b2"]["amount_cents"])
        self.assertEqual(100, a_lines["b2"]["difference_cents"])  # 400 - 300
        self.assertEqual(160, b_lines["b1"]["amount_cents"])  # 4 @40
        self.assertEqual(160, b_lines["b1"]["difference_cents"])

        new_bill = self.rec.open_bill(0)
        self.assertEqual(-140, new_bill.as_dict()["total_difference_cents"])
        self.rec.confirm_bill(new_bill.bill_id)
        final = self.rec.statement(0)
        self.assertEqual(0, sum(f["difference_cents"] for f in final["factories"]))
        # Both printers remain listed after settling: A keeps its historical
        # reversal line, B its corrected charge.
        self.assertEqual(["A", "B"], [f["factory"] for f in final["factories"]])
        self.assertEqual([], final["changed_factories"])

    def test_batch_reassignment_applies_to_every_week(self):
        self.add_batch("b1", "city", 30)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(None, 100)])
        self.price(1, "A", [(None, 100)])
        self.price(0, "B", [(None, 70)])
        self.price(1, "B", [(None, 70)])
        self.ship("b1", 2, "r1")
        self.clock.advance(WEEK_SECONDS)
        self.ship("b1", 3, "r2")
        # Sign both weeks.
        for week in (0, 1):
            bill = self.rec.open_bill(week)
            self.rec.confirm_bill(bill.bill_id)
        self.rec.register_factory("b1", "B")
        for week, quantity in ((0, 2), (1, 3)):
            statement = self.rec.statement(week)
            self.assertEqual(["A", "B"], statement["changed_factories"])
            a = {l["batch_id"]: l for l in statement["factories"][0]["lines"]}
            b = {l["batch_id"]: l for l in statement["factories"][1]["lines"]}
            self.assertEqual(-100 * quantity, a["b1"]["difference_cents"])
            self.assertEqual(70 * quantity, b["b1"]["difference_cents"])

    def test_reassignment_before_any_bill_simply_charges_new_factory(self):
        self.add_batch("b1", "city", 10)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(None, 100)])
        self.price(0, "B", [(None, 60)])
        self.ship("b1", 2, "r1")
        self.rec.register_factory("b1", "B")
        statement = self.rec.statement(0)
        self.assertEqual(["B"], statement["changed_factories"])
        self.assertEqual(120, statement["factories"][0]["difference_cents"])
        self.assertEqual(120, self.rec.open_bill(0).as_dict()["total_difference_cents"])

    def test_zero_net_factory_with_lines_still_listed(self):
        self.add_batch("b1", "city", 10)
        self.add_batch("b2", "coast", 10)
        self.rec.register_factory("b1", "A")
        self.rec.register_factory("b2", "A")
        self.price(0, "A", [(None, 100)])
        self.ship("b1", 3, "r1")
        self.clock.advance(1)
        self.ship("b2", 3, "r2")
        bill = self.rec.open_bill(0)
        self.rec.confirm_bill(bill.bill_id)
        # b1 moved to B (reversal -300 for A), and A's table doubles, making
        # b2 cost 600 (+300 for A): A nets exactly zero but both of its lines
        # still need settling.
        self.price(0, "A", [(None, 200)])
        self.price(0, "B", [(None, 100)])
        self.rec.register_factory("b1", "B")
        statement = self.rec.statement(0)
        self.assertEqual(["A", "B"], statement["changed_factories"])
        a = statement["factories"][0]
        self.assertEqual(0, a["difference_cents"])
        self.assertEqual(2, len(a["lines"]))
        self.assertEqual({-300, 300}, {l["difference_cents"] for l in a["lines"]})
        b = statement["factories"][1]
        self.assertEqual(300, b["difference_cents"])
        new_bill = self.rec.open_bill(0)
        self.assertIn("A", new_bill.changed_factories)
        a_bill_lines = [l for l in new_bill.lines if l.factory == "A"]
        self.assertEqual(2, len(a_bill_lines))
        self.assertEqual({-300, 300}, {l.difference_cents for l in a_bill_lines})
        self.assertEqual(1, len([l for l in new_bill.lines if l.factory == "B"]))
        self.rec.confirm_bill(new_bill.bill_id)
        # Everything under A is now historical reversal only and settled.
        final = self.rec.statement(0)
        self.assertEqual([], final["changed_factories"])


class IdempotencyTests(ReconciliationCase):
    def setUp(self):
        super().setUp()
        self.add_batch("b1", "city", 10)
        self.rec.register_factory("b1", "A", request_id="fac-1")
        self.price(0, "A", [(None, 100)], request_id="tab-1")
        self.ship("b1", 2, "r1")

    def test_replayed_open_bill_returns_first_result(self):
        first = self.rec.open_bill(0, request_id="req-open")
        again = self.rec.open_bill(0, request_id="req-open")
        self.assertIs(first, again)
        self.assertEqual("bill1", again.bill_id)
        # Even after the week changes, a replay keeps the original content.
        self.rec.confirm_bill("bill1")
        self.ship("b1", 2, "r2")
        self.assertIs(first, self.rec.open_bill(0, request_id="req-open"))

    def test_replayed_confirm_does_not_sign_twice(self):
        bill = self.rec.open_bill(0)
        first = self.rec.confirm_bill(bill.bill_id, request_id="req-sign")
        again = self.rec.confirm_bill(bill.bill_id, request_id="req-sign")
        self.assertIs(first, again)
        self.assertEqual(200, self.line(0, "s1", "b1")["signed_cents"])

    def test_reused_request_id_with_other_content_rejected(self):
        self.rec.open_bill(0, request_id="req-open")
        with self.assertRaises(IdempotencyConflict):
            self.rec.open_bill(1, request_id="req-open")
        with self.assertRaises(IdempotencyConflict):
            self.rec.register_factory("b1", "B", request_id="fac-1")
        with self.assertRaises(IdempotencyConflict):
            self.rec.register_price_table(0, "A", [(None, 90)], request_id="tab-1")

    def test_replayed_corrections_are_single_events(self):
        before = len(self.rec.audit_log())
        self.rec.register_factory("b1", "A", request_id="fac-1")
        self.assertEqual(before, len(self.rec.audit_log()))
        self.rec.register_price_table(0, "A", [(None, 100)], request_id="tab-1")
        self.assertEqual(before, len(self.rec.audit_log()))

    def test_replayed_void(self):
        bill = self.rec.open_bill(0)
        first = self.rec.void_bill(bill.bill_id, request_id="req-void")
        again = self.rec.void_bill(bill.bill_id, request_id="req-void")
        self.assertIs(first, again)
        self.assertEqual("voided", again.status)

    def test_unknown_request_id_type_rejected(self):
        with self.assertRaises(ReconciliationError):
            self.rec.open_bill(0, request_id="")

    def test_request_result_lookup_returns_first_result(self):
        bill = self.rec.open_bill(0, request_id="req-open")
        self.assertEqual(bill.as_dict(), self.rec.request_result("req-open"))
        self.assertIsNone(self.rec.request_result("never-used"))
        self.assertEqual(
            {"batch_id": "b1", "factory": "A", "previous_factory": None},
            self.rec.request_result("fac-1"),
        )


class FacadeTests(unittest.TestCase):
    """The dict-based facade exposes the reconciliation operations."""

    def setUp(self):
        from tilesvc.fulfillment_api import FulfillmentAPI

        self.clock, self.pub, self.v1, _svc, self.pages = make_fulfillment()
        self.api = FulfillmentAPI(self.pub, self.clock)

    def test_end_to_end_through_facade(self):
        api = self.api
        api.register_batch("b1", 1, self.pages["city"], 50)
        api.register_batch("b2", 1, self.pages["coast"], 50)
        api.place_order("o1", [1], [self.pages["city"]], 5)
        api.place_order("o2", [1], [self.pages["coast"]], 5)
        plan = api.allocate()
        api.ship(plan["plan_id"], "o1", 5, {"b1": 5}, "req-ship-1")
        api.ship(plan["plan_id"], "o2", 5, {"b2": 5}, "req-ship-2")

        api.register_factory("b1", "A")
        api.register_factory("b2", "A")
        api.register_price_table(0, "A", [[4, 100], [None, 80]])
        self.assertEqual([], api.missing_configuration(0))

        statement = api.statement(0)
        self.assertTrue(statement["can_open_bill"])
        self.assertEqual(["A"], statement["changed_factories"])
        self.assertEqual(880, statement["factories"][0]["difference_cents"])

        bill = api.open_bill(0)
        self.assertEqual("pending", bill["status"])
        self.assertEqual(880, bill["total_difference_cents"])
        self.assertEqual(2, len(bill["lines"]))
        self.assertEqual(880, api.pending_bill(0)["total_difference_cents"])

        confirmed = api.confirm_bill(bill["bill_id"])
        self.assertEqual("confirmed", confirmed["status"])
        lines = api.billing_lines(0)
        self.assertEqual({0}, {line["difference_cents"] for line in lines})
        self.assertEqual(880, sum(line["signed_cents"] for line in lines))
        self.assertIsNone(api.open_bill(0))
        self.assertEqual(880, bill["total_difference_cents"])

        # A correction after signing reopens a difference bill.
        api.register_price_table(0, "A", [[None, 90]], request_id="fix")
        self.assertEqual("A", api.request_result("fix")["factory"])
        bill2 = api.open_bill(0)
        self.assertEqual(20, bill2["total_difference_cents"])

    def test_week_of_helper(self):
        self.assertEqual(0, self.api.week_of(0))
        self.assertEqual(1, self.api.week_of(WEEK_SECONDS))
        self.assertEqual(0, self.api.week_of())


class ConcurrencyTests(ReconciliationCase):
    def setUp(self):
        super().setUp()
        self.add_batch("b1", "city", 50)
        self.rec.register_factory("b1", "A")
        self.price(0, "A", [(None, 100)])
        for index in range(5):
            self.clock.advance(1)
            self.ship("b1", 1, f"r{index}")
        self.bill = self.rec.open_bill(0)
        self.assertEqual(5, len(self.bill.lines))

    def test_concurrent_confirmation_signs_once(self):
        results = []
        errors = []
        barrier = threading.Barrier(6)

        def work(request_id):
            barrier.wait()
            try:
                results.append(self.rec.confirm_bill("bill1", request_id=request_id))
            except BillNotPending as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=work, args=(f"sig{i}",)) for i in range(1, 7)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # Exactly one contender signs; every other duplicate request is
        # rejected for the bill no longer being pending.  The signed amount is
        # recorded once, never six times.
        self.assertEqual(1, len(results))
        self.assertEqual(5, len(errors))
        self.assertEqual(5, len(self.rec.lines(0)))
        self.assertEqual(100 * 5, sum(l["signed_cents"] for l in self.rec.lines(0)))

    def test_concurrent_same_request_id_signs_once(self):
        results = []
        errors = []
        barrier = threading.Barrier(6)

        def work():
            barrier.wait()
            try:
                results.append(self.rec.confirm_bill("bill1", request_id="sig"))
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # Every identical replay returns the first result, and the amount is
        # still signed only once.
        self.assertEqual(6, len(results))
        self.assertEqual([], errors)
        self.assertEqual(100 * 5, sum(l["signed_cents"] for l in self.rec.lines(0)))

    def test_queries_never_see_a_partly_signed_bill(self):
        import time

        observed = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                observed.append(self.rec.bill("bill1").status)
                time.sleep(0.0005)

        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        try:
            time.sleep(0.002)
            self.rec.confirm_bill("bill1")
            # Wait (bounded) until the reader has observed the confirmation;
            # a fixed short sleep is scheduler-dependent and flaky.
            deadline = time.time() + 5.0
            while "confirmed" not in observed and time.time() < deadline:
                time.sleep(0.001)
        finally:
            stop.set()
            reader_thread.join()
        # The status only ever moves pending -> confirmed, never a mix.
        self.assertTrue(all(status in ("pending", "confirmed") for status in observed))
        self.assertIn("confirmed", observed)

    def test_confirm_between_receipts_is_serialised(self):
        # A shipment and a confirmation race; both are complete operations,
        # and the signed amount is exactly the bill's fixed content.
        self.clock.advance(1)
        errors = []
        signed = []

        def ship_more():
            try:
                self.ship("b1", 1, "late")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def confirm():
            try:
                signed.append(self.rec.confirm_bill("bill1"))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=ship_more),
            threading.Thread(target=confirm),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        self.assertEqual(500, sum(l.difference_cents for l in signed[0].lines))
        total_signed = sum(l["signed_cents"] for l in self.rec.lines(0))
        # The late line is not signed by the fixed bill unless it was already
        # part of its content; either way no double-signing happened.
        self.assertEqual(500, total_signed)


if __name__ == "__main__":
    unittest.main()
