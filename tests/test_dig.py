from __future__ import annotations

from pathlib import Path

import pytest

from region_atlas import dig
from region_atlas.store import init_workspace


@pytest.fixture
def broker(tmp_path: Path) -> dig.Broker:
    workspace, vault = tmp_path / "ws", tmp_path / "vault"
    init_workspace(workspace)
    vault.mkdir()
    (vault / "Lab Watch - X.md").write_text(
        "2026-11-01: The lab moved its imaging group to Shenzhen Bay."
    )
    return dig.Broker(workspace, vault=vault)


def _trigger(question: str = "") -> dig.Trigger:
    return dig.Trigger.from_json(
        {
            "places": ["place:hub:shenzhen"],
            "layer": "research",
            "start": "2026-10-01",
            "end": "2026-11-08",
            "question": question,
        }
    )


def test_query_store_is_read_only(broker: dig.Broker) -> None:
    assert dig.run_query(broker, "SELECT count(*) AS n FROM topic")[0]["n"] >= 45
    for sql in [
        "DELETE FROM topic",
        "SELECT 1; DROP TABLE topic",
        "COPY topic TO '/tmp/x.csv'",
        "SELECT * FROM read_csv('/etc/hosts')",
        "ATTACH 'x.db'",
    ]:
        with pytest.raises(ValueError):
            dig.run_query(broker, sql)


def test_save_card_verifies_quotes_and_marks_vault_cards_private(broker: dig.Broker) -> None:
    assert broker.vault is not None
    note = str(broker.vault / "Lab Watch - X.md")
    state = dig.DigState("S1", _trigger(), None)
    report = dig.save_card(
        broker,
        state,
        {
            "title": "Imaging group moved",
            "body": "It moved.",
            "places": [{"place_id": "place:hub:shenzhen"}],
            "evidence": [
                {"source": note, "quote": "moved its imaging group to Shenzhen Bay"},
                {"source": note, "quote": "moved its genomics group to Shenzhen Bay"},
                {
                    "source": "/etc/hosts",
                    "quote": "localhost is used to configure",
                },  # outside allowed roots
            ],
            "proposed_events": [
                {
                    "event_type": "person.moved",
                    "occurred_at": "2026-11-01",
                    "title": "move",
                    "places": [{"place_id": "place:hub:shenzhen", "role": "destination"}],
                }
            ],
        },
    )
    assert report["visibility"] == "private"
    assert [e["verified"] for e in report["evidence"]] == [True, False, False]
    with broker.db() as con:
        assert con.execute("SELECT derivation FROM event").fetchall() == [("inferred",)]
    with pytest.raises(ValueError):
        dig.save_card(
            broker,
            state,
            {
                "title": "t",
                "body": "b",
                "places": [{"place_id": "place:hub:nowhere"}],
                "evidence": [],
            },
        )


def test_repeat_click_finds_card_and_refresh_supersedes(broker: dig.Broker) -> None:
    trigger = _trigger("Who is hiring in imaging?")
    first = dig.save_card(
        broker,
        dig.DigState("S1", trigger, None),
        {"title": "T", "body": "B", "places": [{"place_id": "place:hub:shenzhen"}], "evidence": []},
    )
    assert [c["card_id"] for c in dig.lookup(broker, trigger)] == [first["card_id"]]
    # An overview click on the same place, layer, and window also finds it.
    assert [c["card_id"] for c in dig.lookup(broker, _trigger())] == [first["card_id"]]
    second = dig.save_card(
        broker,
        dig.DigState("S2", trigger, first["card_id"]),
        {
            "title": "T2",
            "body": "B2",
            "places": [{"place_id": "place:hub:shenzhen"}],
            "evidence": [],
        },
    )
    found = dig.lookup(broker, trigger)
    assert [c["card_id"] for c in found] == [second["card_id"]]
    assert found[0]["supersedes"] == first["card_id"] and found[0]["body"] == "B2\n"


def test_load_card_and_export(broker: dig.Broker, tmp_path: Path) -> None:
    saved = dig.save_card(
        broker,
        dig.DigState("S1", _trigger(), None),
        {
            "title": "A/B: test",
            "body": "Body",
            "places": [{"place_id": "place:hub:shenzhen"}],
            "evidence": [],
        },
    )
    card = dig.load_card(broker, saved["card_id"])
    assert card["body"] == "Body\n" and card["places"][0]["name"] == "Shenzhen"
    with pytest.raises(ValueError):
        dig.export_card(broker, saved["card_id"])  # no export folder configured
    broker.export_dir = tmp_path / "out"
    broker.export_dir.mkdir()
    path = dig.export_card(broker, saved["card_id"])
    assert path.name == "A B  test.md" and "status: draft" in path.read_text()
    with pytest.raises(ValueError):
        dig.export_card(broker, saved["card_id"])  # never overwrites


def test_review_fixes_for_lookup_privacy_and_sources(broker: dig.Broker) -> None:
    trigger = _trigger()
    # The agent adds a place the click did not name; an overview click still finds the card.
    first = dig.save_card(
        broker,
        dig.DigState("S1", trigger, None, private=True),  # refreshing a private card
        {
            "title": "T",
            "body": "B",
            "evidence": [],
            "places": [
                {"place_id": "place:hub:shenzhen"},
                {"place_id": "place:hub:hong-kong", "role": "target"},
            ],
        },
    )
    assert first["visibility"] == "private"
    assert [c["card_id"] for c in dig.lookup(broker, _trigger())] == [first["card_id"]]
    # A card body in the workspace is the agent's own output, never a source.
    body = broker.workspace / "cards" / f"{first['card_id']}.md"
    assert dig.fetch_source(broker, str(body)).text is None
    snapshot = broker.workspace / "evidence" / "sha256" / "abc"
    snapshot.write_text("captured page text that can be quoted")
    assert dig.fetch_source(broker, str(snapshot)).text is not None


def test_vault_skill_inventory_reaches_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault, bin_dir = tmp_path / "vault", tmp_path / "bin"
    vault.mkdir()
    bin_dir.mkdir()
    fake = bin_dir / dig.INVENTORY_CMD
    fake.write_text(
        '#!/bin/sh\n[ "$1" = --project ] || exit 2\necho "--- $2/.agents/skills/x/SKILL.md"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    prompt, notes = dig.system_prompt(vault)
    assert f"--- {vault}/.agents/skills/x/SKILL.md" in prompt and notes == []

    fake.write_text("#!/bin/sh\necho broken >&2\nexit 3\n")
    prompt, notes = dig.system_prompt(vault)
    assert "Skills defined in the vault" not in prompt
    assert notes == [
        f"The vault's skills were not loaded: {dig.INVENTORY_CMD} exited with 3: broken."
    ]

    fake.unlink()
    _, notes = dig.system_prompt(vault)
    assert notes == [f"The vault's skills were not loaded: {dig.INVENTORY_CMD} is not installed."]

    prompt, notes = dig.system_prompt(None)
    assert "No notes vault is attached" in prompt and notes
