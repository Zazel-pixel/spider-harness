from dataclasses import dataclass


@dataclass(frozen=True)
class SeedObject:
    code: str
    collection: str


@dataclass(frozen=True)
class Metadata:
    title: str
    year: int
    tags: tuple[str, ...]


@dataclass(frozen=True)
class Event:
    id: str
    op: str
    code: str
    revision: int
    metadata: Metadata | None = None


@dataclass(frozen=True)
class Draft:
    revision: int
    metadata: Metadata


@dataclass
class Entry:
    seed: SeedObject
    draft: Draft | None = None
    approved: int | None = None
    public_revision: int | None = None
