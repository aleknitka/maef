"""Replay a recorded run turn by turn: the transcript when it was recorded, the events otherwise.

A target is either a run id (read through the API) or a run directory holding `events.jsonl` and, when the
transcript was on, `transcript.jsonl` or `artifacts/transcript.jsonl`. See docs/BENCHMARKS.md for the text
output and CONTRACTS.md for the `--json` schema.
"""

import json
import time
from pathlib import Path

from ..client import MaefClient
from . import trace

_TRUNCATE = 400  # characters per text field before the ellipsis; --full prints everything


def _clip(text, full: bool):
    if text is None:
        return None
    text = str(text)
    if full or len(text) <= _TRUNCATE:
        return text
    return text[:_TRUNCATE] + f"…[{len(text) - _TRUNCATE} more chars, --full to expand]"


def _lines(path: Path) -> list[dict]:
    return trace.load(path.read_text(encoding="utf-8", errors="replace")) if path.exists() else []


def load(target: str, client: MaefClient | None = None) -> dict:
    """-> {"run_id", "run", "events", "transcript": rows | None}. A directory is read locally, no client needed."""
    path = Path(target)
    if path.is_dir():
        run = json.loads((path / "run.json").read_text()) if (path / "run.json").exists() else {}
        rows = None
        for transcript in (path / "artifacts" / "transcript.jsonl", path / "transcript.jsonl"):
            if transcript.exists():
                rows = trace.load(transcript.read_text(encoding="utf-8", errors="replace"))
                break
        return {
            "run_id": run.get("id") or path.name,
            "run": run,
            "events": _lines(path / "events.jsonl"),
            "transcript": rows,
        }
    if client is None:  # checked by the CLI too; keeps this module honest when used alone
        raise ValueError("a run id needs an API client")
    run = client.get_run(target)
    events = list(client.events(target, deadline=time.monotonic() + 30))
    rows = None
    for ref in client.artifacts(target):
        if ref.get("name") == "transcript.jsonl":
            rows = trace.load(client.download(ref["digest"]).decode("utf-8", errors="replace"))
            break
    return {"run_id": target, "run": run, "events": events, "transcript": rows}


def _tool_result(row: dict) -> dict:
    out = {"name": row.get("name"), "is_error": row.get("is_error"), "duration_ms": row.get("duration_ms")}
    try:
        body = json.loads(row.get("content") or "")
        out["exit_code"] = body.get("exit_code")
        out["stdout"], out["stderr"] = body.get("stdout") or "", body.get("stderr") or ""
        if body.get("timed_out"):
            out["timed_out"] = True
    except (ValueError, AttributeError):
        out["output"] = str(row.get("content") or "")
    return out


def build(source: dict) -> dict:
    """-> the stable JSON shape: run header, one entry per turn, running and final token/cost totals."""
    events, rows = source["events"], source.get("transcript")
    turns: dict[int, dict] = {}

    def turn(n: int) -> dict:
        return turns.setdefault(
            n, {"turn": n, "request": {}, "response": {}, "usage": {}, "tool_calls": [], "tool_results": []}
        )

    for e in events:
        p = e.get("payload") or {}
        n = p.get("turn")
        if not isinstance(n, int):
            continue
        t, kind = turn(n), e.get("type")
        if kind == "model.request":
            t["request"] = {k: p[k] for k in ("prompt_bytes", "tools", "max_output_tokens") if p.get(k) is not None}
        elif kind == "model.response":
            t["response"] = {
                k: p[k]
                for k in ("stop_reason", "tool_calls", "latency_ms", "provider", "model", "response_id")
                if p.get(k) is not None
            }
        elif kind == "usage.recorded":
            t["usage"] = {k: v for k, v in p.items() if k != "turn" and v is not None}
        elif kind == "tool.call":
            t["tool_calls"].append({"name": p.get("name"), "argument_bytes": p.get("argument_bytes")})
        elif kind == "tool.result":
            t["tool_results"].append(
                {k: p[k] for k in ("name", "is_error", "result_bytes", "duration_ms") if p.get(k) is not None}
            )
    for row in rows or []:
        n = row.get("turn")
        if not isinstance(n, int):
            continue
        t = turn(n)
        if row.get("type") == "assistant":
            if row.get("usage"):
                t["usage"] = {k: v for k, v in row["usage"].items() if v is not None}
            t["reply"] = {k: row[k] for k in ("text", "reasoning") if row.get(k) is not None}
            t["response"] = {
                **t["response"],
                **{k: row[k] for k in ("stop_reason", "latency_ms", "model", "provider") if row.get(k) is not None},
            }
            # The transcript repeats the turn's tool calls and results with arguments and output, which the
            # events only size; keep the richer copy.
            t["tool_calls"] = [
                {"name": c.get("name"), "arguments": c.get("arguments")} for c in row.get("tool_calls") or []
            ]
            t["tool_results"] = []
        elif row.get("type") == "tool":
            t["tool_results"].append(_tool_result(row))

    ordered = [turns[n] for n in sorted(turns)]
    running = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
    for t in ordered:
        for k in running:
            if isinstance(t["usage"].get(k), (int, float)):
                running[k] += t["usage"][k]
        t["running"] = dict(running)
    run = source.get("run") or {}
    totals = {
        "input_tokens": running["input_tokens"],
        "output_tokens": running["output_tokens"],
        "cost_usd": round(running["cost_usd"], 6),
        "turns": len(ordered),
    }
    return {
        "run_id": source["run_id"],
        "agent_id": run.get("agent_id"),
        "status": run.get("status"),
        "terminal_reason": run.get("terminal_reason"),
        "transcript": rows is not None,
        "turns": ordered,
        "totals": totals,
    }


def _usage_line(usage: dict) -> str:
    parts = [
        f"in {usage['input_tokens']}" if "input_tokens" in usage else None,
        f"out {usage['output_tokens']}" if "output_tokens" in usage else None,
        f"cached {usage['cache_read_tokens']}" if usage.get("cache_read_tokens") else None,
        f"reasoning {usage['reasoning_tokens']}" if usage.get("reasoning_tokens") else None,
        f"${usage['cost_usd']:.6f}" if isinstance(usage.get("cost_usd"), (int, float)) else None,
    ]
    return " · ".join(p for p in parts if p) or "not reported"


def render(data: dict, full: bool = False) -> str:
    head = f"run {data['run_id']}"
    if data.get("agent_id"):
        head += f" ({data['agent_id']})"
    if data.get("status"):
        head += f" status {data['status']}"
    if data.get("terminal_reason"):
        head += f" ({data['terminal_reason']})"
    if data["transcript"]:
        note = f"transcript: recorded ({data['totals']['turns']} turns)"
    else:
        note = "transcript: off for this run, showing events only"
    out = [head, note]
    for t in data["turns"]:
        meta = [f"latency {t['response']['latency_ms']} ms"] if t["response"].get("latency_ms") is not None else []
        out.append("")
        out.append(f"turn {t['turn']}" + (f"  ({', '.join(meta)})" if meta else ""))
        req = t["request"]
        bits = [
            f"prompt {req['prompt_bytes']} bytes" if "prompt_bytes" in req else None,
            f"{req['tools']} tools" if "tools" in req else None,
            f"max output {req['max_output_tokens']}" if "max_output_tokens" in req else None,
        ]
        bits = [b for b in bits if b]
        if bits:
            out.append(f"  model request: {', '.join(bits)}")
        reply = t.get("reply") or {}
        if reply.get("text"):
            out.append(f"  reply: {_clip(reply['text'], full)}")
        if reply.get("reasoning"):
            out.append(f"  reasoning: {_clip(reply['reasoning'], full)}")
        if t["response"].get("stop_reason"):
            out.append(f"  stop: {t['response']['stop_reason']}")
        for c in t["tool_calls"]:
            args = c.get("arguments") if "arguments" in c else {"argument_bytes": c.get("argument_bytes")}
            out.append(f"  tool call {c.get('name')}: {_clip(json.dumps(args, ensure_ascii=False), full)}")
        for r in t["tool_results"]:
            line = f"  tool result {r.get('name')}"
            if "exit_code" in r:
                line += f": exit {r['exit_code']}"
            elif r.get("is_error"):
                line += ": error"
            if r.get("duration_ms") is not None:
                line += f" ({r['duration_ms']} ms)"
            if r.get("timed_out"):
                line += " TIMED OUT"
            out.append(line)
            text = r.get("output") or "\n".join(s for s in (r.get("stdout"), r.get("stderr")) if s)
            if text:
                out.extend(f"    {line}" for line in str(_clip(text, full)).splitlines() or [""])
        if t["usage"]:
            out.append(f"  usage: {_usage_line(t['usage'])}")
            run = t["running"]
            cost = f", ${run['cost_usd']:.6f}" if run["cost_usd"] else ""
            out.append(f"  running: in {run['input_tokens']}, out {run['output_tokens']}{cost}")
    return "\n".join(out) + "\n"
