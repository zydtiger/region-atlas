from __future__ import annotations

import json
from pathlib import Path

from region_atlas import steps


def _tool(tid: str, name: str, args: dict[str, object], ts: float) -> dict[str, object]:
    return {
        "type": "AssistantMessage",
        "ts": ts,
        "content": [{"id": tid, "name": name, "input": args}],
    }


def _result(tid: str, content: object, ts: float, error: bool = False) -> dict[str, object]:
    return {
        "type": "UserMessage",
        "ts": ts,
        "content": [{"tool_use_id": tid, "content": content, "is_error": error}],
    }


def test_timeline_pairs_calls_with_results_and_keeps_failures_visible(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    tl = steps.Timeline(vault)
    note = str(vault / "People" / "Lab Watchlist.md")
    records = [
        _tool("a", "mcp__atlas__query_store", {"sql": "SELECT * FROM event JOIN event_place"}, 0.0),
        _result("a", [{"type": "text", "text": json.dumps([{"n": 1}, {"n": 2}])}], 1.5),
        _tool("b", "WebSearch", {"query": "Boston biotech rounds"}, 2.0),
        _result("b", 'Links: [{"url": "https://a"}, {"url": "https://b"}]', 3.0),
        _tool("c", "WebFetch", {"url": "https://www.nih.gov/news", "prompt": "x"}, 3.0),
        _result("c", "403 Forbidden", 4.0, error=True),
        _tool("d", "Read", {"file_path": note}, 4.0),
        _result("d", "secret plans", 4.5),
        {"type": "AssistantMessage", "ts": 5.0, "content": [{"text": "Emitting the card."}]},
        _tool("e", "mcp__atlas__emit_card", {"evidence": [{}, {}]}, 5.0),
        _result(
            "e",
            [
                {
                    "type": "text",
                    "text": json.dumps(
                        {"evidence": [{"verified": True}, {"verified": False, "quote": "q"}]}
                    ),
                }
            ],
            6.0,
        ),
        _tool("f", "Bash", {"command": f"rg -n -i 'boston|mit' '{vault}'"}, 6.0),
        {"type": "ResultMessage", "ts": 9.0, "is_error": False},
    ]
    for record in records:
        tl.feed(record)
    out = tl.to_json(show_private=False)
    by_id = {s["id"]: s for s in out["steps"]}
    assert by_id["a"]["label"] == "Checked the store (event, event_place)"
    assert (by_id["a"]["detail"]["rows"], by_id["a"]["seconds"]) == (2, 1.5)
    assert by_id["b"]["label"] == "Searched the web for “Boston biotech rounds”"
    assert by_id["b"]["detail"]["results"] == 2
    assert (by_id["c"]["label"], by_id["c"]["status"]) == ("Read www.nih.gov", "failed")
    assert by_id["c"]["detail"]["error"] == "403 Forbidden"
    assert by_id["d"]["label"] == "Read note Lab Watchlist.md"
    assert "excerpt" not in by_id["d"]["detail"] and by_id["d"]["private"]
    assert tl.to_json(show_private=True)["steps"][3]["detail"]["excerpt"] == "secret plans"
    assert by_id["e"]["label"] == "Stored the card; 1 of 2 quotations verified"
    assert by_id["e"]["detail"]["warning"] == "1 quotations did not verify"
    assert by_id["f"]["label"] == "Searched notes for “boston|mit”"
    assert by_id["f"]["status"] == "failed"  # never answered before the session ended
    assert by_id["t1"]["text"] == "Emitting the card."
    assert out["summary"] == {"steps": 6, "failed": 2, "seconds": 9, "error": None}


def test_streamed_narration_and_its_final_block_share_one_step() -> None:
    tl = steps.Timeline(None)
    sid = tl.stream_text_start()
    changed = tl.feed(
        {"type": "AssistantMessage", "ts": 1.0, "content": [{"text": "Looking at Boston."}]}
    )
    assert [s.id for s in changed] == [sid]
    assert tl.steps[sid].text == "Looking at Boston."


def test_timeline_parses_codex_pi_and_antigravity_runner_events(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    note = str(vault / "note.md")
    tl = steps.Timeline(vault)
    for rec in [
        {
            "type": "item.started",
            "ts": 1.0,
            "item": {"id": "c1", "type": "web_search", "query": "HKUST"},
        },
        {
            "type": "item.completed",
            "ts": 2.0,
            "item": {"id": "c1", "type": "web_search", "query": "HKUST", "status": "completed"},
        },
        {
            "type": "tool_execution_start",
            "ts": 3.0,
            "toolCallId": "p1",
            "toolName": "read",
            "args": {"path": note},
        },
        {
            "type": "tool_execution_end",
            "ts": 3.5,
            "toolCallId": "p1",
            "result": "private text",
            "isError": False,
        },
        {
            "event": "step_update",
            "ts": 4.0,
            "step_update": {
                "step_id": "a1",
                "tool_name": "search_web",
                "tool_args": {"query": "Hetao"},
                "status": "DONE",
                "output": "",
            },
        },
        {
            "event": "result",
            "ts": 5.0,
            "result": {"status": "SUCCESS", "response": "Summary ready."},
        },
    ]:
        tl.feed(rec)
    out = tl.to_json(show_private=False)
    by_id = {s["id"]: s for s in out["steps"]}
    assert by_id["c1"]["label"] == "Searched the web for “HKUST”"
    assert by_id["p1"]["label"] == "Read note note.md" and by_id["p1"]["private"] is True
    assert "excerpt" not in by_id["p1"]["detail"]
    assert by_id["a1"]["label"] == "Searched the web for “Hetao”"
    assert tl.touched_vault is True
    assert out["summary"] == {"steps": 3, "failed": 0, "seconds": 4, "error": None}
