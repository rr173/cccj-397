# tilesvc — daily map publication, pinned browsing, and emergency withdrawal

A small, dependency-free Python model of a map-tile service that:

* publishes **one complete map version per day** (append-only, monotonically
  numbered);
* lets two **editor groups** independently *replace tiles* and *correct
  cross-tile route indexes*, merged into a single new version;
* lets readers **pin a version** and browse across many requests, always
  seeing the same complete map even while newer versions are published;
* supports **browsing historical published versions**;
* supports an **emergency withdrawal** (撤图) that immediately stops the
  damaged tile — and every index/composite derived from it — from being
  served, while unaffected tiles and indexes stay browseable;
* certifies withdrawal **completion** only when every copy that could still
  emit a damaged response is blocked/stopped or its live read credential has
  expired;
* provides a **simulated clock** and **multiple local replicas** for
  deterministic testing;
* accepts **paper-album printing orders** and provides **server-side allocation
  and outbound fulfilment** (印刷批次, 配货, 出库回执) that reuses the live
  withdrawal view: an album is only allocated/shipped from pages whose tile
  (and, for indexes/composites, whose source tiles) is still live;
* supports **printer reconciliation** (印厂对账): weekly tiered billing of
  actually shipped pages, tolerable batch re-attribution and price-table
  corrections after signing, and weekly statements / bills that collect or
  pay back the exact difference.
* keeps a **physical handover ledger** (实物交接台账) for tracked outbound
  receipts: per-copy binding sources and holders, waybills handed to
  carriers, partial signing / returns / loss registration, and interval-based
  queries that stay cheap at tens of millions of copies.

Everything runs on standard library `unittest` (no pytest/pip required).

```
python3 -I -m unittest discover -s tests -t .      # 182 tests
```

## Layout

| module | role |
| --- | --- |
| `tilesvc/clock.py` | `ManualClock` / `SystemClock`; no wall-clock calls elsewhere |
| `tilesvc/model.py` | `Tile`, `IndexSnapshot`, `DerivedImage`, `MapVersion`; derived artefacts record their `sources` tiles |
| `tilesvc/creds.py` | signed, version-scoped, expiring read credentials |
| `tilesvc/publisher.py` | management: publish, merge editor patches, withdrawals, replica registry, audit log |
| `tilesvc/replica.py` | local copy: serves pinned sessions, can be paused / detached / vetoed, queues + replays requests |
| `tilesvc/errors.py` | typed errors (`Retracted`, `IndexContaminated`, `CompletionBlocked`, …) |
| `tilesvc/fulfillment.py` | paper-album batches, orders, allocation plans, quarantine, outbound receipts and history; tracked outbound |
| `tilesvc/handover.py` | physical handover ledger: interval maps, per-copy holders / sources, waybills, idempotent requests |
| `tilesvc/reconciliation.py` | printer attribution, weekly tiered prices, week statements, bills, corrections, idempotent finance requests |
| `tilesvc/fulfillment_api.py` | thin dict-based callable facade for operators / other programs |

## Guarantees and where they are implemented

**One complete map per version.** `Publisher.publish` holds a lock for the
whole append and stores an immutable `MapVersion`; a version is never visible
half-built. Readers are pinned to a version id at session start and every
later fetch reads only that version (`Replica._version`), so publishing
never disturbs an in-flight browse.

**Two editor groups in one release.** `Publisher.stage(editor, base_version)`
builds tiles/indexes/derived-cache patches. `publish_edits(base, [a, b])`
merges them, rejects conflicting writes to the same artefact, and records
per-artefact `editor_provenance` in the publication receipt. A stale base is
rejected so one editor cannot silently drop another's work.

**Historical browsing.** Any non-withdrawn published version can be pinned
and browsed at any later time. A *whole-version* withdrawal is the only thing
that stops a version being browseable at all.

**Emergency withdrawal is immediate, completion is certified.**
`request_retraction` is recorded in the append-only audit log and takes effect
on the spot: `withdrawn_tiles(version)` feeds every serve path. Completion
(`complete_retraction`) is separate and raises `CompletionBlocked` until every
potentially-damaged copy is neutralised:

* a **serving** replica re-reads the withdrawal view on every request, so it
  can never emit withdrawn data → not a blocker;
* a **paused** replica cannot emit anything and must re-sync before serving
  → not a blocker;
* a **detached** replica with a live credential may be running on a
  pre-withdrawal view → **blocker** until vetoed or until the credential
  expires on the simulated clock;
* replicas named via `extra_replicas` are blockers until vetoed or expired.

`Replica.block()` / `Publisher.veto_replica()` revokes every credential it
issued immediately (`verify_credential` refuses them).

**Contamination is source-based, not name-based.** Every index and cached
composite stores the tiles that contributed to it. Withdrawing tile `T`
taints exactly the artefacts whose `sources` intersect `{T}`: `IndexContaminated`
and `CompositeContaminated`. Unaffected neighbours keep serving.

**Old session ids cannot bypass a withdrawal.** Every fetch — including
requests queued while paused and replayed later — validates the credential and
then re-reads the current withdrawal view. A session that began before
completion cannot request the withdrawn tile afterwards, at either replica.

**Cross-replica takeover without re-pinning.** `Replica.take_over(session)`
lets replica 乙 continue a session 甲 started, keeping the original version
pin, and still enforces the live withdrawal view (only while connected; a
detached replica may only continue sessions it issued itself).

**Offline with live credentials.** A `detach()`ed replica keeps serving the
sessions it issued until their credentials expire — that is the window in
which the management service refuses to certify completion. It may not issue
new credentials while detached (management could not account for them).

**Auditability.** `Publisher.audit_log()` is append-only: every publish
(digest + provenance), credential issue, replica status change, withdrawal
request / blocker / completion is recorded with simulated time.
`Publisher.receipt(v)` returns the immutable publication receipt.

## Paper-album fulfilment (配货 / 出库)

`tilesvc/fulfillment.py` adds local, printer-free fulfilment for printed
topic atlases.  One *printed item* is exactly one page of one album; all
data is in memory and driven by the same simulated clock.

**Batches.** `FulfillmentService.register_batch(batch_id, version_id, page,
printed)` registers a uniquely identified print run of one page (a tile,
route index or composite) of a published version, with a positive item count.
`quarantine_batch(batch_id, quantity)` isolates still-printed items of a
batch: quarantined items are never allocated or shipped again.

**Page ids.** Pages are named canonically `tile:z/x/y`, `index:key` and
`composite:key`; helpers `tile_page`, `index_page`, `composite_page` build
them and `parse_page` validates them.

**Orders.** `place_order(order_id, accept_versions, pages, copies)` requires a
unique id, a preference-ordered duplicate-free list of at most three
published versions, a non-empty set of distinct page ids and a positive
album count.  Every candidate version must contain every required page.
All albums of one order use a single version and contain one item of each
page.  At most 12 undelivered orders exist locally
(`errors.OrderLimitExceeded`); delivered orders stop counting toward it.

**Allocation.** `allocate()` reallocates every undelivered order from scratch
and returns a new plan with a unique id (`p1`, `p2`, …).  Each reservation is
all-or-nothing and whole-album: stock the order cannot fully cover is never
half-reserved.  It maximises the number of orders holding a complete
reservation; ties are broken by walking orders in acceptance order, then by
version preference (earlier acceptable version wins), with a pending order
sorting after all candidate versions.  Only unsent, unquarantined items are
used; an item already shipped by any order is never counted; an index or
composite whose source tiles are withdrawn cannot be allocated (a withdrawn
tile likewise).  An order that has shipped is locked to the version it
shipped and never changes version.

**Plan invalidation.** Any new batch or order, quarantine, or withdrawal
touching a page that has batches invalidates the current plan at once — it can
no longer be used for outbound.  The undelivered remainders stay as order
remainders waiting for the next `allocate()`; prior reservations never block
the fresh plan.  Successful outbound only reduces that order's reservation and
never affects other orders.

**Outbound.** `ship(plan_id, order_id, copies, batch_quantities, request_id)`
requires the current valid plan, the order's id and the albums count, and
actual batch ids + quantities.  It never exceeds the order's reserved album
count, may draw one page from several batches, must deliver whole albums
(one item of every required page per album), and checks every batch is
actually available.  The receipt records order, version, albums and batches;
the undelivered remainder stays under allocation control.  Replaying the
same request id with identical content returns the original receipt; reusing
it with different content raises `errors.IdempotencyConflict`.

**History.** `shipment_history(order_id=..., batch_id=...)` returns recorded
deliveries even after the map is withdrawn or the batch quarantined: those
receipts are delivery evidence, never counted as available stock.

**Serialisation.** Every operation holds the service lock for its full
duration, and the publisher calls back into the service *outside* its own
lock, so allocation, outbound, quarantine, order entry and withdrawal each
appear as one complete execution order — no duplicate reservation and no
over-shipment.

The facade `tilesvc/fulfillment_api.py` exposes the same operations as plain
dicts, e.g.:

```python
from tilesvc.fulfillment_api import FulfillmentAPI
api = FulfillmentAPI(pub, clock)
api.register_batch("b-city", 1, "tile:0/0/0", 50)
api.register_batch("b-forest", 1, "tile:0/1/0", 50)
api.place_order("order-7", [1], ["tile:0/0/0", "tile:0/1/0"], 10)
plan = api.allocate()
api.ship(plan["plan_id"], "order-7", 10,
         {"b-city": 10, "b-forest": 10}, "req-7")
api.shipment_history(order_id="order-7")
```

## Printer reconciliation and tiered billing (印厂对账)

`tilesvc/reconciliation.py` bills **the printed pages actually used for
outbound**.  It sits on top of the fulfilment service and never invents stock
or deliveries: only committed outbound receipts count.  Reserved and
quarantined items never incur a fee, and a later map withdrawal does not
remove usage that already happened.

**Weeks.**  Derived from the same simulated clock: consecutive `604800`-second
(7-day) blocks starting at second 0.  `week_of(shipped_at)` (or
`api.week_of()`) decides the week of every receipt; usage never carries across
weeks.

**Factories and price tables.**  `register_factory(batch_id, factory)` assigns
an existing print batch to a printer.  `register_price_table(week, factory,
tiers)` registers that printer's table for one week.  A table covers every page
type and is a list of `(cumulative_quantity, unit_cents)` where the last tier
has no upper bound, e.g. `[(1000, 90), (5000, 75), (None, 60)]` means pages
1–1000 at 90¢, 1001–5000 at 75¢, then 60¢.  Both registrations are
**corrections**: re-registering moves or re-prices.  Re-assigning a batch
re-prices all its outbound lines in every week; correcting a table recomputes
that week and may move other lines into a different tier.

**Pricing order.**  Within one printer-week usage is ordered by actual delivery
time, then by batch id ascending inside a receipt; a line crossing a tier
boundary is charged per tier on the pages actually in each tier.

**Statements.**  `statement(week)` lists every printer with a change, and for
every actual outbound line its current amount, already-signed amount and the
difference still due, even when a printer's net is zero but a line still needs
settling.  If any outbound line of the week lacks a printer or a table, the
statement reports exactly those receipt lines in `missing`, sets
`can_open_bill` false, and `open_bill` raises `MissingConfiguration` until
configured.

**Bills.**  A week has **at most one pending bill**.  `open_bill(week)` lists
only the lines with a difference and records their exact amounts and origin;
it returns `None` when nothing differs.  While pending, the bill's content is
**fixed**: later shipments and corrections do not rewrite it.  Finance
`confirm_bill(bill_id)` signs exactly the listed differences (nothing more), or
`void_bill(bill_id)` records nothing and keeps the bill queryable.  Queries and
later bills show only the still-unsigned difference; amounts may be negative.

**Printers after a correction.**  If a batch moves from printer A to B, A's
already-signed charge is reversed on A (amount 0, negative difference) and B
records the corrected charge; lines that remain with A are re-priced, and both
printers stay listed if they still have any line to settle.

**Request ids and concurrency.**  Every finance operation accepts an optional
business `request_id`; an identical replay returns the first result, a reused
id with different content raises `IdempotencyConflict`.  `request_result(id)`
finds the first result without resending.  One service lock serialises
registration, bills and confirmation; a query never observes a partly-signed
bill and a replay never signs twice.

The facade exposes it as plain dicts:

```python
api.register_factory("b-city", "printer-A")
api.register_price_table(0, "printer-A", [(4, 100), (None, 80)])
api.statement(0)            # per factory: lines with amount / signed / difference
bill = api.open_bill(0)     # None if nothing differs
api.confirm_bill(bill["bill_id"])
api.billing_lines(0)        # signed lines now show difference_cents == 0
```

## Physical handover ledger (实物交接台账)

`tilesvc/handover.py` tracks every shipped album copy (册) once it leaves the
warehouse: how it was bound, and who is physically responsible for it right
now — a holder, a carrier with a waybill, or the carrier that registered the
loss.  It lives on the fulfilment service as `service.ledger` and is exposed
through the same facade.

**Tracked outbound.**  `api.ship_tracked(plan_id, order_id, copies,
batch_quantities, sources, first_holder, request_id)` reuses the existing
order / reservation / whole-album rules and additionally records the actual
binding sources: a list of `{"page", "batch_id", "first", "last"}` closed
copy ranges.  Copies of the receipt are numbered `1..copies`; `(receipt_id,
copy_no)` identifies one album.  Every required page must cover all copies
exactly once, each batch must print the page it is cited for, and per-batch
source totals must equal the declared quantities.  Material usage, stock
consumption, the outbound receipt and the first holder commit in one atomic
step.  The plain `ship` path still works; its receipts stay queryable but
have no copy-level records, and none can be fabricated from totals
(`errors.UntrackedReceipt`).  Printer reconciliation keeps billing the
original outbound usage of both paths.

**Waybills.**  A holder ships copy ranges — possibly from several receipts —
via `api.create_waybill(sender, carrier, recipient, items, request_id)`.
Only copies the sender actually holds may ship; afterwards the carrier is
responsible until each copy has a disposition.  Processing is per waybill
and may happen in batches:

* `api.sign_waybill(w, items, rid)` — the recipient signs for still-pending
  copies and immediately holds them (and may forward them on a new waybill,
  even before the rest of this waybill is settled);
* `api.return_waybill(w, items, rid)` — the carrier hands still-pending
  copies back to the sender, who may ship them again;
* `api.lose_waybill(w, items, rid)` — the carrier registers still-pending
  copies as lost; they have no usable holder any more, and the ledger keeps
  the carrier who bore the loss.

A waybill can never touch copies already processed on it — even if they
later return to the original sender — and copies never processed stay the
original carrier's responsibility.  Withdrawals (撤图) and quarantine never
rewrite the handover facts of copies already out of the warehouse.

**Queries.**  `api.waybill(w)` lists the original manifest merged into
pending / signed / returned / lost ranges.  `api.copies_query(receipt_id,
first, last)` returns the original outbound, every page's print batch, and
the current holder — or the responsible in-transit waybill + carrier, or the
waybill that registered the loss.  Adjacent copies with equal state and
source are merged into one range.

**Intervals, not copies.**  One binding or handover routinely covers tens of
millions of copies.  Inputs and outputs are closed ranges; storage and
processing follow the number of intervals submitted and formed, never the
copy count inside an interval (see `service.ledger.stats()`).

**Idempotency and atomicity.**  Every write takes a business request id: an
identical replay returns the first successful result, reusing the id with
different content raises `errors.IdempotencyConflict`.  One invalid range
rejects a whole multi-range request.  All operations are serialised (stock
guard for outbound, the ledger lock for waybills), so a query never observes
a copy on two waybills or in an unowned intermediate state.

```python
receipt = api.ship_tracked(
    plan["plan_id"], "order-7", 10, {"b-city": 10, "b-forest": 10},
    sources=[
        {"page": "tile:0/0/0", "batch_id": "b-city", "first": 1, "last": 10},
        {"page": "tile:0/1/0", "batch_id": "b-forest", "first": 1, "last": 10},
    ],
    first_holder="warehouse-east", request_id="req-8")
wb = api.create_waybill("warehouse-east", "carrier-1", "store-9",
                        [{"receipt_id": receipt["receipt_id"], "first": 1, "last": 10}],
                        "req-9")
api.sign_waybill(wb["waybill_id"],
                 [{"receipt_id": receipt["receipt_id"], "first": 1, "last": 6}], "req-10")
api.waybill(wb["waybill_id"])              # signed 1..6, pending 7..10
api.copies_query(receipt["receipt_id"], 1, 10)   # holder + source per copy range
```

## Example

```python
clock, pub, v1 = make_world(ttl=60.0)          # tests/fixtures.py
a = Replica("copy-a", pub, clock)
b = Replica("copy-b", pub, clock)
s = a.begin_browse(v1.version_id)              # reader 甲 pins v1
a.tile(s, 0, 1, 0)                             # first normal tile
a.detach()                                     # 甲 loses contact, keeps credential

ret = pub.request_retraction(1, tiles=[(0, 0, 0)])  # damaged tile withdrawn now
pub.complete_retraction(retraction_id=ret.retraction_id)  # raises CompletionBlocked(['copy-a'])

b.take_over(s)                                 # 乙 takes over the same session
b.tile(s, 1, 0, 0)                             # next normal tile: served
b.tile(s, 0, 0, 0)                             # withdrawn tile: Retracted
b.composite(s, "city-forest")                  # contaminated cache: refused

clock.advance(61)                              # 甲's credential expires
pub.complete_retraction(retraction_id=ret.retraction_id).complete  # now certifiable
```

Tests: `tests/test_publishing.py`, `tests/test_retraction.py`,
`tests/test_acceptance.py` (the 甲乙 scenario end to end),
`tests/test_fulfillment.py` (batch / order / allocation / outbound / history
scenarios above), `tests/test_reconciliation.py` (weeks, tiered pricing,
corrections, statements, bills, idempotency and concurrency), and
`tests/test_handover.py` (tracked outbound, waybills, per-copy queries,
interval scaling, handover concurrency).
