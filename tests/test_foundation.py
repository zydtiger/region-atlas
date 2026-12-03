from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest

from region_atlas.ids import corridor_id, corridor_places, evidence_id, ulid, work_id
from region_atlas.store import (
    WorkspaceError,
    connect,
    init_workspace,
    lookup_alias,
    merge_entities,
    resolve,
    rollup_cte,
    upsert_entity,
)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    init_workspace(tmp_path)
    return tmp_path


def test_corridor_id_is_order_independent() -> None:
    a, b = "place:iso:US", "place:iso:CN"
    assert corridor_id(a, b) == corridor_id(b, a) == "corridor:place:iso:CN~place:iso:US"
    assert corridor_places(corridor_id(a, b)) == (b, a)
    with pytest.raises(ValueError):
        corridor_id(a, a)
    with pytest.raises(ValueError):
        corridor_id(a, "org:ror:x")


def test_work_id_matches_digest_ids() -> None:
    assert work_id(doi="https://doi.org/10.48550/arXiv.2611.03815") == "work:arxiv:2611.03815"
    assert work_id(arxiv="2611.03815v2") == "work:arxiv:2611.03815"
    assert work_id(doi="10.1038/S41586-024-0001") == "work:doi:10.1038/s41586-024-0001"


def test_evidence_id_and_ulid() -> None:
    assert evidence_id("work:arxiv:1", 0, 4, "abcd") == evidence_id("work:arxiv:1", 0, 4, "abcd")
    assert evidence_id("work:arxiv:1", 0, 4, "abcd") != evidence_id("work:arxiv:1", 1, 5, "abcd")
    first, second = ulid(), ulid()
    assert len(first) == 26 and first[:8] <= second[:8]


def test_init_is_idempotent(workspace: Path) -> None:
    again = init_workspace(workspace)
    assert again["topic"] >= 45
    assert again["event_type"] == 8
    with connect(workspace) as con:
        hubs = con.execute("SELECT count(*) FROM entity WHERE kind = 'hub'").fetchone()
        assert hubs == (13,)
        assert lookup_alias(con, "iso", "HK") == "place:iso:CN-HK"
        _add_event(con, "e:dublin-2026", date(2026, 6, 1), {"place:hub:dublin": 1.0})
        _add_event(con, "e:houston-2026", date(2026, 6, 1), {"place:csa:288": 1.0})
        _add_event(con, "e:dmv-2026", date(2026, 6, 1), {"place:csa:548": 1.0})
        _add_event(con, "e:shanghai-2026", date(2026, 6, 1), {"place:hub:shanghai": 1.0})
        assert "place:bloc:eu" in _scopes(con, "e:dublin-2026")
        assert "place:iso:US" in _scopes(con, "e:houston-2026")
        assert "place:iso:US" in _scopes(con, "e:dmv-2026")
        assert "place:iso:CN" in _scopes(con, "e:shanghai-2026")


def test_merge_writes_redirect_and_moves_aliases(workspace: Path) -> None:
    with connect(workspace) as con:
        upsert_entity(con, "org:local:mit", "org", "MIT")
        upsert_entity(con, "org:ror:042nb2s44", "org", "Massachusetts Institute of Technology")
        upsert_entity(con, "org:local:mit-2", "org", "M.I.T.")
        con.execute("INSERT INTO alias VALUES ('domain', 'mit.edu', 'org:local:mit')")
        merge_entities(con, "org:local:mit-2", "org:local:mit")
        merge_entities(con, "org:local:mit", "org:ror:042nb2s44")
        assert resolve(con, "org:local:mit-2") == "org:ror:042nb2s44"
        assert lookup_alias(con, "domain", "mit.edu") == "org:ror:042nb2s44"
        ids = con.execute("SELECT count(*) FROM entity WHERE entity_id LIKE 'org:%'").fetchone()
        assert ids == (3,)  # never deleted
        upsert_entity(con, "person:local:a", "person", "A")
        with pytest.raises(WorkspaceError):
            merge_entities(con, "person:local:a", "org:ror:042nb2s44")


def _add_event(
    con: duckdb.DuckDBPyConnection, event: str, day: date, places: dict[str, float]
) -> None:
    con.execute(
        "INSERT INTO event (event_id, event_type, occurred_at, time_precision, derivation, source, producer)"
        " VALUES (?, 'work.published', ?, 'day', 'source', 'test', 'test')",
        [event, day],
    )
    for place, weight in places.items():
        con.execute(
            "INSERT INTO event_place VALUES (?, ?, 'subject', ?, 'affiliation')",
            [event, place, weight],
        )


def _scopes(
    con: duckdb.DuckDBPyConnection, event: str, regime: str | None = None
) -> dict[str, float]:
    rows = con.execute(
        f"WITH RECURSIVE {rollup_cte(regime)} SELECT scope_id, weight FROM event_scope WHERE event_id = ?",
        [event],
    ).fetchall()
    return {scope: weight for scope, weight in rows}


def test_rollup_respects_validity_dates(workspace: Path) -> None:
    with connect(workspace) as con:
        _add_event(con, "e:london-2019", date(2019, 6, 1), {"place:hub:london": 1.0})
        _add_event(con, "e:london-2021", date(2021, 6, 1), {"place:hub:london": 1.0})
        _add_event(con, "e:hk-2019", date(2019, 6, 1), {"place:hub:hong-kong": 1.0})
        _add_event(con, "e:hk-2021", date(2021, 6, 1), {"place:hub:hong-kong": 1.0})
        _add_event(con, "e:hk-1990", date(1990, 6, 1), {"place:hub:hong-kong": 1.0})

        assert "place:bloc:eu" in _scopes(con, "e:london-2019")
        assert "place:bloc:eu" not in _scopes(con, "e:london-2021")
        assert "place:bloc:five-eyes" in _scopes(con, "e:london-2021")

        # Hong Kong joined the GBA in 2019-02 and rolls up to CN administratively since 1997.
        assert "place:bloc:gba" in _scopes(con, "e:hk-2019")
        assert "place:iso:CN" in _scopes(con, "e:hk-2019")
        assert "place:iso:CN" not in _scopes(con, "e:hk-1990")
        # treated_as edges are used only under their regime, from their start date.
        assert "place:iso:CN" in _scopes(con, "e:hk-2021", "us-export-controls")
        assert "place:iso:CN" not in _scopes(con, "e:hk-1990", "us-export-controls")

        for year in (2018, 2026):
            event = f"e:guangzhou-{year}"
            _add_event(con, event, date(year, 6, 1), {"place:hub:guangzhou": 1.0})
            scopes = _scopes(con, event)
            assert {"place:iso:CN-GD", "place:iso:CN"} <= scopes.keys()
            assert ("place:bloc:gba" in scopes) == (year == 2026)


def test_rollup_adds_fractional_weights_once(workspace: Path) -> None:
    with connect(workspace) as con:
        _add_event(
            con,
            "e:paper",
            date(2026, 11, 2),
            {"place:csa:488": 0.5, "place:csa:148": 0.25, "place:hub:shenzhen": 0.25},
        )
        scopes = _scopes(con, "e:paper")
        assert scopes["place:iso:US"] == pytest.approx(0.75)
        assert scopes["place:iso:CN"] == pytest.approx(0.25)
        assert scopes["place:bloc:five-eyes"] == pytest.approx(0.75)
        assert scopes["place:csa:488"] == pytest.approx(0.5)


def test_rollup_counts_a_place_and_its_descendant_once(workspace: Path) -> None:
    with connect(workspace) as con:
        _add_event(con, "e:rule", date(2023, 1, 1), {"place:iso:CN": 1.0, "place:iso:CN-HK": 1.0})
        assert _scopes(con, "e:rule")["place:iso:CN"] == pytest.approx(1.0)


def test_load_env_reads_config_file_without_overriding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from region_atlas.store import WorkspaceError, data_dir, default_env_path, load_env

    # Relative XDG values are ignored per the XDG Base Directory specification.
    assert data_dir({"XDG_DATA_HOME": "relative/path"}) == Path.home() / ".local/share/region-atlas"
    assert data_dir({"XDG_DATA_HOME": "/tmp/xdg"}) == Path("/tmp/xdg/region-atlas")

    monkeypatch.delenv("RA_TEST_A", raising=False)
    monkeypatch.delenv("RA_TEST_C", raising=False)
    monkeypatch.setenv("RA_TEST_B", "from-shell")
    env_file = default_env_path()
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        '# credentials\nRA_TEST_A="a b@c.d"\nexport RA_TEST_C=k\nRA_TEST_B=from-file\n\n'
    )
    load_env()
    assert (os.environ["RA_TEST_A"], os.environ["RA_TEST_B"], os.environ["RA_TEST_C"]) == (
        "a b@c.d",
        "from-shell",
        "k",
    )
    env_file.write_text("not a pair\n")
    with pytest.raises(WorkspaceError, match=":1:"):
        load_env()
