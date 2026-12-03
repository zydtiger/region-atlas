from __future__ import annotations

from datetime import date
from pathlib import Path

from region_atlas import api
from region_atlas.store import connect, init_workspace

BOSTON_BBOX = (-72.0, 41.8, -70.5, 42.9)


def _card(con, card_id: str, places: list[str], supersedes: str | None = None) -> None:  # type: ignore[no-untyped-def]
    con.execute(
        "INSERT INTO card (card_id, kind, layer, title, as_of, producer, supersedes)"
        " VALUES (?, 'dig', 'research', ?, now(), 'test', ?)",
        [card_id, card_id, supersedes],
    )
    for place in places:
        con.execute("INSERT INTO card_place VALUES (?, ?, 'subject')", [card_id, place])


def test_stored_cards_follow_the_viewport(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        _card(con, "boston", ["place:csa:148"])
        _card(con, "us", ["place:iso:US"])  # ancestor of a visible place
        _card(con, "shenzhen", ["place:hub:shenzhen"])
        _card(con, "nowhere", [])  # no places: search only
        _card(con, "old", ["place:csa:148"])
        _card(con, "new", ["place:csa:148"], supersedes="old")
        view = api.View("research", date(2026, 10, 1), date(2026, 11, 8), zoom=9, bbox=BOSTON_BBOX)
        assert view.level == "hub"
        shown = {c["card_id"] for c in api.cards(con, view) if c["kind"] != "metric"}
        assert shown == {"boston", "us", "new"}


def test_view_crosses_arcs_in_view() -> None:
    view = api.View(
        "talent", date(2020, 1, 1), date(2026, 1, 1), zoom=3, bbox=(-100.0, 30.0, -80.0, 45.0)
    )
    bay, boston = {"lat": 37.6, "lon": -122.2}, {"lat": 42.4, "lon": -71.1}
    london, shenzhen = {"lat": 51.5, "lon": -0.1}, {"lat": 22.6, "lon": 114.0}
    assert view.crosses(bay, boston)  # both ends off-screen, the arc passes through
    assert not view.crosses(london, shenzhen)


def test_instrument_card_carries_its_stage_sequence(tmp_path: Path) -> None:
    from region_atlas.store import insert_rows

    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        con.execute(
            "INSERT INTO entity (entity_id, entity_type, name, kind) VALUES ('instrument:fr:1', 'instrument', 'Rule', 'executive')"
        )
        for i, (day, stage) in enumerate([("2022-10-07", "passed"), ("2023-10-25", "in_effect")]):
            eid = f"evt:fr:{i}"
            insert_rows(
                con,
                "event",
                [
                    {
                        "event_id": eid,
                        "event_type": "instrument.stage_changed",
                        "occurred_at": day,
                        "time_precision": "day",
                        "derivation": "source",
                        "source": "t",
                        "producer": "t",
                        "attrs": {"stage": stage},
                    }
                ],
            )
            insert_rows(
                con,
                "event_entity",
                [{"event_id": eid, "entity_id": "instrument:fr:1", "role": "subject"}],
            )
            insert_rows(
                con,
                "event_place",
                [
                    {
                        "event_id": eid,
                        "place_id": "place:iso:US",
                        "role": "issuer",
                        "weight": 1.0,
                        "basis": "jurisdiction",
                    },
                    {
                        "event_id": eid,
                        "place_id": "place:iso:CN",
                        "role": "target",
                        "weight": 1.0,
                        "basis": "jurisdiction",
                    },
                ],
            )
        # Viewing Shenzhen in 2023: CN is an ancestor in view, so the card shows the whole sequence.
        view = api.View(
            "policy", date(2023, 1, 1), date(2023, 12, 31), zoom=6, bbox=(113.0, 22.0, 115.0, 23.0)
        )
        cards = [c for c in api.cards(con, view) if c["kind"] == "instrument"]
        assert len(cards) == 1
        assert [(s["stage"], s["in_window"]) for s in cards[0]["stages"]] == [
            ("passed", False),
            ("in_effect", True),
        ]
        assert {p["role"] for p in cards[0]["places"]} == {"issuer", "target"}


def test_server_refuses_foreign_host(tmp_path: Path) -> None:
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    from region_atlas import dig, server

    init_workspace(tmp_path)
    server.Handler.app = dig.Broker(tmp_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:

        def status(host: str) -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port)
            conn.request("GET", "/api/meta", headers={"Host": host})
            return conn.getresponse().status

        assert status(f"127.0.0.1:{port}") == 200
        assert status(f"evil.test:{port}") == 403
    finally:
        httpd.shutdown()


def test_unplaced_cards_are_counted_and_searchable(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        _card(con, "placed", ["place:csa:148"])
        _card(con, "agent harness", [])
        _card(con, "protein folding", [])
        view = api.View("research", date(2026, 10, 1), date(2026, 11, 8))
        assert api.unplaced_cards(con, view)["count"] == 2
        found = api.unplaced_cards(con, view, "AGENT")
        assert (found["count"], [c["card_id"] for c in found["cards"]]) == (1, ["agent harness"])


def test_world_level_shows_countries_and_bloc_members_only(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        view = api.View(
            "research", date(2026, 10, 1), date(2026, 11, 8), bloc="place:bloc:five-eyes"
        )
        layer = api.map_layer(con, view)
        assert {p["level"] for p in layer["places"]} == {"country"}
        assert {p["place_id"] for p in layer["places"] if p["in_bloc"]} == {
            "place:iso:US",
            "place:iso:GB",
        }
        # Membership is dated: the UK left the EU on 2020-01-31, leaving Ireland in the bloc.
        eu_2019 = api.View("research", date(2019, 10, 1), date(2019, 11, 8), bloc="place:bloc:eu")
        assert {p["place_id"] for p in api.map_layer(con, eu_2019)["places"] if p["in_bloc"]} == {
            "place:iso:GB",
            "place:iso:IE",
        }
        eu = api.View("research", date(2026, 10, 1), date(2026, 11, 8), bloc="place:bloc:eu")
        assert {p["place_id"] for p in api.map_layer(con, eu)["places"] if p["in_bloc"]} == {
            "place:iso:IE",
        }


def test_layer_windows_end_at_each_layers_latest_data(tmp_path: Path) -> None:
    from region_atlas.store import insert_rows

    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        insert_rows(
            con,
            "event",
            [
                {
                    "event_id": "evt:t:1",
                    "event_type": "person.moved",
                    "occurred_at": "2026-01-01",
                    "time_precision": "year",
                    "derivation": "source",
                    "source": "openalex-authors",
                    "producer": "t",
                }
            ],
        )
        talent = api.layer_windows(con)["talent"]
        assert (talent["start"], talent["end"], talent["last"]) == (
            "2016-01-01",
            "2026-01-01",
            "2026-01-01",
        )


def test_bbox_across_the_antimeridian(tmp_path: Path) -> None:
    pacific = api.View("research", date(2026, 1, 1), date(2026, 2, 1), bbox=(150, -60, -150, 70))
    assert pacific.contains(10, 170) and pacific.contains(10, -170)
    assert not pacific.contains(10, 0)
    bay, shenzhen = {"lat": 37.6, "lon": -122.2}, {"lat": 22.6, "lon": 114.0}
    london, boston = {"lat": 51.5, "lon": -0.1}, {"lat": 42.4, "lon": -71.1}
    assert pacific.crosses(bay, shenzhen)  # the arc takes the short way over the Pacific
    assert not pacific.crosses(london, boston)
    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        for card, place in [("sz", "place:hub:shenzhen"), ("bos", "place:csa:148")]:
            _card(con, card, [place])
        _card(con, "ldn", ["place:hub:london"])
        # Pacific centred: Shenzhen near the left edge, Boston near the right, London off-screen.
        view = api.View(
            "research", date(2026, 10, 1), date(2026, 11, 8), zoom=3, bbox=(100, 0, -60, 70)
        )
        shown = {c["card_id"] for c in api.cards(con, view) if c["kind"] != "metric"}
        assert shown == {"sz", "bos"}


def _work(con, eid: str, day: str, place: str, authors: list[str], org: str) -> None:  # type: ignore[no-untyped-def]
    from region_atlas.store import insert_rows

    insert_rows(
        con,
        "event",
        [
            {
                "event_id": eid,
                "event_type": "work.published",
                "occurred_at": day,
                "time_precision": "day",
                "derivation": "source",
                "source": "openalex",
                "source_url": f"https://openalex.org/{eid}",
                "producer": "t",
                "title": eid,
            }
        ],
    )
    insert_rows(
        con,
        "event_place",
        [{"event_id": eid, "place_id": place, "role": "subject", "weight": 0.5, "basis": "t"}],
    )
    rows = [{"event_id": eid, "entity_id": a, "role": "author"} for a in authors]
    insert_rows(
        con, "event_entity", [*rows, {"event_id": eid, "entity_id": org, "role": "affiliation"}]
    )


def test_profile_and_events_behind_a_metric(tmp_path: Path) -> None:
    from region_atlas import metrics
    from region_atlas.store import insert_rows

    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        insert_rows(
            con,
            "entity",
            [
                {"entity_id": "org:t:mit", "entity_type": "org", "name": "MIT"},
                {"entity_id": "org:t:bu", "entity_type": "org", "name": "BU"},
                {"entity_id": "person:t:a", "entity_type": "person", "name": "A"},
                {"entity_id": "person:t:b", "entity_type": "person", "name": "B"},
            ],
        )
        boston = "place:csa:148"
        _work(con, "w1", "2026-03-03", boston, ["person:t:a", "person:t:b"], "org:t:mit")
        _work(con, "w2", "2026-03-10", boston, ["person:t:a"], "org:t:mit")
        _work(con, "w3", "2026-03-17", boston, ["person:t:b"], "org:t:bu")
        _work(con, "w0", "2026-02-10", boston, ["person:t:a"], "org:t:bu")  # previous window
        insert_rows(
            con,
            "ingest_window",
            [
                {
                    "source": "openalex",
                    "period_start": "2025-12-01",
                    "period_end": "2026-04-30",
                    "producer": "t",
                }
            ],
        )
        metrics.build(con)
        view = api.View("research", date(2026, 3, 2), date(2026, 3, 29), zoom=9, bbox=BOSTON_BBOX)
        card = next(c for c in api.cards(con, view) if c["card_id"] == f"metric:papers:{boston}")
        assert (card["value"], card["previous"]) == (1.5, 0.5)

        listed = api.events(con, view, api.Scope(place=boston, metric="papers"))
        assert (listed["total"], listed["weight"]) == (3, card["value"])
        assert [e["event_id"] for e in listed["events"]] == ["w3", "w2", "w1"]
        one_week = api.events(
            con, view, api.Scope(place=boston), start=date(2026, 3, 9), end=date(2026, 3, 15)
        )
        assert [e["event_id"] for e in one_week["events"]] == ["w2"]
        by_bu = api.events(con, view, api.Scope(place=boston, entity="org:t:bu"))
        assert [e["event_id"] for e in by_bu["events"]] == ["w3"]

        prof = api.profile(con, view, boston)
        inst, people = prof["groups"]
        assert [(r["name"], r["score"]) for r in inst["rows"]] == [("MIT", 1.0), ("BU", 0.5)]
        # Fractional works: w1's half share is split between its two authors.
        assert [(r["name"], r["score"], r["previous"]) for r in people["rows"]] == [
            ("A", 0.75, 0.5),
            ("B", 0.75, None),
        ]

        # A source gap in the previous window hides the change.
        insert_rows(
            con,
            "source_gap",
            [
                {
                    "source": "openalex",
                    "period_start": "2026-02-09",
                    "period_end": "2026-02-15",
                    "reason": "t",
                    "producer": "t",
                }
            ],
        )
        card = next(c for c in api.cards(con, view) if c["card_id"] == f"metric:papers:{boston}")
        assert card["previous"] is None


def test_year_precision_metrics_use_year_periods(tmp_path: Path) -> None:
    from region_atlas import metrics
    from region_atlas.store import insert_rows

    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        for i, year in enumerate([2022, 2024, 2024]):
            eid = f"m{i}"
            insert_rows(
                con,
                "event",
                [
                    {
                        "event_id": eid,
                        "event_type": "person.moved",
                        "occurred_at": f"{year}-01-01",
                        "time_precision": "year",
                        "derivation": "source",
                        "source": "openalex-authors",
                        "producer": "t",
                    }
                ],
            )
            insert_rows(
                con,
                "event_place",
                [
                    {
                        "event_id": eid,
                        "place_id": "place:csa:148",
                        "role": "origin",
                        "weight": 1.0,
                        "basis": "t",
                    },
                    {
                        "event_id": eid,
                        "place_id": "place:hub:london",
                        "role": "destination",
                        "weight": 1.0,
                        "basis": "t",
                    },
                ],
            )
        metrics.build(con)
        view = api.View("talent", date(2021, 6, 1), date(2025, 6, 1), zoom=3)
        card = next(c for c in api.cards(con, view) if c["kind"] == "metric")
        assert [(p["period"], p["value"]) for p in card["series"]] == [
            ("2021-01-01", None),
            ("2022-01-01", 1.0),
            ("2023-01-01", None),
            ("2024-01-01", 2.0),
            ("2025-01-01", None),
        ]
        assert {p["grain"] for p in card["series"]} == {"year"}
        moved = api.events(con, view, api.Scope(corridor=card["corridor_id"]))
        assert moved["total"] == 3
        assert moved["weight"] == 3.0 and isinstance(moved["weight"], float)


def test_sessions_list_every_current_dig_card(tmp_path: Path) -> None:
    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        _card(con, "old", ["place:csa:148"])
        _card(con, "new", ["place:csa:148"], supersedes="old")
        _card(con, "shenzhen chips", ["place:hub:shenzhen"])
        _card(con, "unplaced agents", [])
        assert {c["card_id"] for c in api.sessions(con)["cards"]} == {
            "new",
            "shenzhen chips",
            "unplaced agents",
        }
        assert [c["card_id"] for c in api.sessions(con, "CHIPS")["cards"]] == ["shenzhen chips"]


def test_drilldown_routes(tmp_path: Path) -> None:
    import http.client
    import json
    import threading
    from http.server import ThreadingHTTPServer

    from region_atlas import dig, server

    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        _card(con, "bos", ["place:csa:148"])
    server.Handler.app = dig.Broker(tmp_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:

        def get(path: str) -> tuple[int, dict]:  # type: ignore[type-arg]
            conn = http.client.HTTPConnection("127.0.0.1", port)
            conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())

        assert get("/api/events?place=place:csa:148&from=2026-01-01&to=2026-01-31")[1]["total"] == 0
        assert get("/api/events?corridor=corridor:place:csa:148~place:hub:london")[0] == 200
        assert get("/api/events?place=a&corridor=b")[0] == 400
        assert get("/api/profile?place=place:csa:148&layer=talent")[1]["groups"][0]["rows"] == []
        assert [c["card_id"] for c in get("/api/sessions")[1]["cards"]] == ["bos"]
    finally:
        httpd.shutdown()
