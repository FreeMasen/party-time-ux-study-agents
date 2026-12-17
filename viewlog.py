#!/usr/bin/env python3
"""Shows a run's log.jsonl as a readable terminal log.

    ./viewlog.py runs/20271217-0930            # a run directory (or its log.jsonl)
    ./viewlog.py runs/latest -f                # keep following a live run
    ./viewlog.py runs/x --sort                 # in simulated-time order (finished runs)
    ./viewlog.py runs/x --only text,group_text # just the conversations
    ./viewlog.py runs/x --who rosa,maya        # just these people
    ./viewlog.py runs/x --pages                # include every page view

Each line: simulated time, who, kind, and what happened. Turns are logged
when they finish, so a turn's summary comes after its actions, and people
acting in the same hour interleave; --sort orders a finished run by time.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

# These tool calls are also logged as their own events (text, email, cli).
DUPLICATED_TOOLS = {"text", "send_email", "party_admin"}


def describe(r: dict) -> str:
    kind, get = r.get("kind"), r.get
    if kind == "turn":
        last = (r.get("messages") or [{}])[-1]
        return "wakes: " + "; ".join(r.get("reasons", [])) + " | " + (last.get("content") or "")[:160]
    if kind == "turn_failed":
        return "wakes: " + "; ".join(r.get("reasons", [])) + " | FAILED: " + str(r.get("error"))[:160]
    if kind == "tool":
        result = (r.get("result") or "").splitlines() or [""]
        return f"{r['tool']}{json.dumps(r.get('args'), ensure_ascii=False)[:120]} -> {result[0][:90]}"
    if kind in ("text", "group_text"):
        return f"-> {get('to') or 'group'}: {r.get('body', '')}"
    if kind == "email":
        return f"-> {r.get('to')}: {r.get('subject')}"
    if kind == "app_email":
        return f"party-time -> {r.get('to')}: {r.get('subject')}"
    if kind == "cli":
        return f"$ party-admin {r.get('command')}"
    if kind == "page":
        return f"[{r.get('status')}] {r.get('head', '')}" + (f" (submitted {r['submitted']})" if r.get("submitted") else "")
    rest = {k: v for k, v in r.items() if k not in ("kind", "at", "who")}
    return json.dumps(rest, ensure_ascii=False)[:200]


def line(r: dict) -> str:
    at = (r.get("at") or "")[5:16].replace("T", " ")
    who = r.get("who") or r.get("sender") or ""
    return f"{at:11} {who:7} {r.get('kind', ''):10} {describe(r)}".replace("\n", " ")


def records(path: Path, follow: bool):
    with open(path) as f:
        while True:
            text = f.readline()
            if text:
                if text.endswith("\n"):
                    try:
                        yield json.loads(text)
                    except json.JSONDecodeError:
                        sys.exit(f"{path} isn't a run's event log; give the run directory (runs/<name>) or its log.jsonl")
                else:  # a line still being written
                    f.seek(f.tell() - len(text))
                    time.sleep(0.2)
            elif follow:
                time.sleep(0.5)
            else:
                return


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path, help="a run directory or its log.jsonl")
    ap.add_argument("-f", "--follow", action="store_true", help="keep reading as the run writes")
    ap.add_argument("--sort", action="store_true", help="order by simulated time (finished runs)")
    ap.add_argument("--only", help="comma-separated kinds, e.g. text,group_text,turn")
    ap.add_argument("--who", help="comma-separated people, e.g. rosa,maya")
    ap.add_argument("--pages", action="store_true", help="include page views")
    args = ap.parse_args()

    path = args.run / "log.jsonl" if args.run.is_dir() else args.run
    # runs/<name>.log is the run's progress output; its events are in
    # runs/<name>/log.jsonl.
    if path.suffix == ".log" and (path.with_suffix("") / "log.jsonl").exists():
        path = path.with_suffix("") / "log.jsonl"
    if not path.exists():
        sys.exit(f"no log at {path}")
    only = set(args.only.split(",")) if args.only else None
    who = set(args.who.split(",")) if args.who else None

    def wanted(r: dict) -> bool:
        kind = r.get("kind")
        if only:
            return kind in only and (not who or (r.get("who") or r.get("sender")) in who)
        if kind == "page" and not args.pages:
            return False
        if kind == "tool" and r.get("tool") in DUPLICATED_TOOLS:
            return False
        return not who or (r.get("who") or r.get("sender")) in who

    try:
        rows = (r for r in records(path, args.follow and not args.sort) if wanted(r))
        if args.sort:
            rows = sorted(rows, key=lambda r: r.get("at") or "")
        for r in rows:
            print(line(r), flush=True)
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:
        # The reader (head, less) went away; don't complain while exiting.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


if __name__ == "__main__":
    main()
