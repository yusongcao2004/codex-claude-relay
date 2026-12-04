#!/usr/bin/env python3
"""Entry point used by the plugin and by the current Codex tool call."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay.runner import (ReviewRequest, cancel_run, desktop_run, exit_code,
                          read_run, run_review, thread_identity)


def path_argument(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("A path must not be empty.")
    return Path(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-round Claude review, returned to the calling Codex task.")
    commands = parser.add_subparsers(dest="command", required=True)
    review = commands.add_parser("review", help="Run one real Claude review and return its complete result.")
    review.add_argument("--project", type=path_argument, required=True)
    review.add_argument("--handoff", type=path_argument, required=True)
    review.add_argument("--rounds", type=int, default=1, choices=[1])
    review.add_argument("--timeout", type=float, default=600)
    review.add_argument("--model")
    review.add_argument("--run-dir", type=path_argument)
    review.add_argument("--thread-id")
    review.add_argument("--claude-bin", default="claude", help="Explicit local CLI path; default resolves claude on PATH.")
    review.add_argument("--desktop", choices=["on", "off"], default="on", help="After the review, transfer its history to Claude Desktop (default: on).")
    review.add_argument("--desktop-timeout", type=float, default=45)
    for command in ("status", "result", "cancel", "desktop"):
        sub = commands.add_parser(command, help={
            "status": "Read review and desktop delivery status.",
            "result": "Read the saved review and its desktop delivery outcome.",
            "cancel": "Request cancellation of an active review or desktop transfer.",
            "desktop": "Transfer a saved Claude session to Desktop without another review.",
        }[command])
        sub.add_argument("--run-dir", type=path_argument, required=True)
        sub.add_argument("--thread-id")
        if command == "desktop":
            sub.add_argument("--desktop-timeout", type=float, default=45)
    args = parser.parse_args(argv)
    try:
        owner = thread_identity(args.thread_id)
        if args.command == "review":
            result = run_review(ReviewRequest(project=args.project, handoff=args.handoff, thread_id=owner,
                                run_dir=args.run_dir, rounds=args.rounds, timeout=args.timeout,
                                model=args.model, claude_bin=args.claude_bin,
                                desktop=args.desktop, desktop_timeout=args.desktop_timeout))
            code = exit_code(result)
        elif args.command == "cancel":
            result = cancel_run(args.run_dir, owner)
            code = 0
        elif args.command == "desktop":
            result = desktop_run(args.run_dir, owner, args.desktop_timeout)
            code = 3 if result.get("persistence_error") else (0 if result.get("desktop", {}).get("state") == "REQUESTED" else 4)
        else:
            result = read_run(args.run_dir, owner, final=args.command == "result")
            code = exit_code(result) if args.command == "result" else 0
        print(json.dumps(result, indent=2, allow_nan=False))
        return code
    except Exception as exc:
        print(json.dumps({"state": "FAILED", "error": str(exc),
                          "run_dir": str(args.run_dir) if args.run_dir is not None else None,
                          "project": str(args.project) if hasattr(args, "project") else None,
                          "thread_id": args.thread_id}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
