#!/usr/bin/env python3
"""Token-efficiency model preflight: Claude Code hook (Layer 1).

Handles three hook events with one script:
  UserPromptSubmit  classify the first prompt of a session (tier 1-4) and compare
                    it with the active model tier; block, advise or allow.
  SessionStart      cache the session's model (the only event that documents a
                    `model` field), used later as a model-detection fallback.
  PostModelSwitch   cache the new model when the payload carries one.

Stdlib only, zero API cost. Never persists raw prompt text (only a truncated
SHA-256). Fails open on every error: a broken preflight must never stop a prompt.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone

SCRIPTS_DIR = os.path.dirname(os.path.realpath(__file__))
SKILL_DIR = os.path.dirname(SCRIPTS_DIR)
REPORT_CLI = os.path.join(SCRIPTS_DIR, "preflight.py")
# How Claude should invoke the CLI: `python3` is not a reliable name on Windows,
# so use the interpreter that is running this hook there.
CLI_COMMAND = (f'"{sys.executable}" "{REPORT_CLI}"' if os.name == "nt" and sys.executable
               else f'python3 "{REPORT_CLI}"')

MAX_SESSIONS = 200
MAX_PENDING = 20
EVENTS_MAX_BYTES = 5_000_000
TRANSCRIPT_TAIL_BYTES = 1_000_000
ADVISORY_TTL_SECONDS = 1800
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


# ---------------------------------------------------------------- paths / io

def te_home() -> str:
    return os.environ.get("TOKEN_EFFICIENCY_HOME") or os.path.join(
        os.path.expanduser("~"), ".claude", "token-efficiency")


def projects_dir() -> str:
    """Where Claude Code keeps session transcripts (honours CLAUDE_CONFIG_DIR)."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(config, "projects")


def policy_path() -> str:
    return os.environ.get("TOKEN_EFFICIENCY_POLICY") or os.path.join(SKILL_DIR, "policy.json")


def data_path(name: str) -> str:
    return os.path.join(te_home(), {
        "state": "state.json",
        "events": "events.jsonl",
        "learned": "learned.json",
        "verdict": "last-verdict.json",
        "off": "OFF",
        "lock": ".lock",
    }[name])


def is_disabled() -> bool:
    if os.environ.get("TOKEN_EFFICIENCY_OFF", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    return os.path.exists(data_path("off"))


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def read_json(path: str, expected: type = dict):
    """Load JSON, returning an empty `expected` on any error or type mismatch."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return expected()
    return data if isinstance(data, expected) else expected()


def write_text_atomic(path: str, text: str) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows: target briefly open elsewhere
                if attempt == 4:
                    raise
                time.sleep(0.05)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json_atomic(path: str, data) -> None:
    write_text_atomic(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def append_event(event: dict) -> None:
    path = data_path("events")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.getsize(path) > EVENTS_MAX_BYTES:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            write_text_atomic(path, "".join(lines[len(lines) // 2:]))
    except OSError:
        pass
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_iso(), **event}, sort_keys=True) + "\n")


def safe_event(event: dict) -> None:
    try:
        append_event(event)
    except Exception:
        pass


def read_events() -> list[dict]:
    events = []
    try:
        with open(data_path("events"), encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    events.append(obj)
    except OSError:
        pass
    return events


class StateLock:
    """Best-effort exclusive lock (POSIX flock, 1s budget). Never raises."""

    def __enter__(self):
        self.fh = None
        try:
            import fcntl
            os.makedirs(te_home(), exist_ok=True)
            self.fh = open(data_path("lock"), "a")
            deadline = time.time() + 1.0
            while True:
                try:
                    fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() > deadline:
                        break
                    time.sleep(0.02)
        except Exception:
            pass
        return self

    def __exit__(self, *exc):
        try:
            if self.fh:
                self.fh.close()
        except Exception:
            pass
        return False


# ------------------------------------------------------------- typed guards

def as_int(value, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def as_str(value, default: str = "") -> str:
    return value if isinstance(value, str) else default


def pget(data, *keys, default=None):
    """Nested dict lookup that returns `default` on missing keys or wrong type."""
    cur = data
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    if default is not None:
        if isinstance(default, bool):
            return cur if isinstance(cur, bool) else default
        if isinstance(default, int):
            return as_int(cur, default)
        if not isinstance(cur, type(default)):
            return default
    return cur


def load_state() -> dict:
    raw = read_json(data_path("state"))
    sessions = raw.get("sessions")
    sessions = {k: v for k, v in sessions.items() if isinstance(k, str) and isinstance(v, dict)} \
        if isinstance(sessions, dict) else {}
    pending = raw.get("pending")
    pending = [p for p in pending if isinstance(p, dict)] if isinstance(pending, list) else []
    advisory = raw.get("advisory") if isinstance(raw.get("advisory"), dict) else None
    return {"version": 1, "sessions": sessions, "pending": pending, "advisory": advisory}


def save_state(state: dict) -> None:
    sessions = state.get("sessions", {})
    if len(sessions) > MAX_SESSIONS:
        ranked = sorted(sessions.items(), key=lambda kv: as_str(kv[1].get("updated")), reverse=True)
        state["sessions"] = dict(ranked[:MAX_SESSIONS])
    state["pending"] = state.get("pending", [])[-MAX_PENDING:]
    write_json_atomic(data_path("state"), state)


def load_learned() -> list[dict]:
    raw = read_json(data_path("learned"))
    patterns = raw.get("patterns")
    if not isinstance(patterns, list):
        return []
    clean = []
    for p in patterns:
        if not isinstance(p, dict):
            continue
        terms = p.get("terms")
        if not isinstance(terms, list):
            continue
        terms = [t for t in terms if isinstance(t, str) and t.strip()]
        tier = as_int(p.get("min_tier"), 0)
        if terms and 1 <= tier <= 4:
            clean.append({**p, "terms": terms, "min_tier": tier})
    return clean


def save_learned(patterns: list[dict]) -> None:
    write_json_atomic(data_path("learned"), {"version": 1, "patterns": patterns})


def load_policy() -> dict:
    return read_json(policy_path())


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.strip().encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------ text matching

def normalize(text: str) -> str:
    """Lowercase, strip accents, unify apostrophes, treat - _ / as spaces."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"[‘’`´]", "'", text)
    text = re.sub(r"[-_/]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


_TERM_CACHE: dict[str, re.Pattern | None] = {}


def term_regex(term: str):
    """Word-boundary regex for a policy term; a trailing `*` is a prefix wildcard."""
    if term in _TERM_CACHE:
        return _TERM_CACHE[term]
    norm = normalize(term)
    wildcard = norm.endswith("*")
    norm = norm.rstrip("*").strip()
    rx = None
    if norm:
        body = r"\s+".join(re.escape(part) for part in norm.split(" "))
        rx = re.compile(r"(?<!\w)" + body + (r"\w*" if wildcard else "") + r"(?!\w)")
    _TERM_CACHE[term] = rx
    return rx


def matched_terms(norm_text: str, terms) -> list[str]:
    hits = []
    for term in terms if isinstance(terms, list) else []:
        if isinstance(term, str):
            rx = term_regex(term)
            if rx and rx.search(norm_text) and term not in hits:
                hits.append(term)
    return hits


def group_terms(group: dict, languages: list[str]) -> list[str]:
    terms = group.get("terms")
    if isinstance(terms, list):
        return terms
    out: list[str] = []
    if isinstance(terms, dict):
        for lang in languages:
            if isinstance(terms.get(lang), list):
                out.extend(terms[lang])
    return out


def has_override(prompt: str, policy: dict) -> bool:
    for token in pget(policy, "override_tokens", default=["!keep", "--keep-model"]):
        if isinstance(token, str) and token and re.search(
                r"(?<!\S)" + re.escape(token) + r"(?!\S)", prompt, re.IGNORECASE):
            return True
    return False


# ---------------------------------------------------------- classification

def floor_from_table(value: int, table) -> int:
    """`table` is [[min_value, tier], ...]; returns the highest tier reached."""
    floor = 1
    for row in table if isinstance(table, list) else []:
        if isinstance(row, list) and len(row) == 2 and all(isinstance(x, int) for x in row):
            if value >= row[0]:
                floor = max(floor, row[1])
    return floor


def structural_signals(prompt: str, policy: dict) -> tuple[dict, int]:
    cfg = pget(policy, "structural", default={})
    exts = pget(cfg, "file_extensions", default=[])
    ext_rx = re.compile(r"\.(?:%s)$" % "|".join(re.escape(e) for e in exts if isinstance(e, str)),
                        re.IGNORECASE) if exts else None
    files = set()
    for tok in re.findall(r"[^\s`'\"()<>\[\]{},;]+", prompt):
        tok = tok.rstrip(".:!?")
        if "://" in tok or len(tok) < 3:
            continue
        if (ext_rx and ext_rx.search(tok)) or (tok.count("/") >= 2 and re.search(r"[A-Za-z]", tok)):
            files.add(tok)
    fences = re.findall(r"```.*?```", prompt, re.DOTALL)
    code_lines = sum(block.count("\n") for block in fences)
    list_items = len(re.findall(r"(?m)^\s*(?:\d+[.)]|[-*•])\s+\S", prompt))
    stack_trace = bool(re.search(
        r"Traceback \(most recent call last\)|^\s+at .+\(.+:\d+(?::\d+)?\)|Exception in thread|^panic:",
        prompt, re.MULTILINE))
    words = len(prompt.split())

    floors = {
        "file_paths": floor_from_table(len(files), pget(cfg, "file_paths", "floors", default=[])),
        "word_count": floor_from_table(words, pget(cfg, "word_count", "floors", default=[])),
    }
    if fences:
        floors["code_fence"] = pget(cfg, "code_fence", "floor", default=1)
        if code_lines >= pget(cfg, "code_fence", "long_lines", default=40):
            floors["code_fence"] = max(floors["code_fence"], pget(cfg, "code_fence", "long_floor", default=1))
    if list_items >= pget(cfg, "multi_step_list", "min_items", default=3):
        floors["multi_step_list"] = pget(cfg, "multi_step_list", "floor", default=1)
    if stack_trace:
        floors["stack_trace"] = pget(cfg, "stack_trace", "floor", default=1)
    signals = {"words": words, "file_paths": len(files), "code_fences": len(fences),
               "code_lines": code_lines, "list_items": list_items, "stack_trace": stack_trace,
               "floors": {k: v for k, v in floors.items() if v > 1}}
    return signals, max(floors.values())


def classify(prompt: str, policy: dict, learned: list[dict] | None = None) -> dict:
    """Pure function: prompt -> task tier, confidence and evidence (no I/O)."""
    norm = normalize(prompt)
    languages = [l for l in pget(policy, "languages", default=["en"]) if isinstance(l, str)]
    hits: dict[int, list[str]] = {1: [], 2: [], 3: [], 4: []}
    for group in pget(policy, "keyword_groups", default={}).values():
        if not isinstance(group, dict):
            continue
        tier = as_int(group.get("tier"), 0)
        if tier in hits:
            for term in matched_terms(norm, group_terms(group, languages)):
                if term not in hits[tier]:
                    hits[tier].append(term)

    trivial_hits = len(hits[1])
    complexity_hits = len(hits[3]) + len(hits[4])
    keyword_tier = max((t for t in hits if hits[t]), default=None)
    default_tier = pget(policy, "thresholds", "default_task_tier", default=2)
    base_tier = keyword_tier or default_tier

    if keyword_tier is None:
        confidence = 0
    elif keyword_tier == 1:
        confidence = trivial_hits
    elif keyword_tier == 2:
        confidence = len(hits[2]) + trivial_hits
    else:
        confidence = len(hits[keyword_tier])

    signals, floor = structural_signals(prompt, policy)
    learned_hits = []
    for idx, pattern in enumerate(learned or []):
        if all(term_regex(t) and term_regex(t).search(norm) for t in pattern["terms"]):
            learned_hits.append(idx)
            floor = max(floor, pattern["min_tier"])
    signals["learned"] = learned_hits

    task_tier = max(1, min(4, max(base_tier, floor)))
    if task_tier > base_tier:
        confidence -= 1  # structure or a learned rule disagrees with the keywords
    return {
        "task_tier": task_tier,
        "keyword_tier": keyword_tier,
        "confidence": max(0, min(3, confidence)),
        "trivial_hits": trivial_hits,
        "complexity_hits": complexity_hits,
        "hits": {str(t): v for t, v in hits.items() if v},
        "signals": signals,
        "words": signals["words"],
    }


# ------------------------------------------------------------ model tiers

def model_family(model: str | None, policy: dict) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return None
    name = re.sub(r"\[.*?\]", "", model.strip().lower()).strip()
    aliases = pget(policy, "model_tiers", "aliases", default={})
    if isinstance(aliases.get(name), str):
        name = aliases[name]
    for family in pget(policy, "model_tiers", "families", default={}):
        if family in name:
            return family
    return None


def model_tier(model_info: dict, policy: dict) -> int | None:
    family = model_family(model_info.get("model"), policy)
    if family is None:
        return None
    fam = pget(policy, "model_tiers", "families", family, default={})
    tier = as_int(fam.get("tier"), 0)
    if not 1 <= tier <= 4:
        return None
    effort = model_info.get("effort")
    if isinstance(effort, str):
        tier = as_int(pget(fam, "effort", default={}).get(effort), tier)
    if model_info.get("thinking"):
        tier = max(tier, as_int(fam.get("thinking_tier"), tier))
    return max(1, min(4, tier))


def recommendation(task_tier: int, policy: dict) -> dict:
    rec = pget(policy, "recommendations", str(task_tier), default={})
    model = as_str(rec.get("model"), {1: "haiku", 2: "sonnet", 3: "sonnet", 4: "opus"}[task_tier])
    return {"model": model, "command": f"/model {model}", "note": as_str(rec.get("note"))}


def decide(cls: dict, mtier: int, policy: dict) -> str:
    th = lambda key, default: pget(policy, "thresholds", key, default=default)  # noqa: E731
    up = lambda key, default: pget(policy, "underpowered", key, default=default)  # noqa: E731
    task = cls["task_tier"]
    delta = mtier - task
    if (up("enabled", False) and task - mtier >= up("min_delta", 2)
            and cls["confidence"] >= up("min_confidence", 2)
            and cls["complexity_hits"] >= up("min_complexity_hits", 2)):
        return "blocked_underpowered"
    if (delta >= th("block_min_delta", 2) and cls["confidence"] >= th("block_min_confidence", 2)
            and cls["trivial_hits"] >= th("block_min_trivial_hits", 2) and not cls["signals"]["learned"]):
        return "blocked_overkill"
    if cls["words"] < th("abstain_below_words", 8) and cls["trivial_hits"] == 0:
        return "abstain"
    if delta >= th("advisory_min_delta", 2) and cls["confidence"] >= th("advisory_min_confidence", 0):
        return "advisory"
    return "pass"


# --------------------------------------------------------- model detection

SET_MODEL_RX = re.compile(r"Set model to\s+(?:\x1b\[[\d;]*m)*[`*]*([^`*<\n\x1b]+?)[`*]*(?:\x1b\[[\d;]*m)*"
                          r"(?=\s+and\s|\s*\(|\s*<|\s*$)")


def model_from_value(value) -> str | None:
    if isinstance(value, dict):
        value = value.get("id") or value.get("name") or value.get("display_name")
    return value.strip() if isinstance(value, str) and value.strip() else None


def effort_from_value(value) -> str | None:
    if isinstance(value, dict):
        value = value.get("level")
    if isinstance(value, str) and value.strip().lower() in EFFORT_LEVELS:
        return value.strip().lower()
    return None


def _text_blocks(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    out = []
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            out.append(block["text"])
    return out


def scan_transcript(path) -> dict:
    """Latest model seen in the transcript tail (assistant metadata or a /model
    switch) and whether any assistant turn exists. Never raises."""
    result = {"model": None, "assistant_turns": 0}
    if not isinstance(path, str) or not path:
        return result
    try:
        with open(os.path.expanduser(path), "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TRANSCRIPT_TAIL_BYTES))
            chunk = f.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()
        if size > TRANSCRIPT_TAIL_BYTES and lines:
            lines = lines[1:]
    except OSError:
        return result
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("isSidechain") is True:
            continue
        message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        if entry.get("type") == "assistant":
            result["assistant_turns"] += 1
            model = model_from_value(message.get("model"))
            if model and not model.startswith("<"):
                result["model"] = model
        elif entry.get("type") in ("user", "system"):
            texts = _text_blocks(message.get("content")) + _text_blocks(entry.get("content"))
            for text in texts:
                if "<local-command-stdout>" not in text and entry.get("type") != "system":
                    continue
                for match in SET_MODEL_RX.finditer(text):
                    result["model"] = match.group(1).strip()
    return result


def settings_files(project_dir: str | None) -> list[str]:
    override = os.environ.get("TOKEN_EFFICIENCY_SETTINGS")
    if override is not None:
        return [p for p in override.split(os.pathsep) if p]
    files = []
    if project_dir:
        files += [os.path.join(project_dir, ".claude", "settings.local.json"),
                  os.path.join(project_dir, ".claude", "settings.json")]
    files.append(os.path.join(os.path.expanduser("~"), ".claude", "settings.json"))
    return files


def detect_model(payload: dict, session: dict, transcript: dict) -> dict:
    """Fallback chain: payload -> transcript -> SessionStart/PostModelSwitch cache
    -> ANTHROPIC_MODEL -> settings.json. Same idea for effort and thinking."""
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR") or as_str(payload.get("cwd")) or None
    settings = [read_json(p) for p in settings_files(project_dir)]

    model, source = model_from_value(payload.get("model")), "payload"
    if not model:
        model, source = transcript.get("model"), "transcript"
    if not model:
        model, source = model_from_value(session.get("cached_model")), "session_cache"
    if not model:
        model, source = model_from_value(os.environ.get("ANTHROPIC_MODEL")), "env"
    if not model:
        for s in settings:
            if model_from_value(s.get("model")):
                model, source = model_from_value(s.get("model")), "settings"
                break
    if not model:
        source = "none"

    effort, effort_source = effort_from_value(payload.get("effort")), "payload"
    for var in ("CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_EFFORT"):
        if not effort:
            effort, effort_source = effort_from_value(os.environ.get(var)), var
    if not effort:
        for s in settings:
            effort = effort_from_value(s.get("effortLevel"))
            if effort:
                effort_source = "settings"
                break
    if not effort:
        effort_source = "none"

    thinking = payload.get("thinking") is True
    if not thinking:
        try:
            thinking = int(os.environ.get("MAX_THINKING_TOKENS", "0")) > 0
        except ValueError:
            thinking = False
    if not thinking:
        thinking = any(s.get("alwaysThinkingEnabled") is True for s in settings)
    return {"model": model, "source": source, "effort": effort,
            "effort_source": effort_source, "thinking": thinking}


# ---------------------------------------------------------------- messages

def block_message(verdict: str, cls: dict, model_info: dict, mtier: int, policy: dict) -> str:
    rec = recommendation(cls["task_tier"], policy)
    evidence = "; ".join(f"tier-{t} keywords: {', '.join(v)}" for t, v in sorted(cls["hits"].items()))
    floors = cls["signals"]["floors"]
    if floors:
        evidence += ("; " if evidence else "") + "structure: " + ", ".join(f"{k}>={v}" for k, v in floors.items())
    head = ("looks lighter than the active model" if verdict == "blocked_overkill"
            else "looks heavier than the active model")
    return "\n".join([
        f"Token-efficiency preflight: this task {head}.",
        f"  Estimated task tier {cls['task_tier']} (confidence {cls['confidence']}/3) vs "
        f"{model_info['model']} at model tier {mtier}.",
        f"  Evidence: {evidence or 'none'} ({cls['words']} words).",
        f"  Recommended: {rec['command']}" + (f"  ({rec['note']})" if rec["note"] else "")
        + ", then resend the same prompt.",
        "  Keep the current model: resend the exact same prompt (it always passes) or add !keep.",
        f"  Turn the preflight off: {CLI_COMMAND} off",
    ])


def advisory_context(cls: dict, model_info: dict, mtier: int, policy: dict) -> str:
    rec = recommendation(cls["task_tier"], policy)
    return (
        f"[token-efficiency advisory] Preflight estimate: task tier {cls['task_tier']} "
        f"(confidence {cls['confidence']}/3) vs active model {model_info['model']} at tier {mtier}. "
        "Follow Flow A of the token-efficiency:preflight skill BEFORE starting: delegate a scope check to a "
        "subagent with model \"haiku\" (do not classify it yourself). Give it the user's request and the "
        "rubric (1 trivial question/listing/format/typo/rename, 2 localized edit/unit test/small script/"
        "short docs, 3 multi-file refactor/investigative debugging/integration/planning, 4 architecture/"
        "migration/root-cause/incident/system design); ask for one tier number and a one-line reason. "
        f"If it rates tier <= {cls['task_tier']}: tell the user in one line and suggest {rec['command']} "
        "(or the model for the subagent's tier), then wait until they switch or say proceed. "
        "If it rates higher: proceed silently. Either way close it with: "
        f"{CLI_COMMAND} resolve --tier <N> --reason \"<short reason>\"."
    )


def insisted_context(item: dict, policy: dict) -> str:
    rec = recommendation(as_int(item.get("task_tier"), 2), policy)
    return (
        f"[token-efficiency] The user re-sent a prompt the preflight flagged as task tier "
        f"{item.get('task_tier')} while keeping {item.get('model')} (tier {item.get('model_tier')}). "
        "Follow Flow B of the token-efficiency:preflight skill BEFORE doing the task: ask ONE short question, as a "
        "numbered list, why they kept this model: 1) hidden complexity, 2) maximum quality needed, "
        "3) a cheaper model failed before, 4) intentional model comparison, 5) accidental default. "
        "Record the answer: for a recurring domain pattern run "
        f"{CLI_COMMAND} learn --terms \"term1,term2\" --min-tier <N> --reason \"<why>\"; "
        f"otherwise {CLI_COMMAND} resolve --reason \"<choice>\". "
        f"If the answer is 5 (accidental default), suggest {rec['command']} and wait; "
        "otherwise do the task right after recording."
    )


def hook_output(context: str | None = None, block_reason: str | None = None) -> dict:
    if block_reason is not None:
        return {"decision": "block", "reason": block_reason}
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}


# ---------------------------------------------------------------- handlers

def handle_model_event(payload: dict) -> None:
    """SessionStart / PostModelSwitch: cache the model for this session."""
    sid = payload.get("session_id")
    model = None
    for key in ("model", "new_model", "to_model", "model_id"):
        model = model or model_from_value(payload.get(key))
    if not isinstance(sid, str) or not sid or not model:
        return
    with StateLock():
        state = load_state()
        session = state["sessions"].setdefault(sid, {})
        session["cached_model"] = model
        session["updated"] = now_iso()
        save_state(state)


def handle_prompt(payload: dict, policy: dict):
    prompt = payload.get("prompt")
    sid = payload.get("session_id")
    if not isinstance(prompt, str) or not isinstance(sid, str) or not sid:
        safe_event({"event": "malformed_payload"})
        return None
    if not policy:
        safe_event({"event": "policy_unavailable", "session_id": sid})
        return None

    with StateLock():
        state = load_state()
        session = state["sessions"].setdefault(sid, {})
        is_new = "first_seen" not in session
        session.setdefault("first_seen", now_iso())
        session["updated"] = now_iso()
        session["prompts"] = as_int(session.get("prompts")) + 1
        phash = prompt_hash(prompt)
        words = len(prompt.split())
        base = {"session_id": sid, "prompt_hash": phash, "words": words}
        evaluation = lambda key, default: pget(policy, "evaluation", key, default=default)  # noqa: E731

        if session.get("evaluated") is True and evaluation("first_prompt_only", True):
            save_state(state)
            return None
        last_block = session.get("last_block") if isinstance(session.get("last_block"), dict) else None

        if has_override(prompt, policy):
            session["evaluated"] = True
            session.pop("last_block", None)
            save_state(state)
            safe_event({**base, "event": "override"})
            return None

        transcript = scan_transcript(payload.get("transcript_path"))

        if last_block and last_block.get("prompt_hash") == phash:
            return handle_resubmission(state, session, last_block, payload, transcript, policy, base)

        if words < evaluation("min_words", 3):
            save_state(state)
            return None
        if is_new and transcript["assistant_turns"] > 0:
            # Hook installed mid-session or session resumed: not a first prompt.
            session["evaluated"] = True
            save_state(state)
            return None
        if session["prompts"] > evaluation("max_prompts_considered", 5):
            session["evaluated"] = True
            save_state(state)
            return None

        info = detect_model(payload, session, transcript)
        mtier = model_tier(info, policy)
        if mtier is None:
            session["evaluated"] = True
            save_state(state)
            safe_event({**base, "event": "model_unknown", "model": info["model"], "model_source": info["source"]})
            return None

        cls = classify(prompt, policy, load_learned())
        verdict = decide(cls, mtier, policy)
        record = {**base, "event": verdict, "model": info["model"], "model_source": info["source"],
                  "effort": info["effort"], "thinking": info["thinking"], "model_tier": mtier,
                  "task_tier": cls["task_tier"], "confidence": cls["confidence"],
                  "trivial_hits": cls["trivial_hits"], "complexity_hits": cls["complexity_hits"],
                  "hits": cls["hits"], "signals": cls["signals"]}
        output = None
        if verdict.startswith("blocked_"):
            session["last_block"] = {"prompt_hash": phash, "kind": verdict, "model": info["model"],
                                     "model_tier": mtier, "task_tier": cls["task_tier"], "ts": now_iso()}
            output = hook_output(block_reason=block_message(verdict, cls, info, mtier, policy))
        else:
            session["evaluated"] = True
            session.pop("last_block", None)
            if verdict == "advisory":
                state["advisory"] = {"session_id": sid, "prompt_hash": phash, "ts": now_iso(),
                                     "model": info["model"], "model_tier": mtier, "task_tier": cls["task_tier"]}
                output = hook_output(context=advisory_context(cls, info, mtier, policy))
        # Persist before emitting a block: if state cannot be saved, the
        # "resend passes" promise cannot be kept, so the exception fails open.
        save_state(state)
        try:
            write_json_atomic(data_path("verdict"), record)
        except Exception:
            pass
        safe_event(record)
        return output


def handle_resubmission(state, session, last_block, payload, transcript, policy, base):
    session["evaluated"] = True
    session.pop("last_block", None)
    info = detect_model(payload, session, transcript)
    mtier = model_tier(info, policy)
    task = as_int(last_block.get("task_tier"), 2)
    old_tier = as_int(last_block.get("model_tier"), mtier or 0)
    event = {**base, "kind": last_block.get("kind"), "model": info["model"], "model_tier": mtier,
             "previous_model": last_block.get("model"), "previous_model_tier": old_tier, "task_tier": task}
    if mtier is None:
        save_state(state)
        safe_event({**event, "event": "resubmit_model_unknown"})
        return None
    if abs(mtier - task) < abs(old_tier - task):
        save_state(state)
        safe_event({**event, "event": "complied"})
        return None
    output = None
    if last_block.get("kind") == "blocked_overkill":
        item = {"id": f"{base['session_id'][:8]}-{base['prompt_hash'][:6]}", "session_id": base["session_id"],
                "prompt_hash": base["prompt_hash"], "model": info["model"], "model_tier": mtier,
                "task_tier": task, "ts": now_iso()}
        state["pending"] = [p for p in state["pending"] if p.get("id") != item["id"]] + [item]
        output = hook_output(context=insisted_context(item, policy))
    save_state(state)
    safe_event({**event, "event": "insisted"})
    return output


def main() -> None:
    try:
        if is_disabled():
            return
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")  # not the locale codec
        try:
            payload = json.loads(raw) if raw.strip() else None
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            safe_event({"event": "malformed_payload"})
            return
        event_name = payload.get("hook_event_name")
        if event_name in ("SessionStart", "PostModelSwitch"):
            handle_model_event(payload)
            return
        if event_name not in (None, "UserPromptSubmit"):
            return
        output = handle_prompt(payload, load_policy())
        if output:
            sys.stdout.write(json.dumps(output))
    except Exception as exc:  # fail open, always
        safe_event({"event": "error", "error": type(exc).__name__})


if __name__ == "__main__":
    main()
    sys.exit(0)
