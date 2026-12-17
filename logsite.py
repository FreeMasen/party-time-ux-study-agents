#!/usr/bin/env python3
"""A little website for reading a run: everyone's texts as a phone, their
email as an old computer, and their turns as a handwritten journal.

    ./logsite.py runs/year-1              # http://127.0.0.1:8765
    ./logsite.py runs/year-1 --port 9000

It follows log.jsonl as the run writes it, so you can leave it open during a
run. It only listens on localhost; from another machine, tunnel to it:

    ssh -L 8765:localhost:8765 rfm@<server>
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from email.utils import parseaddr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from ptagents.personas import PERSONAS, VOICES  # noqa: E402

BY_FIRST = {p.first.lower(): p.key for p in PERSONAS}


def person(addr: str) -> str:
    """maya@example.test -> maya; anything else stays an address."""
    name, email = parseaddr(addr)
    local = (email or name).split("@")[0].strip().lower()
    return BY_FIRST.get(local, email or addr.strip())


def path_of(page: str) -> str:
    """'[200] /events/3 — Title' -> '/events/3'."""
    first = (page or "").splitlines()[0] if page else ""
    parts = first.split()
    return parts[1] if len(parts) > 1 and parts[0].startswith("[") else first[:60]


def action(name: str, args: dict, result: str) -> dict:
    """One tool call, as a line in a journal."""
    a = args or {}
    if name == "text":
        to = str(a.get("to", ""))
        where = "the group chat" if to.lower() in ("group", "group chat", "everyone") else to
        return {"icon": "💬", "text": f"texted {where}", "quote": str(a.get("message", ""))}
    if name == "read_texts":
        return {"icon": "👀", "text": f"scrolled back through texts with {a.get('with', '?')}"}
    if name == "send_email":
        return {"icon": "✉️", "text": f"emailed {a.get('to', '?')}", "quote": str(a.get("subject", ""))}
    if name == "check_email":
        return {"icon": "📥", "text": "checked email"}
    if name == "open_url":
        return {"icon": "🌐", "text": f"opened {path_of(result)}"}
    if name == "click_link":
        return {"icon": "👆", "text": f"tapped link {a.get('link', '?')} → {path_of(result)}"}
    if name == "submit_form":
        fields = a.get("fields") or {}
        short = ", ".join(f"{k}={str(v)[:40]}" for k, v in fields.items()) if isinstance(fields, dict) else ""
        return {"icon": "📝", "text": f"filled in a form → {path_of(result)}", "quote": short}
    if name == "subscribe":
        return {"icon": "📅", "text": f"subscribed to the {a.get('kind', '')}".strip()}
    if name == "remind_me":
        return {"icon": "⏰", "text": f"reminder for {a.get('date', '?')}", "quote": str(a.get("note", ""))}
    if name == "note_to_self":
        return {"icon": "📌", "note": str(a.get("note", ""))}
    if name == "go_to_party":
        return {"icon": "🎉", "text": f"headed out to {a.get('party', 'a party')}", "quote": result[:200]}
    if name == "party_admin":
        return {"icon": "⌨️", "text": "ran", "code": str(a.get("command", ""))}
    return {"icon": "·", "text": name}


class Run:
    """Everything the site shows, built up as log.jsonl grows."""

    def __init__(self, log: Path):
        self.log = log
        self.offset = 0
        self.lock = threading.Lock()
        self.texts: list[dict] = []
        self.emails: list[dict] = []
        self.journal: dict[str, list[dict]] = {p.key: [] for p in PERSONAS}
        self.parties: list[dict] = []
        self.latest = ""
        self.counts: dict[str, int] = {}

    def refresh(self):
        with self.lock:
            with open(self.log, "rb") as f:
                f.seek(self.offset)
                chunk = f.read()
            end = chunk.rfind(b"\n") + 1  # leave a half-written line for next time
            self.offset += end
            for line in chunk[:end].splitlines():
                try:
                    self.add(json.loads(line))
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue

    def add(self, r: dict):
        kind = r["kind"]
        self.counts[kind] = self.counts.get(kind, 0) + 1
        at = r.get("at") or self.latest  # app emails aren't stamped; they go out "now"
        if at > self.latest:
            self.latest = at
        if kind == "text":
            self.texts.append({"at": at, "from": r["sender"], "to": r["to"], "body": r["body"]})
        elif kind == "group_text":
            self.texts.append({"at": at, "from": r["sender"], "to": "group", "body": r["body"]})
        elif kind in ("email", "app_email"):
            for addr in str(r["to"]).split(","):
                if addr.strip():
                    self.emails.append({"at": at, "from": r.get("sender", "party-time"), "to": person(addr),
                                        "subject": r.get("subject", ""), "body": r.get("body", "")})
        elif kind == "turn" and r["who"] in self.journal:
            self.journal[r["who"]].append(self.entry(r))
        elif kind in ("turn_failed",) and r["who"] in self.journal:
            self.journal[r["who"]].append({"at": at, "why": r.get("reasons", []), "steps": [],
                                           "event": "dozed off (the turn failed)"})
        elif kind in ("attending", "showed_up_wrong_day", "showed_up_cancelled", "went_nowhere"):
            what = r.get("event") or r.get("party", "")
            label = {"attending": f"went to {what}",
                     "showed_up_wrong_day": f"showed up for {what} on the wrong day",
                     "showed_up_cancelled": f"showed up for {what}, but it was cancelled",
                     "went_nowhere": f"went looking for “{what}” and found nothing"}[kind]
            self.journal[r["who"]].append({"at": at, "why": [], "steps": [], "event": label, "mark": kind})
        elif kind == "party":
            self.parties.append({"event": r["event"], "date": r["date"], "attended": r["attended"]})

    @staticmethod
    def entry(r: dict) -> dict:
        results = {m.get("tool_call_id"): m.get("content", "") for m in r["messages"] if m["role"] == "tool"}
        steps = []
        for m in r["messages"][1:]:
            if m["role"] != "assistant":
                continue
            if (m.get("content") or "").strip():
                steps.append({"thought": m["content"].strip()})
            for c in m.get("tool_calls") or []:
                name = c["function"]["name"].rsplit(".", 1)[-1]
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                steps.append(action(name, args if isinstance(args, dict) else {}, results.get(c.get("id"), "")))
        return {"at": r["at"], "why": r.get("reasons", []), "steps": steps}

    # ---- what the page asks for ----

    def meta(self) -> dict:
        return {"run": self.log.parent.name, "latest": self.latest, "counts": self.counts,
                "people": [{"key": p.key, "name": p.name, "first": p.first, "age": p.age, "job": p.job,
                            "voice": VOICES[p.key], "email": p.email} for p in PERSONAS],
                "parties": self.parties}

    def since(self, items: list, n: int) -> dict:
        return {"total": len(items), "items": items[n:]}


def serve(run: Run, port: int):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, body: bytes, ctype: str):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            n = int(q.get("since", 0) or 0)
            if u.path == "/":
                return self.send((HERE / "logsite.html").read_bytes(), "text/html; charset=utf-8")
            run.refresh()
            with run.lock:
                if u.path == "/api/meta":
                    data = run.meta()
                elif u.path == "/api/texts":
                    data = run.since(run.texts, n)
                elif u.path == "/api/emails":
                    data = run.since(run.emails, n)
                elif u.path == "/api/journal" and q.get("who") in run.journal:
                    data = run.since(run.journal[q["who"]], n)
                else:
                    self.send_error(404)
                    return
            self.send(json.dumps(data, ensure_ascii=False).encode(), "application/json")

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Reading {run.log}\nOpen http://127.0.0.1:{port}  (Ctrl-C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", help="a run directory (runs/<name>), its log.jsonl, or runs/<name>.log")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    p = Path(a.run)
    if p.suffix == ".log" and (p.with_suffix("") / "log.jsonl").exists():
        p = p.with_suffix("")
    if p.is_dir():
        p = p / "log.jsonl"
    if not p.exists():
        sys.exit(f"no event log at {p}")
    run = Run(p.resolve())
    run.refresh()
    serve(run, a.port)


if __name__ == "__main__":
    main()
