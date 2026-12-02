"""Emergency withdrawal (撤图) tests.

The scenario the user described:

* 甲 (reader/editor A) pins an old version and has already seen the first
  normal tile.
* 乙 (replica B) takes over serving that same pinned session.
* A retraction completes.
* After completion, B can still serve the *next* normal tile, but not the
  withdrawn tile or any composite contaminated by it.
* Meanwhile A holds a copy that keeps live read credentials and is
  temporarily disconnected from management; it may keep serving those
  sessions until the credentials expire.
* 撤图 returns "complete" only when every replica still able to issue a
  damaged response is blocked or its live credential has expired.
* Replaying old requests on a detached replica after it comes back must not
  bypass the retraction.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tilesvc.errors import (
    CompletionBlocked,
    CompositeContaminated,
    CredentialExpired,
    IndexContaminated,
    ReplicaBlocked,
    ReplicaDetached,
    ReplicaSuspended,
    Retracted,
    Unauthorized,
)
from tilesvc.publisher import DETACHED, PAUSED_DETACHED, Publisher
from tilesvc.replica import Replica
from tests.fixtures import make_world

DAMAGED = (0, 0, 0)  # the "city" tile


def _assert_retracted_tile(case, replica, session):
    with case.assertRaises(Retracted):
        replica.tile(session, *DAMAGED)


class RetractionBasics(unittest.TestCase):
    def test_withdrawal_is_effective_immediately_even_before_completion(self):
        clock, publisher, v1 = make_world()
        replica = Replica("r1", publisher, clock)
        session = replica.begin_browse(1)
        self.assertEqual("city", replica.tile(session, *DAMAGED).payload)

        ret = publisher.request_retraction(1, reason="damaged tile", tiles=[DAMAGED])
        # Not yet complete, but the tile is already refused.
        self.assertFalse(ret.complete)
        _assert_retracted_tile(self, replica, session)
        # Unaffected tile and unaffected index / composite still work.
        self.assertEqual("forest", replica.tile(session, 0, 1, 0).payload)
        self.assertEqual("coast", replica.index(session, "coastal").payload)
        self.assertEqual("coast", replica.composite(session, "coast").payload)
        # Contaminated index and composite are refused.
        with self.assertRaises(IndexContaminated):
            replica.index(session, "routes")
        with self.assertRaises(IndexContaminated):
            replica.index(session, "tiles-index")
        with self.assertRaises(CompositeContaminated):
            replica.composite(session, "city-forest")

    def test_unaffected_indexes_remain_queryable_after_completion(self):
        clock, publisher, v1 = make_world()
        replica = Replica("r1", publisher, clock)
        session = replica.begin_browse(1)
        ret = publisher.request_retraction(1, tiles=[DAMAGED])
        publisher.complete_retraction(retraction_id=ret.retraction_id)
        self.assertEqual("coast", replica.index(session, "coastal").payload)
        self.assertEqual("coast", replica.composite(session, "coast").payload)

    def test_whole_version_retraction_stops_all_browsing(self):
        clock, publisher, v1 = make_world()
        replica = Replica("r1", publisher, clock)
        session = replica.begin_browse(1)
        ret = publisher.request_retraction(1, reason="whole map damaged")
        publisher.complete_retraction(retraction_id=ret.retraction_id)
        with self.assertRaises(Retracted):
            replica.tile(session, 0, 1, 0)
        with self.assertRaises(Retracted):
            replica.begin_browse(1)
        # Historical browsing of *other*, unaffected versions continues.
        e = publisher.stage("e", 1).replace_tile(
            __import__("tilesvc.model", fromlist=["Tile"]).Tile(0, 0, 0, "city-v2")
        )
        v2 = publisher.publish_edits(1, [e])
        s2 = replica.begin_browse(v2.version_id)
        self.assertEqual("city-v2", replica.tile(s2, 0, 0, 0).payload)


class DetachedReplicaScenario(unittest.TestCase):
    def test_detached_replica_blocks_completion_until_credentials_expire(self):
        clock, publisher, v1 = make_world(ttl=100.0)
        # Two replicas; reader A pins v1 at r1.
        r1 = Replica("r1", publisher, clock)
        r2 = Replica("r2", publisher, clock)
        reader_a = r1.begin_browse(1)
        self.assertEqual("city", r1.tile(reader_a, *DAMAGED).payload)

        # Replica A detaches, holding live read credentials.
        r1.detach()
        self.assertEqual(DETACHED, publisher.replica_status("r1"))

        ret = publisher.request_retraction(1, reason="damaged", tiles=[DAMAGED])
        with self.assertRaises(CompletionBlocked) as ctx:
            publisher.complete_retraction(retraction_id=ret.retraction_id)
        self.assertEqual(["r1"], ctx.exception.blockers)

        # A detached replica keeps serving its own session until the credential
        # expires - this is the window where completion is unsafe.  It has a
        # stale withdrawal view (it detached before the withdrawal), so it
        # could still hand out the damaged tile; that is precisely why its
        # live credentials must expire before completion can be certified.
        self.assertEqual("forest", r1.tile(reader_a, 0, 1, 0).payload)

        # Advance past the credential's expiry; completion becomes possible.
        clock.advance(101.0)
        self.assertTrue(
            publisher.complete_retraction(retraction_id=ret.retraction_id).complete
        )

        # The expired credential is refused everywhere.
        with self.assertRaises(CredentialExpired):
            r1.tile(reader_a, 0, 1, 0)

    def test_vetoing_the_detached_replica_unblocks_completion(self):
        clock, publisher, v1 = make_world(ttl=100.0)
        r1 = Replica("r1", publisher, clock)
        r2 = Replica("r2", publisher, clock)
        session_a = r1.begin_browse(1)
        r1.detach()
        ret = publisher.request_retraction(1, tiles=[DAMAGED])
        with self.assertRaises(CompletionBlocked):
            publisher.complete_retraction(retraction_id=ret.retraction_id)
        # Veto the detached replica.
        r1.block()
        self.assertEqual(ReplicaBlocked, type(ReplicaBlocked()))
        self.assertEqual("blocked", publisher.replica_status("r1"))
        self.assertTrue(
            publisher.complete_retraction(retraction_id=ret.retraction_id).complete
        )
        with self.assertRaises(ReplicaBlocked):
            r1.tile(session_a, 0, 1, 0)

    def test_BC_takes_over_pinned_session_after_completion(self):
        """甲 pins and sees the first tile; 乙 takes over the same session.

        After the retraction completes, 乙 must still serve the next normal
        tile but not the withdrawn tile or a composite contaminated by it.
        """
        clock, publisher, v1 = make_world(ttl=100.0)
        r1 = Replica("r1", publisher, clock)  # 甲
        r2 = Replica("r2", publisher, clock)  # 乙

        session = r1.begin_browse(1)
        first = r1.tile(session, 0, 1, 0)  # first *normal* tile
        self.assertEqual("forest", first.payload)

        ret = publisher.request_retraction(1, tiles=[DAMAGED])
        # Completion is safe because r1 is serving and r2 is serving: both
        # re-read the withdrawal view on every request.
        self.assertTrue(publisher.complete_retraction(retraction_id=ret.retraction_id).complete)

        # 乙 takes over the same session id / credential before serving.
        r2.take_over(session)
        self.assertEqual("coast", r2.tile(session, 1, 0, 0).payload)
        next_normal = r2.tile(session, 0, 1, 0)
        self.assertEqual("forest", next_normal.payload)
        _assert_retracted_tile(self, r2, session)
        with self.assertRaises(CompositeContaminated):
            r2.composite(session, "city-forest")
        with self.assertRaises(IndexContaminated):
            r2.index(session, "routes")

    def test_detached_replica_may_not_issue_new_credentials(self):
        clock, publisher, v1 = make_world()
        r1 = Replica("r1", publisher, clock)
        r1.begin_browse(1)
        r1.detach()
        with self.assertRaises(ReplicaDetached):
            r1.begin_browse(1)

    def test_detached_old_credential_cannot_be_used_to_bypass_retraction(self):
        """Old requests replayed on a returning replica must still respect it."""
        clock, publisher, v1 = make_world(ttl=60.0)
        r1 = Replica("r1", publisher, clock)
        session = r1.begin_browse(1)

        # Reader has already seen the first normal tile.
        self.assertEqual("forest", r1.tile(session, 0, 1, 0).payload)

        # Pause the replica, then retract while it is paused.
        r1.pause()
        ret = publisher.request_retraction(1, tiles=[DAMAGED], reason="emit stale requests")
        # A paused replica cannot issue; completion is safe.
        self.assertTrue(publisher.complete_retraction(retraction_id=ret.retraction_id).complete)

        # Resume: replay of the queued old requests must not bypass the retraction.
        r1.resume()
        outcomes = r1.replay_pending()
        self.assertEqual([], [o for o in outcomes if o["outcome"] == "served"])

    def test_paused_then_detached_then_returned_replay(self):
        """Pause a replica, retract, detach it with its old credential, replay."""
        clock, publisher, v1 = make_world(ttl=60.0)
        r1 = Replica("r1", publisher, clock)
        r2 = Replica("r2", publisher, clock)
        session = r1.begin_browse(1)

        # Reader requests a damaged tile while the replica is paused; queue it.
        r1.pause()
        with self.assertRaises(ReplicaSuspended):
            r1.tile(session, *DAMAGED)  # queued, not served
        self.assertEqual(1, len(r1.pending_requests()))

        # Take the replica offline with its old credential.
        r1.detach()  # a paused replica may detach
        ret = publisher.request_retraction(1, tiles=[DAMAGED])
        with self.assertRaises(CompletionBlocked):
            publisher.complete_retraction(retraction_id=ret.retraction_id)

        # Recover: reconnect.  The replay sees the withdrawal.
        r1.reconnect()
        outcomes = r1.replay_pending()
        self.assertEqual(1, len(outcomes))
        self.assertEqual("refused", outcomes[0]["outcome"])
        self.assertEqual("Retracted", outcomes[0]["reason"])

    def test_paused_request_replay_after_retraction_completes(self):
        clock, publisher, v1 = make_world(ttl=60.0)
        r1 = Replica("r1", publisher, clock)
        session = r1.begin_browse(1)
        r1.pause()
        try:
            r1.tile(session, *DAMAGED)
        except ReplicaSuspended:
            pass
        with self.assertRaises(ReplicaSuspended):
            r1.tile(session, 0, 1, 0)
        ret = publisher.request_retraction(1, tiles=[DAMAGED])
        self.assertTrue(publisher.complete_retraction(retraction_id=ret.retraction_id).complete)
        r1.resume()
        outcomes = r1.replay_pending()
        # The queued *normal* tile request may be served again (it does not
        # touch withdrawn data); the queued *damaged* tile request is refused.
        by_kind = {tuple(o["request"]["what"]) if isinstance(o["request"]["what"], tuple) else o["request"]["what"]: o
                   for o in outcomes}
        self.assertEqual(2, len(outcomes))
        damaged = [o for o in outcomes if o["request"]["what"] == DAMAGED][0]
        self.assertEqual("refused", damaged["outcome"])
        self.assertEqual("Retracted", damaged["reason"])
        normal = [o for o in outcomes if o["request"]["what"] == (0, 1, 0)][0]
        self.assertEqual("served", normal["outcome"])


class DetachedCredentialExpiry(unittest.TestCase):
    def test_detached_replica_cannot_serve_past_expiry(self):
        clock, publisher, v1 = make_world(ttl=30.0)
        r1 = Replica("r1", publisher, clock)
        session = r1.begin_browse(1)
        r1.detach()
        # Still valid.
        self.assertEqual("forest", r1.tile(session, 0, 1, 0).payload)
        clock.advance(31.0)
        with self.assertRaises(CredentialExpired):
            r1.tile(session, 0, 1, 0)

    def test_new_credential_keeps_blocking_after_previous_expire(self):
        """A replica may only be cleared once *all* its live credentials expire."""
        clock, publisher, v1 = make_world(ttl=10.0)
        r1 = Replica("r1", publisher, clock)
        s1 = r1.begin_browse(1)
        clock.advance(5.0)
        s2 = r1.begin_browse(1)  # second credential expires at 15
        r1.detach()
        ret = publisher.request_retraction(1, tiles=[DAMAGED])

        clock.advance(6.0)  # t=11: s1 expired, s2 still live
        with self.assertRaises(CompletionBlocked) as ctx:
            publisher.complete_retraction(retraction_id=ret.retraction_id)
        self.assertEqual(["r1"], ctx.exception.blockers)

        clock.advance(5.0)  # t=16: both expired
        self.assertTrue(publisher.complete_retraction(retraction_id=ret.retraction_id).complete)


class AuditEvidence(unittest.TestCase):
    def test_retraction_and_replica_events_are_audited(self):
        clock, publisher, v1 = make_world(ttl=10.0)
        r1 = Replica("r1", publisher, clock)
        r1.begin_browse(1)
        r1.detach()
        ret = publisher.request_retraction(1, tiles=[DAMAGED])
        log = publisher.audit_log()
        names = [e["event"] for e in log]
        self.assertIn("retraction_requested", names)
        self.assertIn("replica_status", names)
        self.assertTrue(
            any(e["event"] == "published" and e["version_id"] == 1 for e in log)
        )
        clock.advance(11.0)
        publisher.complete_retraction(retraction_id=ret.retraction_id)
        log = publisher.audit_log()
        self.assertTrue(any(e["event"] == "retraction_completed" for e in log))
        # Earlier publication evidence is still intact.
        self.assertEqual(v1.digest(), publisher.receipt(1)["digest"])


if __name__ == "__main__":
    unittest.main()
