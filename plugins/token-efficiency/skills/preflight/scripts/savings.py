#!/usr/bin/env python3
"""Estimate what the preflight saved, from local session transcripts.

For every session the preflight flagged (a block or a haiku check), the baseline
is the model the session was on when it was flagged. Each reply's real token
usage is priced twice: on the model that produced it, and on the baseline.
Replies on a cheaper model count the difference; replies on the baseline or a
pricier model count zero. Prices come from `pricing` in policy.json.

It is an estimate: it assumes the baseline model would have used the same
tokens. Main conversation only (subagents, including the haiku checks, are not
counted). Read-only; prints to the terminal.

Usage: preflight savings [--days 30] [--json]
"""
from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict

spec = importlib.util.spec_from_file_location(
    "mp", os.path.join(os.path.dirname(os.path.realpath(__file__)), "model-preflight.py"))
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)

FLAGGED = ("blocked_overkill", "advisory")


def price_row(model, policy):
    """Pricing row for a model id or alias ("opus[1m]" -> the opus family default)."""
    pricing = mp.pget(policy, "pricing", default={})
    models = mp.pget(pricing, "models", default={})
    if not isinstance(model, str):
        return None, None
    name = re.sub(r"\[.*?\]", "", model.strip().lower()).strip()
    if isinstance(models.get(name), dict):
        return name, models[name]
    family = mp.model_family(model, policy)
    default = mp.pget(pricing, "family_defaults", default={}).get(family)
    if isinstance(default, str) and isinstance(models.get(default), dict):
        return default, models[default]
    return None, None


def usage_cost(usage: dict, row: dict) -> float:
    n = lambda key: mp.as_int(usage.get(key))  # noqa: E731
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    write_1h = mp.as_int(split.get("ephemeral_1h_input_tokens"))
    write_5m = mp.as_int(split.get("ephemeral_5m_input_tokens")) if split else n("cache_creation_input_tokens")
    prompt = n("input_tokens") + n("cache_read_input_tokens") + n("cache_creation_input_tokens")
    rates = row
    long_ctx = row.get("long_context")
    if isinstance(long_ctx, dict) and prompt > mp.as_int(long_ctx.get("above_prompt_tokens"), 10 ** 12):
        rates = {**row, **long_ctx}
    rate = lambda key: rates.get(key) if isinstance(rates.get(key), (int, float)) else 0  # noqa: E731
    return (n("input_tokens") * rate("input") + write_5m * rate("cache_write_5m")
            + write_1h * rate("cache_write_1h") + n("cache_read_input_tokens") * rate("cache_read")
            + n("output_tokens") * rate("output")) / 1_000_000


def replies(path: str) -> list[tuple[str, dict]]:
    """(model, usage) per assistant message; a message spans several lines, the last wins."""
    by_id: dict[str, tuple[str, dict]] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict) or e.get("type") != "assistant" or e.get("isSidechain") is True:
                    continue
                msg = e.get("message") if isinstance(e.get("message"), dict) else {}
                model, usage = msg.get("model"), msg.get("usage")
                if isinstance(model, str) and not model.startswith("<") and isinstance(usage, dict):
                    by_id[str(msg.get("id") or e.get("uuid") or len(by_id))] = (model, usage)
    except OSError:
        return []
    return list(by_id.values())


def find_transcript(session_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", session_id or ""):
        return None
    hits = glob.glob(os.path.join(mp.projects_dir(), "*", session_id + ".jsonl"))
    return hits[0] if hits else None


def compute(days: int, policy: dict) -> dict:
    cutoff = time.time() - days * 86400
    flagged: dict[str, dict] = {}
    outcome: dict[str, str] = {}
    for e in mp.read_events():
        if (mp.parse_iso(e.get("ts")) or 0) < cutoff or not isinstance(e.get("session_id"), str):
            continue
        sid = e["session_id"]
        if e.get("event") in FLAGGED and sid not in flagged:
            flagged[sid] = {"kind": e["event"], "model": e.get("model")}
        elif e.get("event") in ("complied", "insisted"):
            outcome[sid] = e["event"]

    totals = Counter()
    pairs: dict[str, Counter] = defaultdict(Counter)
    tokens = Counter()
    missing, unpriced = [], set()
    for sid, flag in flagged.items():
        base_id, base_row = price_row(flag["model"], policy)
        if not base_row:
            unpriced.add(str(flag["model"]))
            continue
        path = find_transcript(sid)
        if not path:
            missing.append(sid)
            continue
        session_saving, cheaper_models = 0.0, set()
        for model, usage in replies(path):
            model_id, row = price_row(model, policy)
            if not row:
                unpriced.add(model)
                continue
            actual, baseline = usage_cost(usage, row), usage_cost(usage, base_row)
            if baseline > actual:
                session_saving += baseline - actual
                totals["actual"] += actual
                totals["baseline"] += baseline
                totals["replies"] += 1
                cheaper_models.add(model_id)
                for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
                    tokens[key] += mp.as_int(usage.get(key))
        if cheaper_models:
            totals["moved"] += 1
            pair = f"{base_id} -> {', '.join(sorted(cheaper_models))}"
            pairs[pair]["sessions"] += 1
            pairs[pair]["saving"] += session_saving
        else:
            totals["stayed"] += 1

    kinds = Counter(f["kind"] for f in flagged.values())
    return {
        "days": days,
        "flagged_sessions": len(flagged),
        "blocked": kinds["blocked_overkill"],
        "haiku_checks": kinds["advisory"],
        "insisted": sum(1 for v in outcome.values() if v == "insisted"),
        "moved_sessions": totals["moved"],
        "stayed_sessions": totals["stayed"],
        "cheaper_replies": totals["replies"],
        "tokens": dict(tokens),
        "cost_as_run": round(totals["actual"], 6),
        "cost_on_original_model": round(totals["baseline"], 6),
        "estimated_saving": round(totals["baseline"] - totals["actual"], 6),
        "by_switch": {k: {"sessions": v["sessions"], "saving": round(v["saving"], 6)} for k, v in pairs.items()},
        "missing_transcripts": len(missing),
        "unpriced_models": sorted(unpriced),
        "prices_as_of": mp.pget(policy, "pricing", "as_of", default="?"),
    }


def money(value: float) -> str:
    return f"${value:,.2f}" if value >= 0.01 or value == 0 else f"${value:.4f}"


def tokens_str(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1_000_000 else f"{n / 1e3:.0f}k" if n >= 1000 else str(n)


def report(r: dict) -> None:
    print(f"Token-efficiency savings, last {r['days']} day(s) (estimate)")
    print(f"  Sessions flagged by the preflight:   {r['flagged_sessions']} "
          f"(blocked {r['blocked']}, haiku check {r['haiku_checks']})")
    if not r["flagged_sessions"]:
        print("\nNothing flagged yet, so nothing saved yet. Check back after a few sessions.")
        return
    print(f"  Moved to a cheaper model:            {r['moved_sessions']} session(s), {r['cheaper_replies']} replies")
    print(f"  Stayed on the original model:        {r['stayed_sessions']} session(s)"
          + (f", {r['insisted']} after insisting" if r["insisted"] else ""))
    if r["moved_sessions"]:
        t = r["tokens"]
        total = sum(t.values())
        print(f"  Tokens on the cheaper models:        {tokens_str(total)} (input {tokens_str(t.get('input_tokens', 0))}, "
              f"cache write {tokens_str(t.get('cache_creation_input_tokens', 0))}, "
              f"cache read {tokens_str(t.get('cache_read_input_tokens', 0))}, "
              f"output {tokens_str(t.get('output_tokens', 0))})")
        base, actual, saving = r["cost_on_original_model"], r["cost_as_run"], r["estimated_saving"]
        print(f"  Cost as run:                         {money(actual)}")
        print(f"  Same tokens on the original model:   {money(base)}")
        print(f"  Estimated saving:                    {money(saving)}"
              + (f" ({saving / base:.0%})" if base else ""))
        print("\nBy switch:")
        for pair, v in sorted(r["by_switch"].items(), key=lambda kv: -kv[1]["saving"]):
            print(f"  {pair:<48} {v['sessions']} session(s)  {money(v['saving'])}")
    notes = []
    if r["missing_transcripts"]:
        notes.append(f"{r['missing_transcripts']} session log(s) not found (deleted or another machine)")
    if r["unpriced_models"]:
        notes.append("no price for: " + ", ".join(r["unpriced_models"]) + " (add them to pricing in policy.json)")
    for note in notes:
        print(f"\nNote: {note}.")
    print(f"\nAPI-equivalent prices from policy.json (as of {r['prices_as_of']}). On a Pro/Max plan you don't pay "
          "per token; read this as how much usage moved off the bigger model.")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not be UTF-8
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="preflight savings", description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    policy = mp.load_policy()
    if not mp.pget(policy, "pricing", "models", default={}):
        print(f"no pricing table in {mp.policy_path()}", file=sys.stderr)
        return 1
    result = compute(args.days, policy)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        report(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
