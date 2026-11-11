"""Identity helpers for the `type:authority:native-id` scheme."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time

ENTITY_TYPES = {"place", "org", "person", "work", "instrument", "topic", "corridor"}
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ARXIV_VERSION = re.compile(r"v\d+$")


def entity_id(entity_type: str, authority: str, native_id: str) -> str:
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"unknown entity type: {entity_type}")
    if not authority or not native_id:
        raise ValueError("authority and native_id are required")
    return f"{entity_type}:{authority}:{native_id}"


def split_id(value: str) -> tuple[str, str, str]:
    """Split a canonical ID into (type, authority, native_id)."""
    parts = value.split(":", 2)
    if len(parts) != 3 or parts[0] not in ENTITY_TYPES:
        raise ValueError(f"not a canonical ID: {value}")
    return parts[0], parts[1], parts[2]


def corridor_id(a: str, b: str) -> str:
    """A corridor has no direction: its ID is the two place IDs, sorted."""
    for place in (a, b):
        if split_id(place)[0] != "place":
            raise ValueError(f"corridor endpoint is not a place: {place}")
    if a == b:
        raise ValueError("a corridor needs two distinct places")
    first, second = sorted((a, b))
    return f"corridor:{first}~{second}"


def corridor_places(value: str) -> tuple[str, str]:
    if not value.startswith("corridor:"):
        raise ValueError(f"not a corridor ID: {value}")
    first, sep, second = value.removeprefix("corridor:").partition("~")
    if not sep:
        raise ValueError(f"not a corridor ID: {value}")
    return first, second


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def work_id(*, doi: str | None = None, arxiv: str | None = None, pmid: str | None = None) -> str:
    """Canonical work ID: arXiv DOIs map to the arXiv ID, which drops its version suffix.

    The result matches the `id` field of research-digest run files after the `work:` prefix.
    """
    if doi:
        doi = doi.lower().removeprefix("https://doi.org/")
        if doi.startswith("10.48550/arxiv."):
            arxiv = doi.removeprefix("10.48550/arxiv.")
        else:
            return f"work:doi:{doi}"
    if arxiv:
        return f"work:arxiv:{_ARXIV_VERSION.sub('', arxiv.lower().removeprefix('arxiv:'))}"
    if pmid:
        return f"work:pmid:{pmid}"
    raise ValueError("a work needs a DOI, arXiv ID, or PMID")


def event_id(authority: str, native_id: str, subtype: str | None = None) -> str:
    base = f"evt:{authority}:{native_id}"
    return f"{base}:{subtype}" if subtype else base


def evidence_id(source_ref: str, start: int | None, end: int | None, quote: str) -> str:
    payload = json.dumps([source_ref, start, end, quote], ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def question_key(footprint: list[str], layer: str, topic: str | None, question: str) -> str:
    normalized = " ".join(question.lower().split())
    payload = json.dumps([sorted(set(footprint)), layer, topic or "", normalized])
    return hashlib.sha256(payload.encode()).hexdigest()


def ulid() -> str:
    """A 26-character ULID: 48-bit millisecond time plus 80 random bits."""
    value = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10))
    return "".join(_CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5))
