"""Map content model: versions, tiles, cross-tile routing indices and caches.

A published *version* is an immutable bundle of tiles, routing indexes and
derived (composited / cached) images.  Readers are only ever handed data
belonging to the version they pinned at the start of a browsing session;
publishing a new version never mutates an old one.

Coordinates
-----------
``VersionId``  monotonically increasing integer per publish.
``tile``       (version_id, z, x, y) - a single rendered tile.
``index``      (version_id, key)     - a cross-tile routing / line index.
``composite``  (version_id, key)     - an image composited or cached from
               one or more tiles.

Both indexes and composites record the exact tiles they were derived from
(``sources``).  That is what makes it possible to know that a retracted tile
contaminates a particular index or cached image: any artefact whose sources
intersect the withdrawn tile set is tainted.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Dict, Iterable, Set, Tuple

TileKey = Tuple[int, int, int]  # (z, x, y)


@dataclass(frozen=True)
class Tile:
    z: int
    x: int
    y: int
    payload: str

    @property
    def key(self) -> TileKey:
        return (self.z, self.x, self.y)


@dataclass(frozen=True)
class IndexSnapshot:
    """A cross-tile routing index computed from tiles of one version."""

    key: str
    payload: str
    # Tiles whose content contributed to this index.  Withdrawing any of these
    # makes the index unsafe to serve (it could leak withdrawn data).
    sources: frozenset

    def tainted_by(self, withdrawn: Set[TileKey]) -> Set[TileKey]:
        return set(self.sources) & set(withdrawn)


@dataclass(frozen=True)
class DerivedImage:
    """A composite or cached image produced from one or more tiles."""

    key: str
    payload: str
    sources: frozenset

    def tainted_by(self, withdrawn: Set[TileKey]) -> Set[TileKey]:
        return set(self.sources) & set(withdrawn)


@dataclass
class MapVersion:
    version_id: int
    tiles: Dict[TileKey, Tile]
    indexes: Dict[str, IndexSnapshot]
    derived: Dict[str, DerivedImage]
    published_at: float
    notes: str = ""
    editor: str = ""
    # Provenance for multi-editor publishing: which version this was built on
    # and which editor supplied which parts.
    base_version: int | None = None
    editor_provenance: Dict[str, str] = field(default_factory=dict)

    def tile_keys(self) -> Set[TileKey]:
        return set(self.tiles)

    def digest(self) -> str:
        """Stable content digest, recorded into the audit log."""
        h = hashlib.sha256()
        for key in sorted(self.tiles):
            t = self.tiles[key]
            h.update(f"T{key}{t.payload}\n".encode())
        for key in sorted(self.indexes):
            ix = self.indexes[key]
            h.update(f"I{key}{ix.payload}{sorted(ix.sources)}\n".encode())
        for key in sorted(self.derived):
            d = self.derived[key]
            h.update(f"C{key}{d.payload}{sorted(d.sources)}\n".encode())
        return h.hexdigest()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"MapVersion(id={self.version_id}, tiles={len(self.tiles)}, "
            f"indexes={sorted(self.indexes)}, derived={sorted(self.derived)})"
        )


def build_index(key: str, payload: str, tiles: Iterable[Tile]) -> IndexSnapshot:
    """Build an index and record exactly which tiles contributed to it."""
    return IndexSnapshot(
        key=key,
        payload=payload,
        sources=frozenset(t.key for t in tiles),
    )


def build_composite(key: str, payload: str, tiles: Iterable[Tile]) -> DerivedImage:
    return DerivedImage(key=key, payload=payload, sources=frozenset(t.key for t in tiles))
