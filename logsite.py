#!/usr/bin/env python3
"""Turn a run into one self-contained web page: everyone's texts as a phone,
their email as an old computer, and their turns as a handwritten journal,
with a clock you can wind back to see how things stood on any day.

    ./logsite.py runs/year-1                  # writes runs/year-1.html
    ./logsite.py runs/year-1 -o ~/year-1.html
    ./logsite.py runs/year-1 --serve          # rebuilt on each reload, for a live run

The page carries the run inside it (gzipped), so it opens from disk, works
offline (apart from its fonts) and can be copied anywhere. --serve listens on
localhost only; from another machine, tunnel to it:

    ssh -L 8765:localhost:8765 rfm@<server>
"""

from __future__ import annotations

import argparse
import base64
import gzip
import html
import json
import re
import sys
import threading
from email.utils import parseaddr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
    if name == "field_note":
        return {"icon": "🔬", "note": f"{a.get('observation', '')} ({a.get('evidence', '')})"}
    if name == "audit_finding":
        return {"icon": "🛡️", "note": f"[{a.get('severity', '')}] {a.get('title', '')}: {a.get('observation', '')} "
                                      f"({a.get('evidence', '')})"}
    if name == "party_admin":
        return {"icon": "⌨️", "text": "ran", "code": str(a.get("command", ""))}
    return {"icon": "·", "text": name}


def comment(r: dict) -> dict | None:
    """A comment posted on a party's page: a submitted form with a `content`
    field that came back as that party's page. None for anything else, and
    for comments the site refused."""
    fields = (r.get("args") or {}).get("fields") or {}
    if not isinstance(fields, dict) or not str(fields.get("content", "")).strip():
        return None
    first = (r.get("result") or "").split("\n", 1)[0]
    m = re.match(r"\[200\] /events/(\d+)\S* — (.*?)(?: · [^·]*)?$", first)
    if not m:
        return None
    private = str(fields.get("private", "")).lower() in ("on", "true", "yes", "1", "checked")
    c = {"at": r.get("at", ""), "who": r.get("who", ""), "event": int(m.group(1)), "title": m.group(2),
         "body": str(fields["content"]), "private": private}
    # Newer logs say what the form really sent (the page fills in a reply's
    # parent) and where it landed (the site goes to #comment-<id>). A reply
    # is as private as its thread; the page works that out from the parent.
    posted = r.get("posted") or {}
    if posted.get("action", "").endswith("/comments"):
        sent = posted.get("sent") or {}
        c["private"] = sent.get("private") == "on"
        if (landed := re.search(r"#comment-(\d+)$", posted.get("landed") or "")):
            c["id"] = int(landed.group(1))
        if str(sent.get("parent", "")).isdigit():
            c["parent"] = int(sent["parent"])
    return c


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
        self.comments: list[dict] = []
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
        elif kind in ("attending", "showed_up_wrong_day", "showed_up_cancelled", "went_nowhere",
                      "went_offapp"):
            what = r.get("event") or r.get("party", "")
            label = {"attending": f"went to {what}",
                     "showed_up_wrong_day": f"showed up for {what} on the wrong day",
                     "showed_up_cancelled": f"showed up for {what}, but it was cancelled",
                     "went_nowhere": f"went looking for “{what}” and found nothing",
                     "went_offapp": f"went to {what}"}[kind]
            self.journal[r["who"]].append({"at": at, "why": [], "steps": [], "event": label, "mark": kind})
        elif kind == "tool" and r.get("tool") == "submit_form":
            c = comment(r)
            if c:
                self.comments.append(c)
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

    def data(self) -> dict:
        """Everything the page needs, each list in time order (the page's clock relies on it)."""
        by_time = lambda xs: sorted(xs, key=lambda x: x["at"][:16])
        stamps = [t["at"] for t in self.texts] + [e["at"] for j in self.journal.values() for e in j]
        return {"run": self.log.parent.name, "start": min(stamps, default=self.latest), "latest": self.latest,
                "people": [{"key": p.key, "name": p.name, "first": p.first, "age": p.age, "job": p.job,
                            "voice": VOICES[p.key], "email": p.email} for p in PERSONAS],
                "texts": by_time(self.texts), "emails": by_time(self.emails),
                "journals": {k: by_time(v) for k, v in self.journal.items()}, "parties": self.parties,
                "comments": by_time(self.comments)}


def build(run: Run) -> bytes:
    run.refresh()
    with run.lock:
        data = json.dumps(run.data(), ensure_ascii=False, separators=(",", ":")).encode()
        name = run.log.parent.name
    packed = base64.b64encode(gzip.compress(data, 9)).decode()
    page = (HERE / "logsite.html").read_text()
    return (page.replace("__TITLE__", html.escape(f"{name} · party-time study"), 1)
                .replace("__RUN_DATA__", packed, 1).encode())


def serve(run: Run, port: int):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.split("?")[0] != "/":
                self.send_error(404)
                return
            body = build(run)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Reading {run.log}\nOpen http://127.0.0.1:{port} and reload for the latest (Ctrl-C to stop)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", help="a run directory (runs/<name>), its log.jsonl, or runs/<name>.log")
    ap.add_argument("-o", "--out", help="where to write the page (default: runs/<name>.html)")
    ap.add_argument("--serve", action="store_true", help="serve it instead, rebuilt on each reload")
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
    if a.serve:
        return serve(run, a.port)
    out = Path(a.out) if a.out else p.parent.with_suffix(".html")
    out.write_bytes(build(run))
    print(f"Wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
