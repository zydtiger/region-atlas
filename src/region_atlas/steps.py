"""Dig session timeline: SDK messages become steps with plain-language labels.

The live stream and a stored card's transcript go through the same `Timeline`, so a card shows
the same steps later. A record is a message as written to `transcript.jsonl`:
`{"type": <message class>, "ts": <epoch seconds>, ...dataclass fields}`. Content blocks are told
apart by their keys: text (`text`), tool call (`id`, `name`, `input`), tool result
(`tool_use_id`, `content`, `is_error`).

A step that read the vault is `private`; its excerpt is withheld unless the caller allows
private excerpts (the card it produced is private).
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

EXCERPT = 400
STORE = "mcp__atlas__query_store"
EMIT = "mcp__atlas__emit_card"


@dataclass
class Step:
    id: str
    kind: str  # text | tool | note
    label: str = ""
    status: str = "done"  # running | done | failed
    started: float | None = None
    ended: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    private: bool = False
    text: str = ""

    def to_json(self, *, show_private: bool) -> dict[str, Any]:
        detail = dict(self.detail)
        if self.private and not show_private:
            detail.pop("excerpt", None)
            detail["withheld"] = "Excerpt from a private note, shown only on private cards."
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "status": self.status,
            "started": self.started,
            "ended": self.ended,
            "seconds": round(self.ended - self.started, 1)
            if self.started is not None and self.ended is not None
            else None,
            "detail": detail,
            "private": self.private,
            "text": self.text,
        }


class Timeline:
    def __init__(self, vault: Path | None) -> None:
        self.vault = str(vault.resolve()) if vault else None
        self.steps: dict[str, Step] = {}
        self.started: float | None = None
        self.ended: float | None = None
        self.error: str | None = None
        self._texts = 0
        self._open_text: str | None = None

    # ---- input ----

    def note(self, text: str, *, failed: bool = False, ts: float | None = None) -> Step:
        step = Step(
            f"n{len(self.steps)}", "note", label=text, status="failed" if failed else "done"
        )
        step.started = step.ended = ts
        self.steps[step.id] = step
        return step

    def stream_text_start(self) -> str:
        """A text block began streaming; its deltas belong to the returned step id."""
        self._open_text = self._text_id()
        return self._open_text

    def feed(self, record: dict[str, Any]) -> list[Step]:
        """Apply one transcript record; returns the steps it created or changed."""
        ts = record.get("ts")
        if ts is not None and self.started is None:
            self.started = ts
        kind = record.get("type")
        changed: list[Step] = []
        if kind == "AssistantMessage":
            for block in record.get("content") or []:
                if "text" in block and "thinking" not in block:
                    if not block["text"].strip():
                        continue
                    sid = self._open_text or self._text_id()
                    self._open_text = None
                    step = Step(sid, "text", text=block["text"].strip(), started=ts, ended=ts)
                    self.steps[sid] = step
                    changed.append(step)
                elif {"id", "name", "input"} <= block.keys():
                    step = self._tool_step(block["id"], block["name"], block["input"], ts)
                    self.steps[step.id] = step
                    changed.append(step)
        elif kind == "UserMessage" and isinstance(record.get("content"), list):
            for block in record["content"]:
                answered = self.steps.get(block.get("tool_use_id", ""))
                if answered is None:
                    continue
                self._finish(answered, block.get("content"), bool(block.get("is_error")), ts)
                changed.append(answered)
        elif kind == "ResultMessage":
            self.ended = ts
            if record.get("is_error"):
                self.error = f"session ended with {record.get('subtype')}"
            for step in self.steps.values():
                if step.status == "running":  # never answered: the session stopped first
                    step.status, step.ended = "failed", ts
                    step.detail["error"] = "no result before the session ended"
                    changed.append(step)
        return changed

    # ---- output ----

    def summary(self) -> dict[str, Any]:
        tools = [s for s in self.steps.values() if s.kind == "tool"]
        return {
            "steps": len(tools),
            "failed": sum(s.status == "failed" for s in tools),
            "seconds": round(self.ended - self.started)
            if self.started is not None and self.ended is not None
            else None,
            "error": self.error,
        }

    def to_json(self, *, show_private: bool) -> dict[str, Any]:
        return {
            "steps": [s.to_json(show_private=show_private) for s in self.steps.values()],
            "summary": self.summary(),
        }

    # ---- helpers ----

    def _text_id(self) -> str:
        self._texts += 1
        return f"t{self._texts}"

    def _in_vault(self, *values: Any) -> bool:
        vault = self.vault
        return vault is not None and any(isinstance(v, str) and vault in v for v in values)

    def _tool_step(self, tool_id: str, name: str, args: dict[str, Any], ts: float | None) -> Step:
        label, detail = describe(name, args, vault=self._in_vault(*args.values()))
        return Step(
            tool_id,
            "tool",
            label=label,
            status="running",
            started=ts,
            detail=detail,
            private=self._in_vault(*args.values()),
        )

    def _finish(self, step: Step, content: Any, is_error: bool, ts: float | None) -> None:
        text = result_text(content)
        step.ended = ts
        step.status = "failed" if is_error or text.startswith("error:") else "done"
        name = step.detail.get("tool", "")
        if step.status == "failed":
            step.detail["error"] = text[:EXCERPT]
            return
        if name == STORE:
            with contextlib.suppress(ValueError):
                step.detail["rows"] = len(json.loads(text))
        elif name == EMIT:
            try:
                report = json.loads(text)
            except ValueError:
                report = {}
            evidence = report.get("evidence") or []
            ok = sum(bool(e.get("verified")) for e in evidence)
            step.label = f"Stored the card; {ok} of {len(evidence)} quotations verified"
            if ok < len(evidence):
                step.detail["warning"] = f"{len(evidence) - ok} quotations did not verify"
                step.detail["unverified"] = [
                    e.get("quote", "")[:200] for e in evidence if not e.get("verified")
                ]
            return
        elif name == "WebSearch":
            step.detail["results"] = len(re.findall(r'"url"\s*:', text))
        step.detail["excerpt"] = text[:EXCERPT]


def result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    parts = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(item.get("text", ""))
        elif isinstance(item, dict) and item.get("type") == "tool_reference":
            parts.append(item.get("tool_name", ""))
    return "\n".join(parts).strip()


def _short(text: str, n: int = 60) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _tables(sql: str) -> list[str]:
    found = re.findall(r"\b(?:from|join)\s+([a-z_][a-z0-9_]*)", sql, re.I)
    ctes = {n.lower() for n in re.findall(r"\b([a-z_][a-z0-9_]*)\s+as\s*\(", sql, re.I)}
    return [t for t in dict.fromkeys(t.lower() for t in found) if t not in ctes]


def describe(name: str, args: dict[str, Any], *, vault: bool = False) -> tuple[str, dict[str, Any]]:
    """A plain-language label and the details worth showing for one tool call."""
    detail: dict[str, Any] = {"tool": name}
    if name == STORE:
        sql = str(args.get("sql", ""))
        detail["sql"] = sql
        tables = _tables(sql)
        return f"Checked the store ({', '.join(tables[:3]) or 'query'})", detail
    if name == EMIT:
        n = len(args.get("evidence") or [])
        detail["title"] = args.get("title")
        return f"Checking {n} quotations and storing the card", detail
    if name == "WebSearch":
        detail["query"] = args.get("query")
        return f"Searched the web for “{_short(args.get('query', ''))}”", detail
    if name == "WebFetch":
        url = str(args.get("url", ""))
        detail["url"] = url
        return f"Read {urlparse(url).netloc or _short(url)}", detail
    if name == "Read":
        path = str(args.get("file_path", ""))
        detail["path"] = path
        return f"Read {'note ' if vault else ''}{Path(path).name}", detail
    if name in ("Grep", "Glob"):
        pattern = str(args.get("pattern", ""))
        detail["pattern"], detail["path"] = pattern, args.get("path")
        where = "notes" if vault else "files"
        if name == "Grep":
            return f"Searched {where} for “{_short(pattern, 40)}”", detail
        return f"Listed {where} matching {_short(pattern, 40)}", detail
    if name == "Bash":
        command = str(args.get("command", ""))
        detail["command"] = command
        words = command.split()
        head = words[0] if words else ""
        if head == "papers":
            return f"Looked up papers ({_short(' '.join(words[1:3]), 40)})", detail
        if head in ("rg", "grep", "fd", "find"):
            try:
                args_ = shlex.split(command)[1:]
            except ValueError:
                args_ = words[1:]
            pattern = next((w for w in args_ if not w.startswith("-")), "")
            where = "notes" if vault else "files"
            return f"Searched {where} for “{_short(pattern, 40)}”", detail
        return f"Ran {head or 'a command'}", detail
    if name == "Skill":
        skill = args.get("skill") or args.get("name") or ""
        detail["skill"] = skill
        return f"Loaded skill {skill}", detail
    if name == "ToolSearch":
        return "Loaded tool definitions", detail
    if name == "TodoWrite":
        return "Updated its plan", detail
    return f"Used {name}", detail


def from_transcript(path: Path, vault: Path | None) -> Timeline:
    """Rebuild a session's timeline from its stored transcript."""
    timeline = Timeline(vault)
    if path.is_file():
        for line in path.read_text().splitlines():
            try:
                timeline.feed(json.loads(line))
            except ValueError:
                continue
    return timeline
