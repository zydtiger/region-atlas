"""Evidence: locate a quotation in its source text and store it with a `verified` flag."""

from __future__ import annotations

import unicodedata

import duckdb

from region_atlas.ids import evidence_id

MIN_QUOTE_CHARS = 12


def _normalize(text: str) -> tuple[str, list[int]]:
    """Keep letters and digits only, casefolded, with a map back to source offsets.

    Parsed PDFs and Markdown drop or add punctuation (dashes, emphasis marks, spacing), so the
    check compares the sequence of letters and digits, which a quotation must reproduce exactly.
    """
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(unicodedata.normalize("NFC", text)):
        if ch.isalnum():
            folded = ch.casefold()
            out.append(folded)
            index.extend([i] * len(folded))
    return "".join(out), index


def locate(quote: str, text: str) -> tuple[int, int] | None:
    """Offsets of `quote` in `text` (in its NFC form), or None if it does not occur."""
    needle, _ = _normalize(quote)
    if len(needle) < MIN_QUOTE_CHARS:
        return None
    hay, index = _normalize(text)
    pos = hay.find(needle)
    if pos < 0:
        return None
    return index[pos], index[pos + len(needle) - 1] + 1


def store_evidence(
    con: duckdb.DuckDBPyConnection,
    source_ref: str,
    quote: str,
    text: str | None,
    *,
    claim: str | None = None,
    snapshot_path: str | None = None,
) -> tuple[str, bool]:
    """Verify `quote` against `text` (when given) and insert the evidence row."""
    span = locate(quote, text) if text is not None else None
    start, end = span if span else (None, None)
    eid = evidence_id(source_ref, start, end, quote)
    con.execute(
        'INSERT OR IGNORE INTO evidence (evidence_id, source_ref, start, "end", quote, claim,'
        " verified, snapshot_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [eid, source_ref, start, end, quote, claim, span is not None, snapshot_path],
    )
    return eid, span is not None
