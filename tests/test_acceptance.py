"""End-to-end acceptance test mirroring the user's scenario.

Roles:
  甲 - reader pinned to a fixed old version; has already seen the first
       normal tile when the withdrawal is requested.
  乙 - replica that takes over that same pinned browsing session.
  The replica 甲 was browsing on is called "copy-a" (disconnected, holding an
  old read credential for a time); 乙 is "copy-b" and stays connected.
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
    Retracted,
)
from tilesvc.replica import Replica
from tests.fixtures import make_world

DAMAGED = (0, 0, 0)  # the "city" tile


class AcceptanceScenario(unittest.TestCase):
    def setUp(self):
        # Version 1 of the map.  A credential TTL of 60 simulated seconds.
        self.clock, self.publisher, self.v1 = make_world(ttl=60.0)

    def publish_editor_pair_and_new_version(self):
        """Two editor groups separately replace tiles and fix cross-tile indexes."""
        from tilesvc.model import Tile, build_composite, build_index

        # Editor group one: replace two tiles.
        tiles = self.publisher.stage("tiles-editor", base_version=1)
        tiles.replace_tile(Tile(0, 0, 0, "city-fixed"))
        tiles.replace_tile(Tile(0, 1, 0, "forest-fixed"))
        tiles.note("replaced two tiles")

        # Editor group two: correct the cross-tile route index and the cached
        # composite that spans those tiles.
        city_fixed = Tile(0, 0, 0, "city-fixed")
        forest_fixed = Tile(0, 1, 0, "forest-fixed")
        indexes = self.publisher.stage("index-editor", base_version=1)
        indexes.correct_index(
            build_index("routes", "city-fixed->forest-fixed", [city_fixed, forest_fixed])
        )
        indexes.add_cached_image(
            build_composite("city-forest", "city-fixed+forest-fixed", [city_fixed, forest_fixed])
        )
        indexes.note("corrected line index spanning two tiles")

        return self.publisher.publish_edits(1, [tiles, indexes])

    def test_full_scenario(self):
        # ---------------------------------------------------------- 1. publish
        v2 = self.publish_editor_pair_and_new_version()
        self.assertEqual(2, v2.version_id)

        # ------------------------------------------------------- 2. reader 甲
        # 甲 browses version 1 and has already seen the first *normal* tile.
        copy_a = Replica("copy-a", self.publisher, self.clock)  # 甲's replica
        session = copy_a.begin_browse(1)
        seen = copy_a.tile(session, 0, 1, 0)
        self.assertEqual("forest", seen.payload)

        # 甲's replica is temporarily cut off from management but still holds
        # a live read credential - it may serve until that credential expires.
        copy_a.detach()
        self.assertEqual("detached", self.publisher.replica_status("copy-a"))

        # ------------------------------------------------------- 3. withdrawal
        ret = self.publisher.request_retraction(
            1, reason="(0,0,0) damaged", tiles=[DAMAGED], requester="ops"
        )
        # The damaged tile is already refused everywhere connected the instant
        # the withdrawal is requested - before completion.
        self.assertFalse(ret.complete)

        # Completion must NOT be reported yet: copy-a may still hand out a
        # damaged response (it is detached with a live credential).
        with self.assertRaises(CompletionBlocked) as ctx:
            self.publisher.complete_retraction(retraction_id=ret.retraction_id)
        self.assertEqual(["copy-a"], ctx.exception.blockers)

        # ---------------------------------------------------- 4. 乙 takes over
        copy_b = Replica("copy-b", self.publisher, self.clock)  # 乙
        copy_b.take_over(session)

        # 乙 can still serve the *next* normal tile from the same pinned version.
        next_tile = copy_b.tile(session, 1, 0, 0)
        self.assertEqual("coast", next_tile.payload)
        self.assertEqual("forest", copy_b.tile(session, 0, 1, 0).payload)

        # ... but not the withdrawn tile...
        with self.assertRaises(Retracted):
            copy_b.tile(session, *DAMAGED)
        # ... nor the composite / index contaminated by it.
        with self.assertRaises(CompositeContaminated):
            copy_b.composite(session, "city-forest")
        with self.assertRaises(IndexContaminated):
            copy_b.index(session, "routes")
        # ... while unaffected cached artefacts and indexes remain available.
        self.assertEqual("coast", copy_b.composite(session, "coast").payload)
        self.assertEqual("coast", copy_b.index(session, "coastal").payload)

        # --------------------------------------------- 5. historical & index
        # Historical (normal, unaffected) versions are still browseable, and so
        # is the corrected newer version through its own pinned sessions.
        s_old = copy_b.begin_browse(1)
        self.assertEqual("forest", copy_b.tile(s_old, 0, 1, 0).payload)
        s_new = copy_b.begin_browse(2)
        self.assertEqual("city-fixed", copy_b.tile(s_new, *DAMAGED).payload)
        self.assertEqual(
            "city-fixed->forest-fixed", copy_b.index(s_new, "routes").payload
        )

        # ---------------- 6. resume the old copy, replay its stale requests --
        # Send copy-a back to management carrying its old credential.  Any
        # stale request is evaluated against the current withdrawal view, so
        # this must not be able to bypass the withdrawal.
        copy_a.reconnect()
        with self.assertRaises(Retracted):
            copy_a.tile(session, *DAMAGED)
        with self.assertRaises(CompositeContaminated):
            copy_a.composite(session, "city-forest")
        copy_a.sync()

        # ---------------------------------------------------- 7. completion
        # copy-a is now connected (so it re-reads the withdrawal view) and
        # copy-b is connected; no detached copy holds live credentials, so
        # completion can be certified.
        self.assertTrue(
            self.publisher.complete_retraction(retraction_id=ret.retraction_id).complete
        )

        # After completion neither replica may hand out the withdrawn tile,
        # even using the old browsing session id.
        with self.assertRaises(Retracted):
            copy_b.tile(session, *DAMAGED)
        with self.assertRaises(Retracted):
            copy_a.tile(session, *DAMAGED)
        # Normal browsing of the same version continues.
        self.assertEqual("coast", copy_b.tile(session, 1, 0, 0).payload)

        # ----------------------------------------------- 8. audit / evidence
        log = self.publisher.audit_log()
        self.assertTrue(any(e["event"] == "retraction_requested" for e in log))
        self.assertTrue(any(e["event"] == "retraction_completed" for e in log))
        self.assertTrue(
            any(e["event"] == "published" and e["version_id"] == 2 for e in log)
        )
        # Publication evidence for v1 (including the editor provenance) is intact.
        receipt = self.publisher.receipt(1)
        self.assertEqual(self.v1.digest(), receipt["digest"])
        self.assertIn("tile:(0, 0, 0)", self.publisher.receipt(2)["editor_provenance"])

    def test_detached_copy_stops_once_credential_expires(self):
        copy_a = Replica("copy-a", self.publisher, self.clock)
        session = copy_a.begin_browse(1)
        self.assertEqual("forest", copy_a.tile(session, 0, 1, 0).payload)
        copy_a.detach()

        ret = self.publisher.request_retraction(1, tiles=[DAMAGED])
        with self.assertRaises(CompletionBlocked):
            self.publisher.complete_retraction(retraction_id=ret.retraction_id)

        # Not complete: copy-a's live credential allows it to serve for now.
        self.assertEqual("forest", copy_a.tile(session, 0, 1, 0).payload)
        self.clock.advance(61.0)
        # Its credential has expired; it can serve nothing more.
        with self.assertRaises(CredentialExpired):
            copy_a.tile(session, 0, 1, 0)
        self.assertTrue(
            self.publisher.complete_retraction(retraction_id=ret.retraction_id).complete
        )

    def test_vetoing_the_detached_copy_unblocks_completion(self):
        copy_a = Replica("copy-a", self.publisher, self.clock)
        copy_a.begin_browse(1)
        copy_a.detach()
        ret = self.publisher.request_retraction(1, tiles=[DAMAGED])
        with self.assertRaises(CompletionBlocked):
            self.publisher.complete_retraction(retraction_id=ret.retraction_id)
        copy_a.block()
        self.assertTrue(
            self.publisher.complete_retraction(retraction_id=ret.retraction_id).complete
        )


if __name__ == "__main__":
    unittest.main()
