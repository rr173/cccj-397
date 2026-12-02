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
  deterministic testing.

Everything runs on standard library `unittest` (no pytest/pip required).

```
python3 -I -m unittest discover -s tests -t .      # 24 tests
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
`tests/test_acceptance.py` (the 甲乙 scenario end to end).
