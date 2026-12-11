from __future__ import annotations

from pathlib import Path

import pytest

from region_atlas import dig
from region_atlas.store import init_workspace, packs_dir


@pytest.fixture
def broker(tmp_path: Path) -> dig.Broker:
    workspace, vault = tmp_path / "ws", tmp_path / "vault"
    init_workspace(workspace)
    vault.mkdir()
    (vault / "Notes - Lab X.md").write_text(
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
    note = str(broker.vault / "Notes - Lab X.md")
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
    # A card body in the pack is the agent's own output, never a source.
    body = packs_dir(broker.workspace) / "ai-bio" / "cards" / f"{first['card_id']}.md"
    assert body.is_file()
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


def test_build_agent_command_supports_profiles_and_explicit_models() -> None:
    assert dig.build_agent_command("profile:deep") == [
        "agent-run",
        "--profile",
        "deep",
        "--permissions",
        "read-only",
        "--output",
        "events",
    ]
    assert dig.build_agent_command("codex/gpt-6.2-sol", "medium") == [
        "agent-run",
        "--model",
        "codex/gpt-6.2-sol",
        "--permissions",
        "read-only",
        "--output",
        "events",
        "--effort",
        "medium",
    ]
    for bad in ["profile:", "codex", "codex/", "/m", "--bad"]:
        with pytest.raises(ValueError):
            dig.build_agent_command(bad)


def test_dig_run_streams_fallback_verifies_quotes_and_marks_vault_touch_private(
    broker: dig.Broker,
) -> None:
    import json
    import sys

    assert broker.vault is not None
    note = str(broker.vault / "Notes - Lab X.md")
    card_json = {
        "title": "Shenzhen imaging update",
        "summary": "Group moved to Shenzhen Bay.",
        "body": "The imaging group moved to Shenzhen Bay.",
        "places": [{"place_id": "place:hub:shenzhen"}],
        "evidence": [{"source": note, "quote": "moved its imaging group to Shenzhen Bay"}],
    }
    stub_events = [
        json.dumps(
            {
                "type": "item.started",
                "item": {"id": "ws1", "type": "web_search", "query": "Shenzhen Bay imaging"},
            }
        ),
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "id": "ws1",
                    "type": "web_search",
                    "query": "Shenzhen Bay imaging",
                    "status": "completed",
                },
            }
        ),
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "id": "m1",
                    "type": "agent_message",
                    "text": f"Checked sources.\n```json\n{json.dumps(card_json)}\n```",
                },
            }
        ),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 20}}),
    ]
    stub_code = (
        "import sys\n"
        "prompt = sys.stdin.read()\n"
        "assert 'Store snapshot' in prompt\n"
        "print('agent-run: starting claude/claude-opus-5-5', file=sys.stderr, flush=True)\n"
        "print('agent-run: claude/claude-opus-5-5 hit quota or auth failure', file=sys.stderr, flush=True)\n"
        "print('agent-run: starting codex/gpt-6.2-sol', file=sys.stderr, flush=True)\n"
        f"for line in {stub_events!r}:\n"
        "    print(line, flush=True)\n"
    )
    events: list[tuple[str, dict[str, object]]] = []
    dig.run(
        broker,
        _trigger("Who moved to Shenzhen Bay?"),
        lambda ev, data: events.append((ev, data)),
        agent="profile:deep",
        runner_cmd=[sys.executable, "-c", stub_code],
    )
    cards = [d for ev, d in events if ev == "card"]
    assert len(cards) == 1
    saved = cards[0]
    assert saved["producer"] == "dig:codex/gpt-6.2-sol"
    assert saved["visibility"] == "private"
    assert saved["attrs"]["agent"] == {  # type: ignore[index]
        "requested": "profile:deep",
        "resolved": "codex/gpt-6.2-sol",
    }
    assert saved["evidence"][0]["verified"] is True  # type: ignore[index]
    rebuilt = dig.card_timeline(broker, str(saved["card_id"]))
    labels = [s["label"] for s in rebuilt["steps"]]
    assert any("hit quota or auth failure; falling back" in lbl for lbl in labels)
    assert any("Running codex/gpt-6.2-sol" in lbl for lbl in labels)
    assert any("Searched the web for" in lbl for lbl in labels)
    assert any("1 of 1 quotations verified" in lbl for lbl in labels)
