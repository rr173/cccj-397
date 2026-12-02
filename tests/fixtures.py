"""Test fixtures: a tiny map with tiles, indexes and cached composites.

Version 1 layout (z, x, y):
  (0,0,0) "city"        damaged tile used in the retraction tests
  (0,1,0) "forest"      normal neighbour
  (1,0,0) "coast"       independent
  (2,0,0) "river"       independent

Indexes:
  "routes"      derived from city + forest
  "coastal"     derived from coast only
  "tiles-index" derived from all four

Cached composites:
  "city-forest" derived from city + forest
  "coast"       derived from coast only
"""

from __future__ import annotations

from tilesvc.clock import ManualClock
from tilesvc.model import Tile, build_composite, build_index
from tilesvc.publisher import Publisher


def build_version_1(publisher: Publisher, editor_provenance=None):
    city = Tile(0, 0, 0, "city")
    forest = Tile(0, 1, 0, "forest")
    coast = Tile(1, 0, 0, "coast")
    river = Tile(2, 0, 0, "river")
    tiles = [city, forest, coast, river]
    indexes = {
        "routes": build_index("routes", "city->forest", [city, forest]),
        "coastal": build_index("coastal", "coast", [coast]),
        "tiles-index": build_index("tiles-index", "all", tiles),
    }
    derived = {
        "city-forest": build_composite("city-forest", "city+forest", [city, forest]),
        "coast": build_composite("coast", "coast", [coast]),
    }
    return publisher.publish(
        tiles, indexes, derived, notes="baseline", editor="editor-a",
        editor_provenance=editor_provenance,
    )


def make_world(ttl: float = 600.0, start: float = 0.0):
    clock = ManualClock(start)
    publisher = Publisher(clock, credential_ttl=ttl)
    v1 = build_version_1(publisher)
    return clock, publisher, v1
