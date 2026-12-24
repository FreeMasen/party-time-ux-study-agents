"""The real party-time server and the browsers the agents use on it.

The server is a sim-clock build of party-time: before every request the
harness moves its clock to the moment the agent is acting in. Agents see
pages through `Browser`, a small text-mode browser that numbers the links
and forms on a page so an agent can click and submit them.
"""

from __future__ import annotations

import email
import email.policy
import http.cookiejar
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from .passkeys import Keychain, PasskeyError


def _int(v) -> int:
    try:
        return int(v or 0)
    except ValueError:
        return 0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """One party-time server for the whole study."""

    def __init__(self, binary: Path, repo: Path, workdir: Path, app_email: bool,
                 settings: dict[str, str] | None = None):
        self.binary, self.repo, self.workdir = binary, repo, workdir
        self.db = workdir / "party.duckdb"
        self.token_file = workdir / "admin.token"
        self.outbox = workdir / "outbox"
        self.port, self.admin_port = free_port(), free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.admin_url = f"http://127.0.0.1:{self.admin_port}"
        self.env = dict(os.environ, RUST_LOG="warn")
        if app_email:
            self.env |= {"PARTY_EMAIL": "file", "PARTY_EMAIL_DIR": str(self.outbox),
                         "PARTY_EMAIL_FROM": "Maya's Parties <parties@example.test>"}
        else:
            self.env["PARTY_EMAIL"] = "off"
        # Server settings (PARTY_LINK_DAYS=7, ...), as init would write them.
        self.env |= settings or {}
        # Requests move the server's clock, so they take turns.
        self.lock = threading.RLock()
        # The latest time the server has been set to (see set_clock).
        self.latest: datetime | None = None
        self.outbox_lock = threading.Lock()
        self.proc: subprocess.Popen | None = None

    def globals(self) -> list[str]:
        return [str(self.binary), "--db", str(self.db), "--public-url", self.base,
                "--admin-url", self.admin_url, "--admin-token-file", str(self.token_file)]

    def init(self, name: str, email_addr: str):
        out = subprocess.run(self.globals() + ["init", "--name", name, "--email", email_addr],
                             cwd=self.repo, env=self.env, capture_output=True, text=True)
        if out.returncode != 0:
            raise SystemExit(f"party-time init failed:\n{out.stdout}{out.stderr}")

    def start(self):
        self.log = open(self.workdir / "server.log", "w")
        self.proc = subprocess.Popen(
            self.globals() + ["serve", "--listen", f"127.0.0.1:{self.port}",
                              "--admin-listen", f"127.0.0.1:{self.admin_port}", "--timezone", "America/Chicago"],
            cwd=self.repo, env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        # Up once it answers at all (`/` is a 404 or a signed-out page,
        # depending on the version) and has written its admin token.
        for _ in range(200):
            try:
                urllib.request.urlopen(self.base + "/", timeout=1)
                answered = True
            except urllib.error.HTTPError:
                answered = True
            except Exception:
                answered = False
            if answered and self.token_file.exists():
                break
            time.sleep(0.1)
        else:
            raise SystemExit(f"party-time didn't start; see {self.workdir / 'server.log'}")
        self.token = self.token_file.read_text().strip()

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(timeout=10)

    def set_clock(self, when: datetime):
        # Agents in a batch run side by side, each on their own clock, so a
        # later request can carry an earlier time. A real clock never runs
        # backwards: otherwise Dev, at 9:00, reads Ines's comment from 9:08.
        with self.lock:
            if self.latest and when < self.latest:
                when = self.latest
            self.latest = when
            self._post_clock(when)

    def _post_clock(self, when: datetime):
        req = urllib.request.Request(
            self.admin_url + "/clock",
            data=json.dumps({"at": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()

    def admin_get(self, path: str):
        req = urllib.request.Request(self.admin_url + path, headers={"Authorization": f"Bearer {self.token}"})
        return json.loads(urllib.request.urlopen(req, timeout=10).read())

    def cli(self, when: datetime, command: str) -> str:
        """Maya's terminal: `party-admin ...` with the server's settings."""
        args = shlex.split(command)
        if args and args[0] in ("party-admin", "party-time"):
            args = args[1:]
        if not args:
            return "usage: party-admin <command> (try `party-admin --help`)"
        if args[0] in ("serve", "init", "snapshot"):
            return f"(the study harness doesn't allow `party-admin {args[0]}`)"
        with self.lock:
            self.set_clock(when)
            out = subprocess.run(self.globals() + args, cwd=self.repo, env=self.env,
                                 capture_output=True, text=True, timeout=60)
        text = (out.stdout + out.stderr).strip()
        return text if out.returncode == 0 else f"(exit {out.returncode})\n{text}"

    def fetch_json(self, opener, when: datetime, path: str, body: dict) -> tuple[int, dict]:
        """A page script's fetch(): POST JSON, get JSON back (status, body)."""
        with self.lock:
            self.set_clock(when)
            req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                resp = opener.open(req, timeout=20)
                status, raw = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, raw = e.code, e.read()
            except urllib.error.URLError as e:
                return 0, {"error": f"couldn't connect: {e.reason}"}
        try:
            return status, json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return status, {"error": raw.decode("utf-8", "replace")[:200]}

    def fetch(self, opener, when: datetime, url: str, data: bytes | None = None) -> tuple[int, str, str]:
        """GET or POST as one browser; returns (status, final url, body)."""
        with self.lock:
            self.set_clock(when)
            req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
            if data is not None:
                req.add_header("Content-Type", "application/x-www-form-urlencoded")
            try:
                resp = opener.open(req, timeout=20)
                return resp.status, resp.geturl(), resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                return e.code, url, e.read().decode("utf-8", "replace")
            except urllib.error.URLError as e:
                return 0, url, f"(couldn't connect: {e.reason})"

    def take_outbox(self, to: str | None = None) -> list[email.message.EmailMessage]:
        """Emails the app sent since the last call; with `to`, only those to
        that address (the rest stay for the next call)."""
        msgs = []
        with self.outbox_lock:
            if self.outbox.is_dir():
                for f in sorted(self.outbox.glob("*.eml"), key=lambda p: p.stat().st_mtime):
                    m = email.message_from_bytes(f.read_bytes(), policy=email.policy.default)
                    if to is not None and to.lower() not in str(m["To"] or "").lower():
                        continue
                    msgs.append(m)
                    f.unlink()
        return msgs


# ---- the text-mode browser -------------------------------------------------------------

@dataclass
class Field:
    name: str
    kind: str  # text, email, textarea, datetime-local, checkbox, radio, select, hidden, ...
    label: str = ""
    value: str = ""
    required: bool = False
    checked: bool = False
    options: list[tuple[str, str, bool]] = field(default_factory=list)  # (value, label, selected)
    maxlength: int = 0  # 0: no limit


@dataclass
class Form:
    action: str
    method: str
    fields: list[Field] = field(default_factory=list)
    buttons: list[str] = field(default_factory=list)
    # "register" or "login": the page's script runs a passkey ceremony
    # instead of submitting it (see passkeys.py).
    passkey: str = ""


class PageParser(HTMLParser):
    """Reduces a page to readable text, numbered links and forms."""

    BLOCK = {"p", "div", "section", "article", "header", "footer", "nav", "main", "h1", "h2", "h3", "h4", "li",
             "ul", "ol", "br", "tr", "table", "fieldset", "legend", "dd", "dt", "blockquote", "pre", "details",
             "summary"}

    # Marks where the element a link's #fragment names starts, so the page
    # can be shown from there, as a browser scrolls to it.
    MARK = "\x00"

    def __init__(self, target: str = ""):
        super().__init__(convert_charrefs=True)
        self.target = target
        self.out: list[str] = []
        self.links: list[str] = []
        self.forms: list[Form] = []
        self.form: Form | None = None
        self.skip = 0
        self.title = ""
        self.in_title = False
        self.link_text: list[str] | None = None
        self.label: list[str] | None = None
        self.recent_text = ""
        self.textarea: Field | None = None
        self.select: Field | None = None
        self.option: tuple[str, bool] | None = None
        self.radio_labels: list[tuple[Field, str]] = []
        self.pending_radio: tuple[Field, str] | None = None
        # An element with the `hidden` attribute, which browsers don't show:
        # its tag, and how deep in same-named tags we are inside it.
        self.hidden: tuple[str, int] | None = None

    VOID = {"input", "br", "img", "meta", "link", "hr", "source", "area", "col", "embed", "wbr", "track"}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.hidden and tag == self.hidden[0] and tag not in self.VOID:
            self.hidden = (tag, self.hidden[1] + 1)
        elif not self.hidden and "hidden" in a and tag not in self.VOID:
            self.hidden = (tag, 1)
            self.skip += 1
            return
        if tag in ("script", "style", "noscript", "template"):
            self.skip += 1
        if self.skip:
            return
        if self.target and a.get("id") == self.target and self.MARK not in self.out:
            self.out.append(self.MARK)
        if tag == "title":
            self.in_title = True
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("h1", "h2", "h3"):
            self.out.append("#" * int(tag[1]) + " ")
        if tag == "li":
            self.out.append("- ")
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
            self.link_text = []
        if tag == "label":
            self.label = []
        if tag == "form":
            self.form = Form(action=a.get("action", ""), method=(a.get("method") or "get").lower(),
                             passkey=a.get("data-passkey", ""))
            self.forms.append(self.form)
            self.out.append(f"\n[form {len(self.forms)}]\n")
        if tag == "input":
            kind = (a.get("type") or "text").lower()
            if kind in ("submit", "button"):
                if self.form is not None and kind == "submit":
                    self.form.buttons.append(a.get("value") or "Submit")
                return
            f = Field(a.get("name", ""), kind, label=self._label(a), value=a.get("value", ""),
                      required="required" in a, checked="checked" in a, maxlength=_int(a.get("maxlength")))
            if "readonly" in a and kind == "text":
                self.out.append(f" {a.get('aria-label') or 'value'}: {f.value} ")
            if self.form is not None and f.name:
                if kind == "radio":
                    group = next((x for x in self.form.fields if x.name == f.name and x.kind == "radio"), None)
                    if group is None:
                        group = Field(f.name, "radio", required=f.required)
                        self.form.fields.append(group)
                    group.options.append((f.value, "", f.checked))
                    self.pending_radio = (group, f.value)
                else:
                    self.form.fields.append(f)
        if tag == "textarea":
            self.textarea = Field(a.get("name", ""), "textarea", label=self._label(a), required="required" in a,
                                  maxlength=_int(a.get("maxlength")))
        if tag == "select":
            self.select = Field(a.get("name", ""), "select", label=self._label(a), required="required" in a)
        if tag == "option" and self.select is not None:
            self.option = (a.get("value", ""), "selected" in a)
            self.option_text = []
        if tag == "button" and self.form is not None and (a.get("type") or "submit") == "submit":
            self.button_text = []
            self.in_button = True

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[0]:
            depth = self.hidden[1] - 1
            self.hidden = (tag, depth) if depth else None
            if not depth:
                self.skip = max(0, self.skip - 1)
                return
        if tag in ("script", "style", "noscript", "template"):
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "title":
            self.in_title = False
        if tag == "a" and self.link_text is not None:
            text = " ".join("".join(self.link_text).split()) or self.links[-1]
            self.out.append(f"[link {len(self.links)}: {text}]")
            self.link_text = None
        if tag == "label":
            text = " ".join("".join(self.label or []).split())
            if self.pending_radio:
                group, value = self.pending_radio
                group.options = [(v, text if v == value else l, c) for v, l, c in group.options]
                self.pending_radio = None
            elif self.form is not None and self.form.fields and not self.form.fields[-1].label:
                self.form.fields[-1].label = text
            self.recent_text = text
            self.label = None
        if tag == "textarea" and self.textarea is not None:
            if self.form is not None:
                self.form.fields.append(self.textarea)
            self.textarea = None
        if tag == "option" and self.option is not None and self.select is not None:
            text = " ".join("".join(self.option_text).split())
            self.select.options.append((self.option[0] or text, text, self.option[1]))
            self.option = None
        if tag == "select" and self.select is not None:
            if self.form is not None:
                self.form.fields.append(self.select)
            self.select = None
        if tag == "button" and getattr(self, "in_button", False):
            if self.form is not None:
                self.form.buttons.append(" ".join("".join(self.button_text).split()) or "Submit")
            self.in_button = False
        if tag == "form":
            self.form = None
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self.skip:
            return
        if self.in_title:
            self.title += data
        if self.link_text is not None:
            self.link_text.append(data)
            return
        if self.label is not None:
            self.label.append(data)
        if self.textarea is not None:
            self.textarea.value += data
            return
        if self.option is not None:
            self.option_text.append(data)
            return
        if getattr(self, "in_button", False):
            self.button_text.append(data)
            return
        self.out.append(data)
        if data.strip():
            self.recent_text = data.strip()

    def _label(self, a: dict) -> str:
        return a.get("aria-label") or a.get("placeholder") or ""

    def text(self) -> str:
        raw = "".join(self.out)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r" *\n *", "\n", raw)
        return re.sub(r"\n{3,}", "\n\n", raw).strip()


def choice_value(x: "Field", given: str) -> str | None:
    """The value a radio or select sends for `given`, which may be the value
    or the visible label, in any case. None if it's neither."""
    for v, _, _ in x.options:
        if v == given:
            return v
    g = given.strip().casefold()
    for v, label, _ in x.options:
        if g in (v.casefold(), (label or "").strip().casefold()):
            return v
    return None


def describe_form(i: int, f: Form) -> str:
    lines = [f"[form {i}] {f.method.upper()} {f.action or '(this page)'}"
             + (f" — button: {', '.join(repr(b) for b in f.buttons)}" if f.buttons else "")]
    if f.passkey:
        lines[0] = (f"[form {i}] passkey — button: {', '.join(repr(b) for b in f.buttons)} (your phone asks for "
                    "Face ID or your passcode, then " + ("saves a passkey for this site)" if f.passkey == "register"
                                                          else "uses your saved passkey for this site)"))
    for x in f.fields:
        if x.kind == "hidden":
            continue
        req = " (required)" if x.required else ""
        label = f" \"{x.label}\"" if x.label else ""
        if x.kind == "radio":
            opts = " | ".join(f"{v}={l or v}" + (" [chosen]" if c else "") for v, l, c in x.options)
            lines.append(f"  - {x.name}: choose one of {opts}{req}")
        elif x.kind == "select":
            opts = " | ".join(f"{v}={l}" + (" [selected]" if s else "") for v, l, s in x.options)
            lines.append(f"  - {x.name}{label}: one of {opts}{req}")
        elif x.kind == "checkbox":
            lines.append(f"  - {x.name}{label}: checkbox, {'checked' if x.checked else 'unchecked'} (send \"on\" to check, \"off\" to uncheck)")
        else:
            current = f", currently {x.value!r}" if x.value else ""
            lines.append(f"  - {x.name}{label}: {x.kind}{current}{req}")
    return "\n".join(lines)


class Browser:
    """One device's browser: cookies, the current page, its links and forms."""

    MAX_TEXT = 6000

    def __init__(self, server: Server, label: str):
        self.server, self.label = server, label
        # The device's passkeys: they outlive cookies (reset), not the device.
        self.keychain = Keychain()
        # The last form this browser POSTed: everything it sent (hidden
        # fields too) and where it landed, for the log (see agent.py).
        self.last_post: dict | None = None
        self.reset()

    def reset(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.url = None
        # The page as last fetched, so a #link on it scrolls instead of
        # loading it again (which a browser doesn't do either).
        self.page: tuple[int, str] | None = None
        self.links: list[str] = []
        self.forms: list[Form] = []

    def _render(self, status: int, url: str, body: str) -> str:
        fragment = urllib.parse.urlsplit(url).fragment
        p = PageParser(urllib.parse.unquote(fragment))
        p.feed(body)
        self.url, self.page = url, (status, body)
        self.links = [urllib.parse.urljoin(url, h) for h in p.links]
        self.forms = p.forms
        text = p.text()
        at = text.find(p.MARK)
        text = text.replace(p.MARK, "")
        if at > 0:
            # A #link: the browser scrolls down to what it names. Keep the
            # page's first line, so it's still clear what page this is.
            first = text.split("\n", 1)[0]
            text = (f"{first}\n\n…(the link scrolls you down past {at:,} characters, to here)…\n\n"
                    + text[at:].lstrip())
        if len(text) > self.MAX_TEXT:
            # A phone shows the top first; the newest comments come right
            # after the comment box, near the top. Older ones are below.
            cut = text.find("\n", self.MAX_TEXT - 300)
            cut = self.MAX_TEXT if cut < 0 or cut > self.MAX_TEXT else cut
            text = (text[:cut] + f"\n\n…({len(text) - cut:,} more characters below: older comments and the like. "
                    "The page's links and forms are all listed, and a link to a part of the page (#...) "
                    "scrolls to it)…")
        subs = [f"link {i + 1} → {h}" for i, h in enumerate(self.links)
                if h.startswith("webcal:") or "/feed/" in h or "/calendar/" in h]
        if subs:
            text += "\n\n(Subscription addresses: " + "; ".join(subs) + ")"
        forms = "\n".join(describe_form(i + 1, f) for i, f in enumerate(self.forms))
        path = urllib.parse.urlsplit(url).path or "/"
        head = f"[{status}] {path} — {' '.join(p.title.split())}"
        return f"{head}\n\n{text}" + (f"\n\nForms on this page:\n{forms}" if forms else "")

    def open(self, when: datetime, url: str) -> str:
        url = url.strip()
        if url.startswith("/"):
            url = self.server.base + url
        if not url.startswith(self.server.base):
            return "That address isn't party-time; this browser only opens the party-time site."
        here, there = urllib.parse.urldefrag(self.url or ""), urllib.parse.urldefrag(url)
        if self.page and there.fragment and here.url == there.url:
            return self._render(self.page[0], url, self.page[1])
        return self._render(*self.server.fetch(self.opener, when, url))

    def _passkey(self, when: datetime, f: Form) -> str:
        """What public/js/passkeys.js and the phone do for a passkey form."""
        origin = self.server.base
        here = self.url or self.server.base + "/"
        if f.passkey == "register":
            status, start = self.server.fetch_json(self.opener, when, "/passkeys/register/start", {})
            if status != 200:
                return f"(The page says: {start.get('error', 'something went wrong')})"
            try:
                body = self.keychain.create(start["publicKey"], origin)
            except PasskeyError as e:
                return f"({e} Nothing was saved.)"
            body |= {"challengeId": start["challengeId"], "name": self.label.rsplit("-", 1)[-1].title()}
            status, done = self.server.fetch_json(self.opener, when, "/passkeys/register/finish", body)
            if status != 200:
                return f"(Your phone saved a passkey, but the page says: {done.get('error', 'something went wrong')})"
            return ("(Your phone asks to save a passkey for this site; you confirm with Face ID, and it's saved in "
                    "your phone's passwords.)\n\n" + self.open(when, done["redirect"]))
        status, start = self.server.fetch_json(self.opener, when, "/passkeys/login/start", {})
        if status != 200:
            return f"(The page says: {start.get('error', 'something went wrong')})"
        try:
            body = self.keychain.get(start["publicKey"], origin)
        except PasskeyError as e:
            return f"({e} Nothing was sent; you're still on {urllib.parse.urlsplit(here).path}.)"
        nxt = next((x.value for x in f.fields if x.name == "next"), "")
        body |= {"challengeId": start["challengeId"], "next": nxt}
        status, done = self.server.fetch_json(self.opener, when, "/passkeys/login/finish", body)
        if status != 200:
            return f"(Face ID worked, but the page says: {done.get('error', 'something went wrong')})"
        return ("(Your phone asks to use your passkey for this site; Face ID, and you're signed in.)\n\n"
                + self.open(when, done["redirect"]))

    def click(self, when: datetime, n: int) -> str:
        if not 1 <= n <= len(self.links):
            return f"There's no link {n} on this page."
        return self.open(when, self.links[n - 1])

    def find_form(self, ref) -> int:
        """A form's number from what an agent called it: its number, or its
        address (action), which doesn't move when the page changes. 0: none."""
        ref = str(ref).strip()
        if ref.isdigit():
            return int(ref)
        path = urllib.parse.urlsplit(ref).path.rstrip("/")
        matches = [i for i, f in enumerate(self.forms, 1)
                   if path and urllib.parse.urlsplit(urllib.parse.urljoin(
                       self.url or self.server.base, f.action or "")).path.rstrip("/") == path]
        # Two forms at one address (the comment box, and the reply box that
        # Reply opened under a thread): the reply box is the one just opened.
        replying = [i for i in matches if any(x.name == "parent" for x in self.forms[i - 1].fields)]
        return (replying or matches or [0])[0]

    def go_to_form(self, when: datetime, ref) -> tuple[int, str]:
        """find_form, but a form named by its address that isn't on this page
        is looked for up the address (/events/3/comments: on /events/3), and
        the browser goes there, as a person goes back to the comment box.
        Returns the form's number (0: nowhere) and a note saying it moved."""
        n, ref = self.find_form(ref), str(ref).strip()
        path = urllib.parse.urlsplit(ref).path.rstrip("/")
        if n or ref.isdigit() or not path.startswith("/"):
            return n, ""
        before = (self.page, self.url)
        parts = path.split("/")
        for k in range(len(parts) - 1, 1, -1):
            parent = "/".join(parts[:k])
            self.open(when, parent)
            n = self.find_form(ref)
            if n:
                return n, f"(That form isn't on the page you were on, so you go to {parent}, where it is.)\n\n"
        if before[0]:
            self._render(before[0][0], before[1], before[0][1])
        return 0, ""

    def submit(self, when: datetime, n: int, values: dict) -> str:
        if not 1 <= n <= len(self.forms):
            have = (f"it has {len(self.forms)}: forms 1–{len(self.forms)}" if len(self.forms) > 1
                    else "it has one: form 1" if self.forms else "it has none")
            return (f"(Nothing was sent: you tried form {n}, but the page you're on, {self.url or 'nothing yet'}, "
                    f"{have}. Open the page you meant first, then look at its forms.)")
        f = self.forms[n - 1]
        if f.passkey:
            return self._passkey(when, f)
        known = {x.name for x in f.fields}
        unknown = [k for k in values if k not in known]
        if unknown:
            # Form numbers follow the page, so they shift when it changes (a
            # new bring-list item brings its own buttons). Point at the form
            # that has these fields, as a person would just see it.
            fits = [i for i, g in enumerate(self.forms, 1)
                    if i != n and set(values) <= {x.name for x in g.fields}]
            hint = ""
            if fits:
                g = self.forms[fits[0] - 1]
                hint = (f" The form with those fields is form {fits[0]}"
                        + (f" (button {g.buttons[0]!r})" if g.buttons else "")
                        + ": form numbers follow the page, and change when it does.")
            party = re.match(r"/events/(\d+)", urllib.parse.urlsplit(self.url or "").path)
            if not fits and "content" in values and party:
                hint = (f" There's no comment box on this page: comments go on the party's page. Submit form "
                        f"\"/events/{party[1]}/comments\" and your browser takes you there.")
            return (f"(Nothing was sent, so it isn't posted: form {n} has no field "
                    f"{', '.join(repr(u) for u in unknown)}.{hint} "
                    f"Here's form {n} as it is:)\n{describe_form(n, f)}")
        for x in f.fields:
            v = values.get(x.name)
            if x.maxlength and isinstance(v, str) and len(v) > x.maxlength:
                return (f"(Nothing was sent: your browser stops you typing past {x.maxlength} characters in "
                        f"{x.name!r}, and you have {len(v)}. Shorten it and try again.)")
        data: list[tuple[str, str]] = []
        for x in f.fields:
            if x.name in values:
                v = values[x.name]
                if x.kind in ("radio", "select") and x.options:
                    # A person clicks the button labelled "Yes"; they can't send
                    # the label instead of its value. Agents do, so map it.
                    v = choice_value(x, str(v))
                    if v is None:
                        opts = ", ".join(repr(o[0]) for o in x.options)
                        return f"Form {n}'s {x.name} has no choice {values[x.name]!r}; choose one of {opts}."
                if x.kind == "checkbox":
                    if str(v).lower() in ("on", "true", "yes", "1", "checked"):
                        data.append((x.name, "on"))
                    continue
                data.append((x.name, str(v)))
            elif x.kind == "checkbox":
                if x.checked:
                    data.append((x.name, x.value or "on"))
            elif x.kind == "radio":
                chosen = [v for v, _, c in x.options if c]
                if chosen:
                    data.append((x.name, chosen[0]))
            elif x.kind == "select":
                chosen = [v for v, _, s in x.options if s] or [x.options[0][0]] if x.options else []
                if chosen:
                    data.append((x.name, chosen[0]))
            else:
                data.append((x.name, x.value))
        missing = [x.name for x in f.fields if x.required and not dict(data).get(x.name)]
        if missing:
            return f"Your browser won't submit form {n}: {', '.join(missing)} is required."
        action = urllib.parse.urljoin(self.url or self.server.base, f.action or (self.url or ""))
        body = urllib.parse.urlencode(data)
        if f.method == "get":
            return self.open(when, action + "?" + body)
        page = self._render(*self.server.fetch(self.opener, when, action, body.encode()))
        self.last_post = {"action": urllib.parse.urlsplit(action).path, "sent": dict(data), "landed": self.url}
        return page
