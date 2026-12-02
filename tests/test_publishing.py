"""Publication, multi-editor merging, and historical browsing tests."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tilesvc.errors import PublishingConflict, UnknownVersion
from tilesvc.model import Tile, build_index
from tilesvc.replica import Replica
from tests.fixtures import make_world


class PublishingTests(unittest.TestCase):
    def test_publish_is_append_only_and_numbered(self):
        clock, publisher, v1 = make_world()
        self.assertEqual(1, v1.version_id)
        self.assertEqual([1], publisher.published_versions())
        v2 = publisher.publish(list(v1.tiles.values()), v1.indexes, v1.derived, notes="next")
        self.assertEqual(2, v2.version_id)
        self.assertEqual([1, 2], publisher.published_versions())
        self.assertEqual(v1.digest(), publisher.version(1).digest())

    def test_editors_replace_tiles_and_correct_indexes_in_one_version(self):
        clock, publisher, v1 = make_world()
        group_a = publisher.stage("editor-a", base_version=1)
        group_a.replace_tile(Tile(0, 0, 0, "city-v2"))
        group_a.replace_tile(Tile(0, 1, 0, "forest-v2"))
        group_a.note("replaced damaged tiles")

        group_b = publisher.stage("editor-b", base_version=1)
        group_b.correct_index(
            build_index(
                "routes",
                "city-v2->forest-v2",
                [Tile(0, 0, 0, "city-v2"), Tile(0, 1, 0, "forest-v2")],
            )
        )
        group_b.note("fixed cross-tile route index")

        v2 = publisher.publish_edits(base_version=1, edits=[group_a, group_b])
        self.assertEqual(2, v2.version_id)
        self.assertEqual("city-v2", v2.tiles[(0, 0, 0)].payload)
        self.assertEqual("city-v2->forest-v2", v2.indexes["routes"].payload)
        self.assertEqual("editor-a", v2.editor_provenance["tile:(0, 0, 0)"])
        self.assertEqual("editor-b", v2.editor_provenance["index:routes"])
        receipt = publisher.receipt(2)
        self.assertEqual("editor-b", receipt["editor_provenance"]["index:routes"])
        self.assertEqual(1, receipt["base_version"])
        self.assertTrue(receipt["digest"])

    def test_conflicting_editor_writes_are_rejected(self):
        clock, publisher, v1 = make_world()
        a = publisher.stage("a", 1).replace_tile(Tile(0, 0, 0, "one"))
        b = publisher.stage("b", 1).replace_tile(Tile(0, 0, 0, "two"))
        with self.assertRaises(PublishingConflict):
            publisher.publish_edits(1, [a, b])
        self.assertEqual([1], publisher.published_versions())

    def test_stale_base_merge_is_rejected(self):
        clock, publisher, v1 = make_world()
        publisher.publish(list(v1.tiles.values()), v1.indexes, v1.derived)
        a = publisher.stage("a", 1).replace_tile(Tile(0, 0, 0, "stale"))
        with self.assertRaises(PublishingConflict):
            publisher.publish_edits(1, [a])

    def test_publishing_does_not_disturb_pinned_historical_browse(self):
        clock, publisher, v1 = make_world()
        replica = Replica("r1", publisher, clock)
        session = replica.begin_browse(1)
        self.assertEqual("city", replica.tile(session, 0, 0, 0).payload)

        group_a = publisher.stage("a", 1).replace_tile(Tile(0, 0, 0, "city-v2"))
        publisher.publish_edits(1, [group_a])
        replica.sync()

        self.assertEqual("city", replica.tile(session, 0, 0, 0).payload)
        self.assertEqual("forest", replica.tile(session, 0, 1, 0).payload)
        self.assertEqual("city->forest", replica.index(session, "routes").payload)
        self.assertEqual(
            "city+forest", replica.composite(session, "city-forest").payload
        )

        new_session = replica.begin_browse(2)
        self.assertEqual("city-v2", replica.tile(new_session, 0, 0, 0).payload)

    def test_history_of_normal_versions_is_browseable(self):
        clock, publisher, v1 = make_world()
        for i in range(2, 5):
            e = publisher.stage(f"e{i}", i - 1)
            e.replace_tile(Tile(2, 0, 0, f"river-{i}"))
            publisher.publish_edits(i - 1, [e])
        replica = Replica("r", publisher, clock)
        replica.sync()
        for vid in (1, 2, 3, 4):
            s = replica.begin_browse(vid)
            self.assertEqual("forest", replica.tile(s, 0, 1, 0).payload)
        self.assertEqual(
            "river-4", replica.tile(replica.begin_browse(4), 2, 0, 0).payload
        )

    def test_unknown_version_is_not_served(self):
        clock, publisher, v1 = make_world()
        replica = Replica("r", publisher, clock)
        with self.assertRaises(UnknownVersion):
            replica.begin_browse(99)

    def test_publication_evidence_is_auditable(self):
        clock, publisher, v1 = make_world()
        log = publisher.audit_log()
        pub = [e for e in log if e["event"] == "published"]
        self.assertEqual(1, len(pub))
        self.assertEqual(v1.digest(), pub[0]["digest"])
        # The receipt survives later publishes untouched.
        publisher.publish(list(v1.tiles.values()), v1.indexes, v1.derived)
        self.assertEqual(v1.digest(), publisher.receipt(1)["digest"])
        self.assertEqual(pub[0]["digest"], publisher.receipt(1)["digest"])


if __name__ == "__main__":
    unittest.main()
