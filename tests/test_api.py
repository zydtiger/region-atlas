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
