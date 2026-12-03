"""Dig session timeline: runner JSONL events become steps with plain-language labels.

The live stream and a stored card's transcript go through the same `Timeline`, so a card shows
the same steps later. Supports `agent-run` JSONL streams across `claude`, `codex`, `pi`, and
`antigravity`, synthetic `StoreContext` / `CardSaved` / `RunnerNote` records written by `dig.py`,
and historical `AssistantMessage` / `UserMessage` / `ResultMessage` SDK transcripts.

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
        self.touched_vault: bool = False
        self._texts = 0
        self._tools = 0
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
        ev = record.get("event")
        changed: list[Step] = []

        # Synthetic broker records (`dig.py`)
        if kind == "RunnerNote":
            changed.append(
                self.note(str(record.get("label", "")), failed=bool(record.get("failed")), ts=ts)
            )
            return changed
        if kind == "StoreContext":
            sid = f"store-{len(self.steps)}"
            step = Step(
                sid,
                "tool",
                label=str(record.get("label") or "Checked the store (metric, event, card)"),
                status="done",
                started=ts,
                ended=ts,
                detail={"tool": STORE, "rows": record.get("rows", 0)},
            )
            self.steps[sid] = step
            return [step]
        if kind == "CardSaved":
            sid = f"emit-{len(self.steps)}"
            report = record.get("report") or {}
            step = Step(sid, "tool", status="done", started=ts, ended=ts, detail={"tool": EMIT})
            self._finish(step, json.dumps(report), False, ts)
            self.steps[sid] = step
            return [step]

        # Claude Agent SDK (legacy transcripts) & Claude CLI (`stream-json`)
        if kind in ("AssistantMessage", "assistant"):
            blocks = (
                record.get("content")
                if kind == "AssistantMessage"
                else (record.get("message") or {}).get("content")
            ) or []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if ("text" in block and "thinking" not in block) or block.get("type") == "text":
                    txt = str(block.get("text") or "").strip()
                    if not txt:
                        continue
                    sid = self._open_text or self._text_id()
                    self._open_text = None
                    step = Step(sid, "text", text=txt, started=ts, ended=ts)
                    self.steps[sid] = step
                    changed.append(step)
                elif {"id", "name", "input"} <= block.keys():
                    step = self._tool_step(block["id"], block["name"], block["input"], ts)
                    self.steps[step.id] = step
                    changed.append(step)
        elif kind in ("UserMessage", "user"):
            blocks = (
                record.get("content")
                if kind == "UserMessage"
                else (record.get("message") or {}).get("content")
            )
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    answered = self.steps.get(block.get("tool_use_id", ""))
                    if answered is None:
                        continue
                    self._finish(answered, block.get("content"), bool(block.get("is_error")), ts)
                    changed.append(answered)
        elif kind in ("ResultMessage", "result"):
            self.ended = ts
            if record.get("is_error"):
                self.error = f"session ended with {record.get('subtype') or 'error'}"
            changed.extend(self._close_running(ts))

        # Codex CLI (`codex exec --json`)
        elif kind in ("item.started", "item.completed"):
            item = record.get("item") or {}
            itype = item.get("type")
            iid = str(item.get("id") or f"cx-{self._next_tool_id()}")
            if itype == "agent_message" and kind == "item.completed":
                txt = str(item.get("text") or "").strip()
                if txt:
                    sid = self._text_id()
                    step = Step(sid, "text", text=txt, started=ts, ended=ts)
                    self.steps[sid] = step
                    changed.append(step)
            elif itype not in ("agent_message", "reasoning", None):
                step = self._codex_step(iid, itype, item, kind == "item.completed", ts)
                self.steps[step.id] = step
                changed.append(step)
        elif kind == "turn.completed":
            self.ended = ts
            changed.extend(self._close_running(ts))
        elif kind == "turn.failed":
            self.ended = ts
            err = (record.get("error") or {}).get("message") or "turn failed"
            self.error = str(err)
            changed.extend(self._close_running(ts))

        # Pi CLI (`pi --mode json`)
        elif kind == "tool_execution_start":
            tid = str(record.get("toolCallId") or f"pi-{self._next_tool_id()}")
            name = str(record.get("toolName") or "tool")
            raw_args = record.get("args")
            args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            step = self._tool_step(tid, _canonical_tool(name), args, ts)
            self.steps[step.id] = step
            changed.append(step)
        elif kind == "tool_execution_end":
            tid = str(record.get("toolCallId") or "")
            answered = self.steps.get(tid)
            if answered is not None:
                self._finish(answered, record.get("result"), bool(record.get("isError")), ts)
                changed.append(answered)
        elif kind == "turn_end":
            msg = record.get("message") or {}
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = str(block.get("text") or "").strip()
                    if txt:
                        sid = self._text_id()
                        step = Step(sid, "text", text=txt, started=ts, ended=ts)
                        self.steps[sid] = step
                        changed.append(step)
            if msg.get("stopReason") == "error":
                self.error = str(msg.get("errorMessage") or "turn failed")
            self.ended = ts

        # Antigravity CLI (`agy --output-format stream-json`)
        elif ev == "step_update":
            su = record.get("step_update") or {}
            tname = su.get("tool_name")
            if tname:
                tid = str(su.get("step_id") or f"agy-{self._next_tool_id()}")
                raw_targs = su.get("tool_args")
                targs: dict[str, Any] = raw_targs if isinstance(raw_targs, dict) else {}
                status_raw = str(su.get("status") or "").lower()
                done = status_raw in ("done", "completed", "success", "error", "failed")
                failed = status_raw in ("error", "failed")
                existing = self.steps.get(tid)
                if existing is None:
                    existing = self._tool_step(tid, _canonical_tool(tname), targs, ts)
                    self.steps[tid] = existing
                if done:
                    self._finish(existing, su.get("output") or "", failed, ts)
                changed.append(existing)
        elif ev == "result":
            res = record.get("result") or {}
            if res.get("status") == "SUCCESS":
                txt = str(res.get("response") or "").strip()
                if txt:
                    sid = self._text_id()
                    step = Step(sid, "text", text=txt, started=ts, ended=ts)
                    self.steps[sid] = step
                    changed.append(step)
            else:
                self.error = str(res.get("error") or "session failed")
            self.ended = ts
            changed.extend(self._close_running(ts))

        return changed

    def _close_running(self, ts: float | None) -> list[Step]:
        closed: list[Step] = []
        for step in self.steps.values():
            if step.status == "running":
                step.status, step.ended = "failed", ts
                step.detail["error"] = "no result before the session ended"
                closed.append(step)
        return closed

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

    def _next_tool_id(self) -> int:
        self._tools += 1
        return self._tools

    def _in_vault(self, *values: Any) -> bool:
        vault = self.vault
        hit = vault is not None and any(isinstance(v, str) and vault in v for v in values)
        if hit:
            self.touched_vault = True
        return hit

    def _tool_step(self, tool_id: str, name: str, args: dict[str, Any], ts: float | None) -> Step:
        in_vault = self._in_vault(*args.values())
        label, detail = describe(name, args, vault=in_vault)
        return Step(
            tool_id,
            "tool",
            label=label,
            status="running",
            started=ts,
            detail=detail,
            private=in_vault,
        )

    def _codex_step(
        self, iid: str, itype: str, item: dict[str, Any], completed: bool, ts: float | None
    ) -> Step:
        existing = self.steps.get(iid)
        if itype == "web_search":
            q = str(item.get("query") or "")
            step = existing or Step(
                iid,
                "tool",
                label=f"Searched the web for “{_short(q)}”" if q else "Searched the web",
                status="running",
                started=ts,
                detail={"tool": "WebSearch", "query": q},
            )
        elif itype == "command_execution":
            cmd = str(item.get("command") or "")
            in_vault = self._in_vault(cmd)
            label, detail = describe("Bash", {"command": cmd}, vault=in_vault)
            step = existing or Step(
                iid,
                "tool",
                label=label,
                status="running",
                started=ts,
                detail=detail,
                private=in_vault,
            )
        else:
            raw_text = json.dumps(item)
            in_vault = self._in_vault(raw_text)
            step = existing or Step(
                iid,
                "tool",
                label=f"Used {itype.replace('_', ' ')}",
                status="running",
                started=ts,
                detail={"tool": itype},
                private=in_vault,
            )
        if completed:
            failed = item.get("status") == "failed" or (item.get("exit_code") not in (None, 0))
            out = str(item.get("aggregated_output") or "")
            self._finish(step, out, failed, ts)
        return step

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
            urls = len(re.findall(r'"url"\s*:', text))
            if urls:
                step.detail["results"] = urls
        if text:
            step.detail["excerpt"] = text[:EXCERPT]


def _canonical_tool(name: str) -> str:
    low = name.lower()
    if low in ("read", "read_file"):
        return "Read"
    if low in ("grep", "grep_search"):
        return "Grep"
    if low in ("find", "glob", "find_by_name", "ls", "list_dir"):
        return "Glob"
    if low in ("websearch", "search_web", "web_search"):
        return "WebSearch"
    if low in ("webfetch", "read_url", "read_url_content"):
        return "WebFetch"
    if low in ("bash", "run_command", "command"):
        return "Bash"
    return name


def result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif isinstance(item, dict) and item.get("type") == "tool_reference":
                parts.append(item.get("tool_name", ""))
        return "\n".join(parts).strip()
    return json.dumps(content, ensure_ascii=False)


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
        path = str(args.get("file_path") or args.get("path") or args.get("Path") or "")
        detail["path"] = path
        return f"Read {'note ' if vault else ''}{Path(path).name or 'file'}", detail
    if name in ("Grep", "Glob"):
        pattern = str(args.get("pattern") or args.get("Query") or args.get("Pattern") or "")
        detail["pattern"] = pattern
        detail["path"] = args.get("path") or args.get("SearchPath")
        where = "notes" if vault else "files"
        if name == "Grep":
            return f"Searched {where} for “{_short(pattern, 40)}”", detail
        return f"Listed {where} matching {_short(pattern, 40)}", detail
    if name == "Bash":
        command = str(args.get("command") or args.get("CommandLine") or "")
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
