from __future__ import annotations

import json
from pathlib import Path

import pytest

from region_atlas import metrics
from region_atlas.ingest import digest
from region_atlas.ingest.openalex import hub_weights
from region_atlas.store import connect, init_workspace, insert_rows


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    init_workspace(tmp_path / "ws")
    return tmp_path / "ws"


def test_hub_weights_split_by_author_and_institution() -> None:
    inst_hub = {"I1": ("place:csa:148", 10), "I2": ("place:csa:488", 5)}
    work = {
        "authorships": [
            {
                "institutions": [
                    {"id": "https://openalex.org/I1", "lineage": ["https://openalex.org/I1"]}
                ]
            },
            {
                "institutions": [
                    # child institution counts through its lineage
                    {
                        "id": "https://openalex.org/I9",
                        "lineage": ["https://openalex.org/I9", "https://openalex.org/I2"],
                    },
                    {"id": "https://openalex.org/I7", "lineage": ["https://openalex.org/I7"]},
                ]
            },
            {"institutions": []},
            {"institutions": [{"id": "https://openalex.org/I1"}]},
        ]
    }
    weights = hub_weights(work, inst_hub)
    assert weights == {"place:csa:148": 0.5, "place:csa:488": 0.125}


def _run(root: Path, name: str, gaps: dict[str, str]) -> None:
    run = root / name
    (run / "texts").mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "since": "2026-11-02",
                "until": "2026-11-09",
                "completed": ["collect", "score"],
                "gaps": gaps,
            }
        )
    )
    items = [
        {
            "id": "arxiv:2611.00001",
            "kind": "paper",
            "title": "A vision-language model for whole slide images",
            "published": "2026-11-03",
            "categories": ["cs.CV"],
            "scores": {"field": "Biomedical AI"},
            "url": "u",
        },
        {"id": "gh:org/repo", "kind": "repo", "title": "repo", "published": "2026-11-03"},
    ]
    (run / "scored.jsonl").write_text("\n".join(json.dumps(i) for i in items))
    (run / "cards.json").write_text(
        json.dumps([{"id": "arxiv:2611.00001", "title": "T", "field": "Biomedical AI"}])
    )
    (run / "readings.json").write_text(
        json.dumps(
            [
                {
                    "id": "arxiv:2611.00001",
                    "title": "T",
                    "claims": [
                        {
                            "claim": "c1",
                            "quote": "reaches 91% accuracy on the held-out set",
                            "verified": True,
                        },
                        {
                            "claim": "c2",
                            "quote": "this sentence is not in the text at all",
                            "verified": True,
                        },
                        {
                            "claim": "c3",
                            "quote": "skipped because the digest did not verify it",
                            "verified": False,
                        },
                    ],
                }
            ]
        )
    )
    (run / "texts" / "arxiv_2611.00001.md").write_text(
        "Results. It reaches 91% accuracy on the\nheld-out set."
    )


def test_digest_scan_is_idempotent_and_records_gaps(workspace: Path, tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "2026-11-09", {"preprints": "timeout"})
    with connect(workspace) as con:
        first = digest.scan(con, runs)
        assert first.runs_imported == ["2026-11-09"]
        assert (first.new_events, first.cards, first.evidence, first.evidence_verified) == (
            1,
            2,
            2,
            1,
        )
        topics = {r[0] for r in con.execute("SELECT topic_id FROM event_topic").fetchall()}
        assert topics == {
            "topic:ai.applications.health",
            "topic:ai.vision",
            "topic:bio.pathology.computational",
            "topic:ai.multimodal",
        }
        second = digest.scan(con, runs)
        assert second.runs_imported == [] and second.new_events == 0
        assert con.execute("SELECT count(*) FROM source_gap").fetchone() == (1,)

        # OpenAlex attributes the same work later: the card gains its place on the next scan.
        insert_rows(
            con,
            "event_place",
            [
                {
                    "event_id": "evt:arxiv:2611.00001",
                    "place_id": "place:csa:148",
                    "role": "subject",
                    "weight": 0.5,
                    "basis": "affiliation",
                }
            ],
        )
        assert digest.scan(con, runs).places_attached == 2


def test_metric_build_counts_and_coverage(workspace: Path, tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "2026-11-09", {"preprints": "timeout"})
    with connect(workspace) as con:
        digest.scan(con, runs)
        insert_rows(
            con,
            "event",
            [
                {
                    "event_id": "evt:doi:x",
                    "event_type": "work.published",
                    "occurred_at": "2026-11-04",
                    "time_precision": "day",
                    "derivation": "source",
                    "source": "openalex",
                    "producer": "t",
                },
                {
                    "event_id": "evt:inferred",
                    "event_type": "work.published",
                    "occurred_at": "2026-11-04",
                    "time_precision": "day",
                    "derivation": "inferred",
                    "source": "agent",
                    "producer": "t",
                },
            ],
        )
        insert_rows(
            con,
            "event_place",
            [
                {
                    "event_id": "evt:doi:x",
                    "place_id": "place:csa:148",
                    "role": "subject",
                    "weight": 0.25,
                    "basis": "affiliation",
                },
                {
                    "event_id": "evt:doi:x",
                    "place_id": "place:hub:shenzhen",
                    "role": "subject",
                    "weight": 0.5,
                    "basis": "affiliation",
                },
                {
                    "event_id": "evt:inferred",
                    "place_id": "place:csa:148",
                    "role": "subject",
                    "weight": 1.0,
                    "basis": "mention",
                },
            ],
        )
        # OpenAlex later attributes the digest's paper to Boston; the digest gap stays off Boston.
        insert_rows(
            con,
            "event_place",
            [
                {
                    "event_id": "evt:arxiv:2611.00001",
                    "place_id": "place:csa:148",
                    "role": "subject",
                    "weight": 1.0,
                    "basis": "affiliation",
                }
            ],
        )
        insert_rows(
            con,
            "event_topic",
            [
                {
                    "event_id": "evt:doi:x",
                    "topic_id": "topic:ai.language",
                    "weight": 1.0,
                    "method": "t",
                }
            ],
        )
        metrics.build(con)

        def value(scope: str, topic: str, counting: str) -> tuple[float, str]:
            rows = metrics.query(
                con, metric_id="papers", scopes=[scope], topics=[topic], counting=counting
            )
            assert len(rows) == 1
            return rows[0]["value"], rows[0]["coverage"]  # type: ignore[return-value]

        assert value("place:csa:148", "topic:ai", "fractional") == (1.25, "complete")
        assert value("place:csa:148", "topic:ai", "whole") == (2, "complete")  # inferred excluded
        assert value("place:iso:CN", "topic:ai.language", "fractional") == (0.5, "complete")
        assert value("place:m49:001", "topic:*", "whole") == (2, "gap")  # digest gap feeds World
        assert value("place:m49:001", "topic:bio", "whole") == (1, "gap")


def test_moves_between_observed_years() -> None:
    from region_atlas.ingest.talent import moves

    years = {2018: {"B"}, 2019: {"B", "A"}, 2020: {"A"}, 2023: {"C"}}
    # Dual affiliation in 2019 is not a move; dropping B in 2020 with nothing new is not either.
    assert moves(years) == [(2023, "A", "C")]
    assert moves({2020: {"A"}, 2021: {"B"}}) == [(2021, "A", "B")]


def test_pages_uses_cursor_with_key_and_page_without(monkeypatch: pytest.MonkeyPatch) -> None:
    from region_atlas.http import SourceError
    from region_atlas.ingest import openalex

    seen: list[dict[str, object]] = []

    def fake(url: str, params: dict[str, object]) -> dict[str, object]:
        seen.append(params)
        if "cursor" in params:
            nxt = {"*": "c2", "c2": None}[str(params["cursor"])]
            return {
                "results": [{"id": params["cursor"]}],
                "meta": {"count": 20_000, "next_cursor": nxt},
            }
        return {"results": [{"id": 1}], "meta": {"count": 20_000}}

    monkeypatch.setattr(openalex, "get_json", fake)
    monkeypatch.setenv("OPENALEX_API_KEY", "k")
    rows = openalex._pages("works", {}, openalex.Receipt())
    assert [r["id"] for r in rows] == ["*", "c2"]
    assert all(p["api_key"] == "k" for p in seen)
    monkeypatch.delenv("OPENALEX_API_KEY")
    with pytest.raises(SourceError, match="10,000"):
        openalex._pages("works", {}, openalex.Receipt())
