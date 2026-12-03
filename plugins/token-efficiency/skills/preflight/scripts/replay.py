"""Read-only replay of the token-efficiency preflight over past Claude Code sessions.

For each recent session: the first prompt the hook would have evaluated, the model
that actually answered it, and the verdict the current policy would give.
Prints to the terminal only; writes nothing.

Usage: preflight replay [N] [--exclude SESSION_ID]   (the current session is excluded)
"""
import glob
import importlib.util
import json
import os
import re
import sys
from collections import Counter

spec = importlib.util.spec_from_file_location(
    "mp", os.path.join(os.path.dirname(os.path.realpath(__file__)), "model-preflight.py"))
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)

LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 100
EXCLUDE = sys.argv[sys.argv.index("--exclude") + 1] if "--exclude" in sys.argv \
    else os.environ.get("CLAUDE_CODE_SESSION_ID", "")
# Effort is not recorded in old transcripts: assume the current setting.
EFFORT = mp.detect_model({"cwd": os.getcwd()}, {}, {})["effort"]
# Claude Code names project folders after the path with non-alphanumerics as "-".
HOME_PREFIX = re.sub(r"[^A-Za-z0-9]", "-", os.path.expanduser("~")) + "-"
SKIP_PREFIXES = ("<command-name>", "<local-command", "<command-message>", "Caveat:", "<system-reminder>",
                 "[Request interrupted", "<bash-", "<user-prompt-submit-hook>", "<task-notification>")


def prompt_text(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return None


def first_eligible(path, policy):
    """Mimic the hook: first prompt with >= min_words among the first N prompts,
    paired with the model that answered it."""
    min_words = mp.pget(policy, "evaluation", "min_words", default=3)
    max_prompts = mp.pget(policy, "evaluation", "max_prompts_considered", default=5)
    chosen, model, seen = None, None, 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict) or e.get("isSidechain") or e.get("isMeta"):
                    continue
                msg = e.get("message") if isinstance(e.get("message"), dict) else {}
                if chosen is None and e.get("type") == "user":
                    text = prompt_text(msg)
                    if not text or not text.strip() or text.lstrip().startswith(SKIP_PREFIXES):
                        continue
                    seen += 1
                    if seen > max_prompts:
                        return None, None
                    if len(text.split()) >= min_words:
                        chosen = text
                elif chosen is not None and e.get("type") == "assistant":
                    m = msg.get("model")
                    if isinstance(m, str) and not m.startswith("<"):
                        model = m
                        break
    except OSError:
        return None, None
    return chosen, model


def main():
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not be UTF-8
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    policy = mp.load_policy()
    files = [f for f in glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl"))
             if EXCLUDE not in os.path.basename(f) or not EXCLUDE]
    files.sort(key=os.path.getmtime, reverse=True)
    rows = []
    for path in files:
        if len(rows) >= LIMIT:
            break
        prompt, model = first_eligible(path, policy)
        if not prompt or not model:
            continue
        info = {"model": model, "effort": EFFORT, "thinking": False}
        mtier = mp.model_tier(info, policy)
        if mp.has_override(prompt, policy):
            verdict, cls = "override", None
        else:
            cls = mp.classify(prompt, policy, [])
            verdict = mp.decide(cls, mtier, policy) if mtier is not None else "model_unknown"
        rows.append({"project": os.path.basename(os.path.dirname(path)).replace(HOME_PREFIX, "~/")[:28],
                     "prompt": prompt, "model": model, "mtier": mtier, "verdict": verdict, "cls": cls})

    counts = Counter(r["verdict"] for r in rows)
    print(f"Replayed {len(rows)} sessions (most recent first), effort assumed '{EFFORT or 'default'}'.\n")
    for v, n in counts.most_common():
        print(f"  {v:<22} {n:>4}  {n / len(rows):6.1%}")
    print("\nBy model that answered:")
    for (m, v), n in sorted(Counter((r["model"], r["verdict"]) for r in rows).items()):
        print(f"  {m:<22} {v:<20} {n}")

    def show(title, verdict):
        items = [r for r in rows if r["verdict"] == verdict]
        if not items:
            return
        print(f"\n{title} ({len(items)})")
        for i, r in enumerate(items, 1):
            c = r["cls"]
            ev = "; ".join(f"t{t}: {', '.join(v)}" for t, v in sorted(c["hits"].items())) or "no keywords"
            text = " ".join(r["prompt"].split())
            print(f"  {verdict[0].upper()}{i:<3} [{r['model']} -> task t{c['task_tier']}, conf {c['confidence']}] {r['project']}")
            print(f"       \"{text[:110]}{'…' if len(text) > 110 else ''}\"")
            print(f"       evidence: {ev}")

    show("WOULD BE BLOCKED", "blocked_overkill")
    show("WOULD GET THE HAIKU CHECK", "advisory")


if __name__ == "__main__":
    main()
