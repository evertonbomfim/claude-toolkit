#!/usr/bin/env python3
"""Backtest policy.json changes against a JSONL file of sample payloads.

Each line: {"prompt": "...", "model": "opus", "effort": "high", "thinking": false,
            "expected_tier": 1, "expected_verdict": "blocked_overkill"}
Only `prompt` is required; `model` defaults to --default-model. The events log
cannot be replayed (it never stores prompt text), so keep a curated sample file.

  preflight backtest                                   # current policy, bundled samples
  preflight backtest my-samples.jsonl --candidate new-policy.json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("model_preflight", os.path.join(HERE, "model-preflight.py"))
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)

VERDICTS = ("blocked_overkill", "blocked_underpowered", "advisory", "abstain", "pass", "model_unknown")


def load_samples(path: str) -> list[dict]:
    samples = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                print(f"skipping line {n}: invalid JSON", file=sys.stderr)
                continue
            if isinstance(obj, dict) and isinstance(obj.get("prompt"), str):
                samples.append(obj)
    return samples


def run(policy: dict, samples: list[dict], default_model: str, learned: list[dict]) -> list[dict]:
    results = []
    for s in samples:
        info = {"model": s.get("model") or default_model, "effort": mp.effort_from_value(s.get("effort")),
                "thinking": s.get("thinking") is True}
        mtier = mp.model_tier(info, policy)
        cls = mp.classify(s["prompt"], policy, learned)
        verdict = mp.decide(cls, mtier, policy) if mtier is not None else "model_unknown"
        results.append({"verdict": verdict, "task_tier": cls["task_tier"], "model_tier": mtier})
    return results


def report(name: str, results: list[dict], samples: list[dict]) -> None:
    counts = Counter(r["verdict"] for r in results)
    total = len(results) or 1
    print(f"\n{name}")
    for v in VERDICTS:
        if counts[v]:
            print(f"  {v:<22} {counts[v]:>4}  {counts[v] / total:6.1%}")
    blocks = counts["blocked_overkill"] + counts["blocked_underpowered"]
    print(f"  block rate {blocks / total:.1%}   advisory rate {counts['advisory'] / total:.1%}")
    tiers = [(r["task_tier"], s["expected_tier"]) for r, s in zip(results, samples)
             if isinstance(s.get("expected_tier"), int)]
    if tiers:
        exact = sum(1 for got, want in tiers if got == want)
        mae = sum(abs(got - want) for got, want in tiers) / len(tiers)
        print(f"  tier accuracy {exact}/{len(tiers)} ({exact / len(tiers):.0%}), mean abs error {mae:.2f}")
    expected = [(r["verdict"], s["expected_verdict"]) for r, s in zip(results, samples)
                if isinstance(s.get("expected_verdict"), str)]
    if expected:
        ok = sum(1 for got, want in expected if got == want)
        print(f"  verdict matches {ok}/{len(expected)}")
        false_blocks = sum(1 for got, want in expected if got.startswith("blocked") and not want.startswith("blocked"))
        print(f"  false blocks {false_blocks}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not be UTF-8
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("samples", nargs="?", default=os.path.join(os.path.dirname(HERE), "samples.jsonl"))
    parser.add_argument("--baseline", default=mp.policy_path(), help="policy to compare against")
    parser.add_argument("--candidate", help="modified policy to evaluate")
    parser.add_argument("--default-model", default="opus")
    parser.add_argument("--no-learned", action="store_true", help="ignore learned.json patterns")
    parser.add_argument("--show", action="store_true", help="list every sample's verdict")
    args = parser.parse_args()

    samples = load_samples(args.samples)
    if not samples:
        print(f"no samples in {args.samples}", file=sys.stderr)
        return 1
    baseline = mp.read_json(args.baseline)
    if not baseline:
        print(f"baseline policy missing or invalid: {args.baseline}", file=sys.stderr)
        return 1
    learned = [] if args.no_learned else mp.load_learned()
    base_results = run(baseline, samples, args.default_model, learned)
    print(f"{len(samples)} samples from {args.samples}")
    report(f"baseline: {args.baseline}", base_results, samples)

    if args.show:
        print()
        for i, (r, s) in enumerate(zip(base_results, samples)):
            print(f"  #{i:<3} {r['verdict']:<20} task {r['task_tier']} model {r['model_tier']}  "
                  f"{s['prompt'][:70]!r}")

    if args.candidate:
        candidate = mp.read_json(args.candidate)
        if not candidate:
            print(f"candidate policy missing or invalid: {args.candidate}", file=sys.stderr)
            return 1
        cand_results = run(candidate, samples, args.default_model, learned)
        report(f"candidate: {args.candidate}", cand_results, samples)
        changed = [(i, b, c) for i, (b, c) in enumerate(zip(base_results, cand_results))
                   if b["verdict"] != c["verdict"] or b["task_tier"] != c["task_tier"]]
        print(f"\nchanged: {len(changed)} sample(s)")
        for i, b, c in changed:
            print(f"  #{i:<3} {b['verdict']} (t{b['task_tier']}) -> {c['verdict']} (t{c['task_tier']})  "
                  f"{samples[i]['prompt'][:60]!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
