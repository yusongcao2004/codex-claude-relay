#!/usr/bin/env python3
"""Local protocol fixture. It never imports, invokes, or connects to Claude."""
import json
import os
from pathlib import Path
import sys
import time
import uuid


def emit(value):
    print(json.dumps(value), flush=True)


def main():
    args = sys.argv[1:]
    scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "pass")
    with Path(os.environ["FAKE_CLAUDE_CALLS"]).open("a", encoding="utf-8") as log:
        log.write(json.dumps({"args": args, "cwd": os.getcwd()}) + "\n")
    if args == ["auth", "status"]:
        if scenario == "unreadable_auth":
            sys.stdout.buffer.write(bytes([255]))
            return 0
        emit({"loggedIn": scenario != "auth_denied", "authMethod": ".".join(("claude", "ai")),
              "apiProvider": "firstParty", "subscriptionType": "fixture-only"})
        return 0 if scenario != "auth_denied" else 1
    if args == ["--version"]:
        print("0.0.0 (local test fixture)")
        return 0
    if args == ["--help"]:
        supported = ["-p", "--print", "--output-format", "--verbose", "--safe-mode",
                     "--json-schema", "--session-id", "--tools", "--allowedTools",
                     "--permission-mode", "dontAsk", "--no-chrome", "--prompt-suggestions", "--model"]
        missing = os.environ.get("FAKE_CLAUDE_MISSING_FLAG")
        print(" ".join(option for option in supported if option != missing))
        if missing:
            print(missing + "-other")
        return 0
    if "-p" not in args:
        print("Unsupported fixture invocation", file=sys.stderr)
        return 91
    prompt = sys.stdin.read()
    if not prompt:
        return 92
    session = args[args.index("--session-id") + 1]
    emit({"type": "system", "subtype": "init", "session_id": session, "model": "fixture-model"})
    if scenario == "hang":
        print("fixture waiting", file=sys.stderr, flush=True)
        parent = os.getppid()
        deadline = time.monotonic() + float(os.environ.get("FAKE_CLAUDE_LIFETIME_SECONDS", "60"))
        while True:
            if time.monotonic() >= deadline:
                return 93
            if os.environ.get("FAKE_CLAUDE_EXIT_ON_PARENT_CHANGE") == "1" and os.getppid() != parent:
                return 94
            time.sleep(0.1)
    if scenario == "bad_json":
        print('{"type": "result", BROKEN', flush=True)
        return 0
    if scenario == "exit_error":
        print("fixture model transport failed", file=sys.stderr)
        return 9
    verdict = {"needs_changes": "NEEDS_CHANGES", "incomplete": "INCOMPLETE"}.get(scenario, "PASS")
    findings = []
    if verdict == "NEEDS_CHANGES" or scenario == "contradictory_pass":
        findings = [{"severity": "P1", "file": "app.py", "line": 1,
                     "issue": "Fixture found a reproducible defect.", "recommendation": "Fix before acceptance."}]
    review = {"verdict": verdict, "summary": "Keep the reviewer’s original findings.", "findings": findings,
              "checks": [{"name": "Fixture source check", "status": "NOT_RUN" if verdict == "INCOMPLETE" else "PASS",
                          "evidence": "This is a simulated review; no model was called."}]}
    result = {"type": "result", "subtype": "success", "is_error": False,
              "session_id": session, "structured_output": review, "usage": {"input_tokens": 1}, "total_cost_usd": 0}
    if scenario == "model_error":
        result.update(subtype="error_during_execution", is_error=True)
    elif scenario == "wrong_session":
        result["session_id"] = str(uuid.uuid4())
    elif scenario == "ambiguous_result":
        print(json.dumps(result).replace('"verdict":', '"verdict": "INCOMPLETE", "verdict":'))
        return 0
    elif scenario == "invalid_usage":
        result["usage"]["input_tokens"] = float("nan")
    elif scenario == "invalid_unicode":
        review["summary"] = chr(0xd800)
        print(json.dumps(result))
        return 0
    elif scenario == "stderr_burst":
        sys.stderr.write("x" * 8192)
    emit(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
