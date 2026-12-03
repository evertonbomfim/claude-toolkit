#!/usr/bin/env bash
# Smoke tests for the token-efficiency preflight. Runs in an isolated temporary
# TOKEN_EFFICIENCY_HOME and never touches ~/.claude/token-efficiency.
#   preflight test
set -u

# Native path of a directory: Git Bash on Windows needs C:/... paths for
# Python and for environment variables; elsewhere plain pwd.
native_dir() { (cd "$1" && { pwd -W 2>/dev/null || pwd; }); }

HERE="$(native_dir "$(dirname "${BASH_SOURCE[0]}")")"
HOOK="$HERE/model-preflight.py"
CLI="$HERE/preflight.py"
POLICY="$HERE/../policy.json"
LAUNCHER="$HERE/../../../hooks/run-hook.sh"

# A Python that really runs (on Windows `python3` may be the Store stub).
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in python3 python py; do
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 9))' </dev/null >/dev/null 2>&1; then
      PY="$candidate"; break
    fi
  done
fi
[ -n "$PY" ] || { echo "smoke-test: no Python 3.9+ found" >&2; exit 1; }

T="$(native_dir "$(mktemp -d "${TMPDIR:-/tmp}/te-smoke.XXXXXX")")"
trap 'rm -rf "$T"' EXIT
export TOKEN_EFFICIENCY_HOME="$T/home"
export TOKEN_EFFICIENCY_POLICY="$POLICY"
export TOKEN_EFFICIENCY_SETTINGS="$T/no-settings.json"   # ignore real settings.json files
unset TOKEN_EFFICIENCY_OFF ANTHROPIC_MODEL CLAUDE_EFFORT CLAUDE_CODE_EFFORT_LEVEL MAX_THINKING_TOKENS CLAUDE_PROJECT_DIR

PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); printf '  ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; [ -n "${2:-}" ] && printf '       %s\n' "$2"; }
section() { printf '\n%s\n' "$1"; }

# payload SESSION PROMPT [MODEL] [TRANSCRIPT]
payload() {
  "$PY" - "$@" <<'EOF'
import json, sys
a = sys.argv[1:] + [""] * 4
p = {"hook_event_name": "UserPromptSubmit", "session_id": a[0], "prompt": a[1], "cwd": "/tmp"}
if a[2]: p["model"] = a[2]
if a[3]: p["transcript_path"] = a[3]
print(json.dumps(p))
EOF
}

# hook STDIN -> sets OUT and RC
hook() { OUT="$(printf '%s' "$1" | "$PY" "$HOOK" 2>"$T/stderr")"; RC=$?; }
expect_rc0() { [ "$RC" -eq 0 ] && [ ! -s "$T/stderr" ] || bad "$1: exit $RC / stderr" "$(cat "$T/stderr")"; }
expect_block() { expect_rc0 "$1"; case "$OUT" in *'"decision": "block"'*) ok "$1";; *) bad "$1" "got: ${OUT:-<empty>}";; esac; }
expect_empty() { expect_rc0 "$1"; [ -z "$OUT" ] && ok "$1" || bad "$1" "got: $OUT"; }
expect_context() { expect_rc0 "$1"; case "$OUT" in *additionalContext*"$2"*) ok "$1";; *) bad "$1" "got: ${OUT:-<empty>}";; esac; }
last_event() { tail -n 1 "$TOKEN_EFFICIENCY_HOME/events.jsonl" 2>/dev/null | "$PY" -c 'import json,sys; print(json.loads(sys.stdin.read() or "{}").get("event",""))'; }
expect_event() { local e; e="$(last_event)"; [ "$e" = "$2" ] && ok "$1" || bad "$1" "last event: ${e:-<none>}"; }

TRIVIAL="Quick question: what is the difference between let and const in JavaScript?"
TRIVIAL2="List all the files in this folder and sort them by size"

section "Overkill block"
hook "$(payload s1 "$TRIVIAL" opus)";                     expect_block "trivial prompt on opus is blocked"
case "$OUT" in *"/model haiku"*"!keep"*) ok "block message has /model and !keep";; *) bad "block message content";; esac
expect_event "blocked_overkill event logged" blocked_overkill
hook "$(payload s1b "$TRIVIAL" haiku)";                   expect_empty "same prompt on haiku passes"

OUT="$(payload s0 "$TRIVIAL" opus | sh "$LAUNCHER" 2>"$T/stderr")"
case "$OUT" in *'"decision": "block"'*) ok "hook launcher (run-hook.sh) finds Python and blocks";; *) bad "hook launcher" "${OUT:-<empty>} $(cat "$T/stderr")";; esac

section "Switch compliance (model read from transcript /model line)"
TR="$T/s1.jsonl"
printf '%s\n' '{"type":"user","message":{"role":"user","content":"<command-name>/model</command-name>\n<local-command-stdout>Set model to `claude-haiku-5-5`</local-command-stdout>"}}' > "$TR"
hook "$(payload s1 "$TRIVIAL" "" "$TR")";                 expect_empty "resubmission after switching passes"
expect_event "complied recorded" complied

section "Insistence + justification"
hook "$(payload s2 "$TRIVIAL2" opus)";                    expect_block "second session blocked"
hook "$(payload s2 "$TRIVIAL2" opus)";                    expect_context "same prompt + same model passes with Flow B context" "Flow B"
expect_event "insisted recorded" insisted
"$PY" "$CLI" status | grep -q "pending justifications: 1" && ok "status shows 1 pending" || bad "status pending"
"$PY" "$CLI" pending | grep -q "Flow B" && ok "preflight fallback reports pending" || bad "preflight fallback"
"$PY" "$CLI" resolve --reason "Maximum quality needed" >/dev/null && expect_event "resolve -> justified" justified
"$PY" "$CLI" status | grep -q "pending justifications: 0" && ok "pending cleared" || bad "pending not cleared"

section "Follow-up prompts in the same session"
hook "$(payload s2 "Format this JSON and indent it with two spaces" opus)"; expect_empty "follow-up prompt is not evaluated"

section "Advisory vs short-prompt abstention"
hook "$(payload s3 "Fix the typo in the README heading for the install section please" opus)"
expect_context "weak evidence + delta>=2 emits advisory" "Flow A"
expect_event "advisory logged" advisory
"$PY" "$CLI" resolve --tier 3 --reason "haiku rated tier 3" >/dev/null && expect_event "resolve -> resolved" resolved
hook "$(payload s4 "Update the footer copy" opus)";       expect_empty "short prompt without trivial keywords abstains"
expect_event "abstain logged" abstain
hook "$(payload s5 "hi there" opus)";                     expect_empty "prompt under 3 words skipped"
hook "$(payload s5 "$TRIVIAL" opus)";                     expect_block "next prompt after a skipped one is evaluated"

section "Underpowered block (opt-in)"
HEAVY="Plan the architecture for migrating our monolith to microservices with zero downtime"
hook "$(payload s6 "$HEAVY" haiku)";                      expect_empty "disabled by default: heavy task on haiku passes"
"$PY" -c 'import json,sys; p=json.load(open(sys.argv[1])); p["underpowered"]["enabled"]=True; json.dump(p,open(sys.argv[2],"w"))' "$POLICY" "$T/up.json"
OUT="$(payload s7 "$HEAVY" haiku | TOKEN_EFFICIENCY_POLICY="$T/up.json" "$PY" "$HOOK")"; RC=$?
case "$OUT" in *'"decision": "block"'*) ok "enabled: heavy task on haiku blocked";; *) bad "underpowered block" "$OUT";; esac
expect_event "blocked_underpowered logged" blocked_underpowered

section "Override and kill switch"
hook "$(payload s8 "$TRIVIAL !keep" opus)";               expect_empty "!keep passes"
expect_event "override logged" override
hook "$(payload s8b "$TRIVIAL --keep-model" opus)";       expect_empty "--keep-model passes"
"$PY" "$CLI" off >/dev/null
hook "$(payload s9 "$TRIVIAL" opus)";                     expect_empty "OFF file disables the hook"
"$PY" "$CLI" status | grep -q "enabled:   no" && ok "status reports disabled" || bad "status disabled"
"$PY" "$CLI" on >/dev/null
OUT="$(payload s9 "$TRIVIAL" opus | TOKEN_EFFICIENCY_OFF=1 "$PY" "$HOOK")"; [ -z "$OUT" ] && ok "TOKEN_EFFICIENCY_OFF=1 disables" || bad "env kill switch"
hook "$(payload s9 "$TRIVIAL" opus)";                     expect_block "back on after \`on\`"

section "Learn / forget"
"$PY" "$CLI" learn --terms "let,const" --min-tier 4 --reason "language semantics deep dives" >/dev/null
"$PY" "$CLI" check --prompt "$TRIVIAL" --model opus | grep -q "verdict:     pass" && ok "learned pattern raises tier (no block)" || bad "learned pattern"
"$PY" "$CLI" learn --terms "const,let" --min-tier 3 --reason "updated" >/dev/null
[ "$("$PY" -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["patterns"]))' "$TOKEN_EFFICIENCY_HOME/learned.json")" = 1 ] && ok "same term set updates, not duplicates" || bad "learn dedupe"
"$PY" "$CLI" forget --index 0 >/dev/null
"$PY" "$CLI" check --prompt "$TRIVIAL" --model opus | grep -q "verdict:     blocked_overkill" && ok "forget restores block" || bad "forget"
"$PY" "$CLI" forget --index 5 >/dev/null 2>&1 && bad "forget bad index should fail" || ok "forget rejects bad index"

section "Model detection chain"
hook "$(payload s10 "$TRIVIAL")";                         expect_empty "no model anywhere fails open"
expect_event "model_unknown diagnostic logged" model_unknown
OUT="$(payload s11 "$TRIVIAL" | ANTHROPIC_MODEL=claude-opus-5-5 "$PY" "$HOOK")"; case "$OUT" in *block*) ok "ANTHROPIC_MODEL fallback";; *) bad "env model fallback";; esac
printf '{"model":"opus[1m]","effortLevel":"medium"}' > "$T/settings.json"
OUT="$(payload s12 "$TRIVIAL" | TOKEN_EFFICIENCY_SETTINGS="$T/settings.json" "$PY" "$HOOK")"; case "$OUT" in *block*) ok "settings.json fallback (opus[1m])";; *) bad "settings fallback";; esac
printf '%s' '{"hook_event_name":"SessionStart","session_id":"s13","source":"startup","model":"claude-opus-5-5"}' | "$PY" "$HOOK"
hook "$(payload s13 "$TRIVIAL")";                         expect_block "SessionStart model cache fallback"
printf '%s\n' '{"type":"assistant","message":{"model":"claude-opus-5-5","content":[]}}' > "$T/mid.jsonl"
hook "$(payload s14 "$TRIVIAL" opus "$T/mid.jsonl")";     expect_empty "unknown session with prior assistant turns is not evaluated"

section "Malformed payloads and fail-open"
hook "not json";                                          expect_empty "non-JSON stdin"
hook "";                                                  expect_empty "empty stdin"
hook '[1,2,3]';                                           expect_empty "JSON array stdin"
hook '{"session_id":"x","prompt":123}';                   expect_empty "non-string prompt"
hook '{"session_id":["x"],"prompt":"what is a list quick question here"}'; expect_empty "non-string session_id"
hook '{"session_id":"m1","prompt":"what is a list quick question here","model":{"id":42},"transcript_path":7,"effort":[1]}'
expect_empty "garbage model/transcript/effort types fail open"
OUT="$(payload s15 "$TRIVIAL" opus | TOKEN_EFFICIENCY_POLICY="$T/missing.json" "$PY" "$HOOK")"; RC=$?
[ "$RC" = 0 ] && [ -z "$OUT" ] && ok "missing policy fails open" || bad "missing policy"
echo '{broken' > "$T/bad-policy.json"
OUT="$(payload s15 "$TRIVIAL" opus | TOKEN_EFFICIENCY_POLICY="$T/bad-policy.json" "$PY" "$HOOK")"; RC=$?
[ "$RC" = 0 ] && [ -z "$OUT" ] && ok "corrupted policy fails open" || bad "corrupted policy"
echo '{"keyword_groups": [], "thresholds": "x", "model_tiers": {"families": {"opus": {"tier": "4"}}}}' > "$T/weird-policy.json"
OUT="$(payload s15 "$TRIVIAL" opus | TOKEN_EFFICIENCY_POLICY="$T/weird-policy.json" "$PY" "$HOOK")"; RC=$?
[ "$RC" = 0 ] && [ -z "$OUT" ] && ok "wrong-typed policy fails open" || bad "wrong-typed policy" "$OUT"
touch "$T/not-a-dir"
OUT="$(payload s16 "$TRIVIAL" opus | TOKEN_EFFICIENCY_HOME="$T/not-a-dir/home" "$PY" "$HOOK" 2>&1)"; RC=$?
[ "$RC" = 0 ] && [ -z "$OUT" ] && ok "unwritable home: no block (resend promise cannot be kept)" || bad "unwritable home" "$OUT"

section "Corrupted state files"
echo '{not json' > "$TOKEN_EFFICIENCY_HOME/state.json"
echo '[1,2]' > "$TOKEN_EFFICIENCY_HOME/learned.json"
echo 'garbage line' >> "$TOKEN_EFFICIENCY_HOME/events.jsonl"
echo '"string"' > "$TOKEN_EFFICIENCY_HOME/last-verdict.json"
hook "$(payload s17 "$TRIVIAL" opus)";                    expect_block "corrupted state/learned/events still work"
echo '{"sessions":{"s18":"oops","s19":{"last_block":"x","prompts":"9"}},"pending":{"a":1},"advisory":[1]}' > "$TOKEN_EFFICIENCY_HOME/state.json"
echo '{"patterns":[{"terms":"x","min_tier":4},{"terms":["ok"],"min_tier":9},7]}' > "$TOKEN_EFFICIENCY_HOME/learned.json"
hook "$(payload s19 "$TRIVIAL" opus)";                    expect_block "wrong-typed state fields are discarded"
"$PY" "$CLI" status >/dev/null 2>&1 && ok "status survives corrupted files" || bad "status crashed"
"$PY" "$CLI" stats --days 1 >/dev/null 2>&1 && ok "stats survives corrupted files" || bad "stats crashed"

section "Bounded state and privacy"
"$PY" - "$HOOK" <<'EOF' && ok "state pruned to 200 sessions / 20 pending" || bad "state pruning"
import importlib.util, sys
spec = importlib.util.spec_from_file_location("mp", sys.argv[1]); mp = importlib.util.module_from_spec(spec); spec.loader.exec_module(mp)
state = {"sessions": {f"x{i}": {"updated": f"2026-01-01T00:00:{i % 60:02d}Z"} for i in range(250)},
         "pending": [{"id": i} for i in range(30)], "advisory": None}
mp.save_state(state)
s = mp.load_state()
assert len(s["sessions"]) == 200 and len(s["pending"]) == 20 and s["pending"][-1]["id"] == 29
EOF
if grep -rqF "difference between let and const" "$TOKEN_EFFICIENCY_HOME"; then bad "raw prompt text found on disk"; else ok "no raw prompt text persisted"; fi
grep -q '"prompt_hash"' "$TOKEN_EFFICIENCY_HOME/events.jsonl" && ok "events carry prompt_hash" || bad "prompt_hash missing"

section "Savings estimate"
# s1 was blocked on opus, then complied on haiku; s2 insisted and stayed on opus.
# Haiku reply: 50k input + 10k output. Haiku: 50k*0.10 + 10k*0.50 = $0.01; Opus: 50k*4 + 10k*20 = $0.40.
export CLAUDE_CONFIG_DIR="$T/claude"
mkdir -p "$CLAUDE_CONFIG_DIR/projects/proj"
cat > "$CLAUDE_CONFIG_DIR/projects/proj/s1.jsonl" <<'JSONL'
{"type":"assistant","message":{"id":"m1","model":"claude-haiku-5-5","usage":{"input_tokens":50000,"output_tokens":3000}}}
{"type":"assistant","message":{"id":"m1","model":"claude-haiku-5-5","usage":{"input_tokens":50000,"output_tokens":10000}}}
{"type":"assistant","message":{"id":"m2","model":"claude-opus-5-5","usage":{"input_tokens":1000,"output_tokens":1000}}}
{"type":"assistant","isSidechain":true,"message":{"id":"m3","model":"claude-haiku-5-5","usage":{"input_tokens":9999999,"output_tokens":0}}}
JSONL
printf '%s\n' '{"type":"assistant","message":{"id":"x1","model":"claude-opus-5-5","usage":{"input_tokens":1000,"output_tokens":500}}}' > "$CLAUDE_CONFIG_DIR/projects/proj/s2.jsonl"
SAV="$("$PY" "$CLI" savings --json 2>&1)"
check_sav() { printf '%s' "$SAV" | "$PY" -c "import json,sys; r=json.load(sys.stdin); sys.exit(0 if ($1) else 1)"; }
check_sav 'abs(r["estimated_saving"] - 0.39) < 1e-9' && ok "saving = Opus price - Haiku price for the same tokens (\$0.39)" || bad "savings amount" "$SAV"
check_sav 'r["moved_sessions"] == 1 and r["cheaper_replies"] == 1' && ok "one message counted once (last line wins, sidechain ignored)" || bad "savings dedupe" "$SAV"
check_sav 'r["stayed_sessions"] >= 1 and r["insisted"] >= 1' && ok "insisted session counted as stayed, no saving" || bad "savings stayed" "$SAV"
"$PY" "$CLI" savings | grep -q "Estimated saving:" && ok "savings text report" || bad "savings text report"
"$PY" - "$HERE/savings.py" "$POLICY" <<'EOF2' && ok "Haiku long-context prices above 100k prompt tokens" || bad "long-context pricing"
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("s", sys.argv[1]); s = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
row = json.load(open(sys.argv[2], encoding="utf-8"))["pricing"]["models"]["claude-haiku-5-5"]
assert abs(s.usage_cost({"input_tokens": 100000, "output_tokens": 0}, row) - 0.01) < 1e-12
assert abs(s.usage_cost({"input_tokens": 200000, "output_tokens": 0}, row) - 0.10) < 1e-12
EOF2
unset CLAUDE_CONFIG_DIR

section "CLI and backtest"
"$PY" "$CLI" stats --days 30 | grep -q "Compliance on resubmission" && ok "stats reports compliance" || bad "stats"
"$PY" "$CLI" backtest --no-learned | grep -q "false blocks 0" && ok "backtest: no false blocks on samples" || bad "backtest"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
