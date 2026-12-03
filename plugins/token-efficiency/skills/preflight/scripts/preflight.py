#!/usr/bin/env python3
"""preflight: control the token-efficiency model preflight.

Status, stats, dry-run checks, the justification / learning loop used by the
token-efficiency skill, policy backtests and the test suite. Shares all logic
with model-preflight.py. Stdlib only.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from collections import Counter

HERE = os.path.dirname(os.path.realpath(__file__))
HOOK_PATH = os.path.join(HERE, "model-preflight.py")


def load_hook():
    spec = importlib.util.spec_from_file_location("model_preflight", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mp = load_hook()


def fmt_tier(value) -> str:
    return str(value) if isinstance(value, int) else "?"


def open_advisory(state: dict) -> dict | None:
    adv = state.get("advisory")
    if not adv:
        return None
    ts = mp.parse_iso(adv.get("ts"))
    if ts is None or time.time() - ts > mp.ADVISORY_TTL_SECONDS:
        return None
    return adv


def pop_pending(state: dict, session: str | None) -> dict | None:
    pending = state["pending"]
    for i in range(len(pending) - 1, -1, -1):
        if session is None or pending[i].get("session_id") == session:
            return pending.pop(i)
    return None


# ---------------------------------------------------------------- commands

def cmd_pending(args) -> int:
    """Fallback for when hook context injection is unavailable (Flow C)."""
    if mp.is_disabled():
        print("token-efficiency: disabled, nothing to do.")
        return 0
    state = mp.load_state()
    pending = [p for p in state["pending"] if args.session in (None, p.get("session_id"))]
    adv = open_advisory(state)
    if adv and args.session and adv.get("session_id") != args.session:
        adv = None
    if not pending and not adv:
        print("token-efficiency: clear, proceed normally.")
        return 0
    policy = mp.load_policy()
    if pending:
        print(mp.insisted_context(pending[-1], policy))
        if len(pending) > 1:
            print(f"({len(pending) - 1} older pending justification(s); see `status`.)")
    if adv:
        rec = mp.recommendation(mp.as_int(adv.get("task_tier"), 2), policy)
        print(f"[token-efficiency advisory] Open advisory: task tier {adv.get('task_tier')} vs "
              f"{adv.get('model')} at tier {adv.get('model_tier')}. Run Flow A (haiku scope check), "
              f"suggest {rec['command']} if confirmed, then `preflight resolve --tier N --reason ...`.")
    return 0


def cmd_status(args) -> int:
    disabled_by = []
    if os.environ.get("TOKEN_EFFICIENCY_OFF", "").strip().lower() in ("1", "true", "yes", "on"):
        disabled_by.append("TOKEN_EFFICIENCY_OFF")
    if os.path.exists(mp.data_path("off")):
        disabled_by.append(mp.data_path("off"))
    policy = mp.load_policy()
    state = mp.load_state()
    print(f"enabled:   {'no (' + ', '.join(disabled_by) + ')' if disabled_by else 'yes'}")
    print(f"home:      {mp.te_home()}")
    print(f"policy:    {mp.policy_path()} ({'ok' if policy else 'MISSING OR INVALID: hook fails open'})")
    print(f"sessions:  {len(state['sessions'])} tracked")
    verdict = mp.read_json(mp.data_path("verdict"))
    if verdict:
        print(f"last verdict: {verdict.get('event')} at {verdict.get('ts', '?')}: task tier "
              f"{fmt_tier(verdict.get('task_tier'))} vs {verdict.get('model')} tier "
              f"{fmt_tier(verdict.get('model_tier'))} (confidence {verdict.get('confidence')})")
    else:
        print("last verdict: none")
    adv = open_advisory(state)
    print(f"open advisory: {'session ' + str(adv.get('session_id'))[:8] + ', task tier ' + str(adv.get('task_tier')) if adv else 'none'}")
    print(f"pending justifications: {len(state['pending'])}")
    for p in state["pending"]:
        print(f"  - {p.get('id')} {p.get('ts')}: task tier {p.get('task_tier')} on {p.get('model')}")
    learned = mp.load_learned()
    print(f"learned patterns: {len(learned)}")
    for i, p in enumerate(learned):
        print(f"  [{i}] {' + '.join(p['terms'])} -> min tier {p['min_tier']} ({p.get('reason', '')})")
    return 0


def cmd_stats(args) -> int:
    cutoff = time.time() - args.days * 86400
    events = [e for e in mp.read_events() if (mp.parse_iso(e.get("ts")) or 0) >= cutoff]
    decisions = Counter(e.get("event") for e in events)
    evaluated = [e for e in events if e.get("event") in
                 ("pass", "advisory", "abstain", "blocked_overkill", "blocked_underpowered")]
    models = Counter(str(e.get("model")) for e in evaluated)
    pairs = Counter(f"model {fmt_tier(e.get('model_tier'))} -> task {fmt_tier(e.get('task_tier'))}"
                    for e in evaluated)
    reasons = Counter(str(e.get("reason")) for e in events if e.get("event") == "justified")

    print(f"Token-efficiency stats, last {args.days} day(s): {len(events)} events, "
          f"{len(evaluated)} evaluated prompts")
    print("\nDecisions:")
    for name, n in decisions.most_common():
        print(f"  {name:<24} {n}")
    if models:
        print("\nModels (evaluated prompts):")
        for name, n in models.most_common():
            print(f"  {name:<24} {n}")
    if pairs:
        print("\nTier pairs:")
        for name, n in pairs.most_common():
            print(f"  {name:<24} {n}")
    complied, insisted = decisions["complied"], decisions["insisted"]
    if complied + insisted:
        rate = complied / (complied + insisted)
        print(f"\nCompliance on resubmission: {rate:.0%} ({complied} complied / {insisted} insisted)")
        if insisted > complied:
            print("Calibration hint: insistences exceed switches. The block may be too eager. "
                  "Review justifications below, add learned patterns, or raise "
                  "thresholds.block_min_trivial_hits / block_min_confidence; check with `preflight backtest`.")
    else:
        print("\nCompliance on resubmission: n/a (no blocked prompt was re-sent)")
    if reasons:
        print("\nJustifications:")
        for name, n in reasons.most_common():
            print(f"  {name:<40} {n}")
    return 0


def cmd_check(args) -> int:
    policy = mp.load_policy()
    if not policy:
        print(f"policy missing or invalid: {mp.policy_path()}", file=sys.stderr)
        return 1
    info = {"model": args.model, "source": "cli", "effort": args.effort, "thinking": args.thinking}
    if not args.model:
        detected = mp.detect_model({"cwd": os.getcwd()}, {}, {})
        info.update(model=detected["model"], source=detected["source"])
        info["effort"] = args.effort or detected["effort"]
        info["thinking"] = args.thinking or detected["thinking"]
    mtier = mp.model_tier(info, policy)
    cls = mp.classify(args.prompt, policy, mp.load_learned())
    verdict = mp.decide(cls, mtier, policy) if mtier is not None else "model_unknown"
    rec = mp.recommendation(cls["task_tier"], policy)
    if args.json:
        print(json.dumps({"verdict": verdict, "model": info, "model_tier": mtier,
                          "recommended": rec, **cls}, indent=2))
        return 0
    print(f"verdict:     {verdict}")
    print(f"model:       {info['model']} (tier {fmt_tier(mtier)}; effort={info['effort'] or '-'}, "
          f"thinking={'yes' if info['thinking'] else 'no'}, source={info['source']})")
    print(f"task tier:   {cls['task_tier']}  confidence {cls['confidence']}/3  "
          f"trivial hits {cls['trivial_hits']}  complexity hits {cls['complexity_hits']}")
    for tier, terms in sorted(cls["hits"].items()):
        print(f"  tier-{tier} keywords: {', '.join(terms)}")
    s = cls["signals"]
    print(f"signals:     words={s['words']} file_paths={s['file_paths']} code_fences={s['code_fences']} "
          f"list_items={s['list_items']} stack_trace={s['stack_trace']} floors={s['floors'] or '-'} "
          f"learned={s['learned'] or '-'}")
    print(f"recommended: {rec['command']}" + (f" ({rec['note']})" if rec["note"] else ""))
    return 0


def cmd_resolve(args) -> int:
    with mp.StateLock():
        state = mp.load_state()
        item = pop_pending(state, args.session)
        if item:
            event = {"event": "justified", "session_id": item.get("session_id"),
                     "prompt_hash": item.get("prompt_hash"), "model": item.get("model"),
                     "model_tier": item.get("model_tier"), "task_tier": item.get("task_tier"),
                     "reason": args.reason[:200]}
        elif state.get("advisory"):
            adv = state["advisory"]
            state["advisory"] = None
            event = {"event": "resolved", "session_id": adv.get("session_id"),
                     "prompt_hash": adv.get("prompt_hash"), "model": adv.get("model"),
                     "model_tier": adv.get("model_tier"), "task_tier": adv.get("task_tier"),
                     "reason": args.reason[:200]}
        else:
            print("token-efficiency: nothing pending to resolve.")
            return 0
        if args.tier is not None:
            event["confirmed_tier"] = args.tier
        mp.save_state(state)
    mp.append_event(event)
    print(f"token-efficiency: recorded {event['event']} ({event['reason']}).")
    return 0


def cmd_learn(args) -> int:
    terms = sorted({t.strip() for t in args.terms.split(",") if t.strip()})
    if not terms:
        print("learn: --terms needs at least one term", file=sys.stderr)
        return 1
    key = sorted(mp.normalize(t) for t in terms)
    with mp.StateLock():
        patterns = mp.load_learned()
        now = mp.now_iso()
        for p in patterns:
            if sorted(mp.normalize(t) for t in p["terms"]) == key:
                p.update(min_tier=args.min_tier, reason=args.reason[:200], updated=now)
                action = "updated"
                break
        else:
            patterns.append({"terms": terms, "min_tier": args.min_tier, "reason": args.reason[:200],
                             "created": now, "updated": now})
            action = "saved"
        mp.save_learned(patterns)
        state = mp.load_state()
        item = pop_pending(state, args.session)
        if item:
            mp.save_state(state)
    mp.append_event({"event": "learned", "terms": terms, "min_tier": args.min_tier,
                     "reason": args.reason[:200]})
    if item:
        mp.append_event({"event": "justified", "session_id": item.get("session_id"),
                         "prompt_hash": item.get("prompt_hash"), "model": item.get("model"),
                         "model_tier": item.get("model_tier"), "task_tier": item.get("task_tier"),
                         "reason": args.reason[:200], "learned": True})
    print(f"token-efficiency: {action} pattern {' + '.join(terms)} -> min tier {args.min_tier}"
          + (" and closed the pending justification." if item else "."))
    return 0


def cmd_forget(args) -> int:
    with mp.StateLock():
        patterns = mp.load_learned()
        if not 0 <= args.index < len(patterns):
            print(f"forget: no pattern at index {args.index} ({len(patterns)} saved)", file=sys.stderr)
            return 1
        removed = patterns.pop(args.index)
        mp.save_learned(patterns)
    mp.append_event({"event": "forgot", "terms": removed["terms"], "min_tier": removed["min_tier"]})
    print(f"token-efficiency: removed pattern {' + '.join(removed['terms'])}.")
    return 0


def cmd_on(args) -> int:
    try:
        os.remove(mp.data_path("off"))
    except FileNotFoundError:
        pass
    note = " (TOKEN_EFFICIENCY_OFF is still set in this environment)" \
        if os.environ.get("TOKEN_EFFICIENCY_OFF", "").strip().lower() in ("1", "true", "yes", "on") else ""
    print("token-efficiency: on" + note)
    return 0


def cmd_off(args) -> int:
    mp.write_text_atomic(mp.data_path("off"), mp.now_iso() + "\n")
    print(f"token-efficiency: off (delete {mp.data_path('off')} or run `on` to re-enable)")
    return 0


def tier_arg(value: str) -> int:
    tier = int(value)
    if not 1 <= tier <= 4:
        raise argparse.ArgumentTypeError("tier must be 1-4")
    return tier


PASSTHROUGH = {"backtest": (sys.executable, os.path.join(HERE, "backtest.py")),
               "test": ("bash", os.path.join(HERE, "smoke-test.sh")),
               "replay": (sys.executable, os.path.join(HERE, "replay.py")),
               "savings": (sys.executable, os.path.join(HERE, "savings.py"))}


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not be UTF-8
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in PASSTHROUGH:
        return subprocess.call([*PASSTHROUGH[argv[0]], *argv[1:]])
    parser = argparse.ArgumentParser(prog="preflight", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pending", help="anything waiting for a justification or a haiku check?")
    p.add_argument("--session")
    p.set_defaults(func=cmd_pending)
    sub.add_parser("status", help="enabled state, last verdict, pending, learned").set_defaults(func=cmd_status)
    p = sub.add_parser("stats", help="decision statistics")
    p.add_argument("--days", type=int, default=30)
    p.set_defaults(func=cmd_stats)
    p = sub.add_parser("check", help="dry run: how would this prompt be rated? (touches no state)")
    p.add_argument("--prompt", required=True)
    p.add_argument("--model", help="e.g. opus, sonnet, claude-haiku-5-5 (default: detect)")
    p.add_argument("--thinking", action="store_true")
    p.add_argument("--effort", choices=mp.EFFORT_LEVELS)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("resolve", help="close a pending insistence (justified) or advisory (resolved)")
    p.add_argument("--reason", required=True)
    p.add_argument("--tier", type=tier_arg, help="tier confirmed by the haiku scope check")
    p.add_argument("--session")
    p.set_defaults(func=cmd_resolve)
    p = sub.add_parser("learn", help="save a learned minimum-tier pattern (all terms must match)")
    p.add_argument("--terms", required=True, help="comma-separated; `*` suffix = prefix wildcard")
    p.add_argument("--min-tier", type=tier_arg, required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--session")
    p.set_defaults(func=cmd_learn)
    p = sub.add_parser("forget", help="delete a learned pattern by index (see status)")
    p.add_argument("--index", type=int, required=True)
    p.set_defaults(func=cmd_forget)
    sub.add_parser("on", help="re-enable the preflight").set_defaults(func=cmd_on)
    sub.add_parser("off", help="kill switch").set_defaults(func=cmd_off)
    sub.add_parser("backtest", help="compare policy changes on sample prompts (see backtest.py -h)")
    sub.add_parser("test", help="run the smoke-test suite")
    sub.add_parser("savings", help="estimated cost avoided by switching models (savings [--days 30] [--json])")
    sub.add_parser("replay", help="read-only: how would your last N sessions have been rated? (replay [N])")

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
