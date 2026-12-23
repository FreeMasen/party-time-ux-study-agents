"""One study participant: persona, phone (texts and email), browsers,
memory, and the tools it acts through on each turn."""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from .personas import ADMIN, AUDITOR, RESEARCHER, VOICES, Persona, group_description, persona_card, study_end
from .ops import OPS_KINDS
from .world import Browser

if TYPE_CHECKING:
    from .study import Study

MAX_STEPS = 10  # tool calls per turn
RECENT = 18  # journal entries shown in full each turn
COMPRESS_AT = 45  # journal entries before the oldest get summarized


@dataclass
class Message:
    kind: str  # "text" | "group" | "email" | "news"
    sender: str
    at: datetime
    body: str
    subject: str = ""


def stamp(t: datetime) -> str:
    return t.strftime("%a %b %-d, %-I:%M%p").replace("AM", "am").replace("PM", "pm")


def sent(t: datetime, now: datetime) -> str:
    """When something was sent, and how long ago: emails say "Tomorrow"
    relative to when they went out, not when they're read."""
    days = (now.date() - t.date()).days
    ago = ("today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago") if days >= 0 else "today"
    return f"sent {stamp(t)}, {ago}"


TOOLS_COMMON = [
    ("text", "Text one or more of the other eleven (first names, comma-separated), or the whole group chat "
             "with to=\"group\".",
     {"to": "string", "message": "string"}),
    ("read_texts", "Scroll back through your text history with someone (a first name) or the group chat "
                   "(\"group\").", {"with": "string"}),
    ("send_email", "Send an email from your personal account. `to` is email addresses or first names, "
                   "comma-separated.", {"to": "string", "subject": "string", "body": "string"}),
    ("check_email", "Look through your email inbox (newest first), including older messages you've already "
                    "seen.", {}),
    ("open_url", "Open an address in your phone's web browser, e.g. a link someone sent you, or /events for "
                 "party-time if your browser remembers you.", {"url": "string"}),
    ("click_link", "Click a numbered link on the page you're looking at.", {"link": "integer"}),
    ("submit_form", "Fill in and submit a form on the current page. `form` is its number or its address as the page "
                    "shows it (e.g. \"/events/3/comments\"; the address stays put when the page changes). "
                    "`fields` maps field names to "
                    "values; fields you leave out keep what's shown. Forms are numbered in page order as last shown, so "
                    "check the numbers on the page you're on: they change when the page does.",
     {"form": "string", "fields": "object"}),
    ("subscribe", "Subscribe to a feed (in your RSS reader) or a calendar (in your calendar app) by its "
                  "address. kind is \"feed\" or \"calendar\".", {"kind": "string", "url": "string"}),
    ("remind_me", "Set a reminder on your phone: it will nudge you on that date (YYYY-MM-DD) with your note.",
     {"date": "string", "note": "string"}),
    ("note_to_self", "Write something down so you remember it later (your memory is otherwise only what "
                     "you did).", {"note": "string"}),
    ("go_to_party", "Actually go to a get-together today, in real life (this is you leaving the house, not "
                    "something in the app). Name it the way you know it: its party-time title, or what it is and "
                    "where if it was planned by text.", {"party": "string"}),
]
TOOL_ADMIN = ("party_admin", "Run a party-admin command in your terminal (you're the only one with it). "
                             "`party-admin --help` lists commands.", {"command": "string"})
TOOL_RESEARCHER = ("field_note", "Add to your research field notes: something you noticed about how people "
                                   "use party-time (a struggle, a workaround, a moment it helped, something they "
                                   "said), and the evidence: who, when, what exactly happened or was said.",
                   {"observation": "string", "evidence": "string"})
TOOL_AUDITOR = ("audit_finding", "Log a finding for your security and reliability audit of party-time: something "
                                  "you observed (or strongly suspect) that puts people's privacy, accounts or "
                                  "data at risk, or makes the app unreliable. Severity is critical, high, medium, "
                                  "low or info. Evidence is exactly what you did and saw (pages, messages, who, "
                                  "when); status is confirmed (you saw it happen) or suspected.",
                {"title": "string", "severity": "string", "status": "string", "observation": "string",
                 "evidence": "string", "recommendation": "string"})
TOOL_OPS = ("ops_note", "Log a note in your ops log for party-time, as the person who runs it: an incident "
                        "(something broke or misbehaved), a support request (someone needed help), a change "
                        "you made (a setting, an upgrade, an admin command that changed things) or an idea to "
                        "improve the service. Type is incident, support, change or idea. Say what happened "
                        "(who, when, what they saw) and what you did about it.",
            {"type": "string", "title": "string", "what": "string", "action": "string"})
TOOL_DEVICE = {"device": "string"}


def tool_schema(name: str, desc: str, params: dict, device: bool) -> dict:
    props = {}
    for k, t in params.items():
        if t == "object":
            props[k] = {"type": "object", "additionalProperties": {"type": "string"}}
        else:
            props[k] = {"type": t}
    if device and name in ("open_url", "click_link", "submit_form"):
        props["device"] = {"type": "string", "enum": ["phone", "laptop"],
                           "description": "which browser (default phone)"}
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": list(params)}}}


class Agent:
    def __init__(self, p: Persona, study: Study):
        self.p, self.study = p, study
        self.browsers = {"phone": Browser(study.server, f"{p.key}-phone")}
        self.inbox: list[Message] = []
        self.texts: dict[str, list[Message]] = {}
        self.emails: list[Message] = []
        self.journal: list[str] = []
        self.summary = ""
        self.reminders: list[tuple[date, str]] = []
        self.feeds: set[str] = set()
        self.calendars: set[str] = set()
        self.seen_feed: set[str] = set()
        self.seen_calendar: dict[str, str] = {}
        self.lock = threading.Lock()
        self.turns = 0
        self.turns_today = 0
        # When this agent's last turn ended (each action takes a few minutes).
        self.free_at = datetime.min.replace(tzinfo=timezone.utc)

    # ---- delivery ------------------------------------------------------------------

    def deliver(self, m: Message):
        with self.lock:
            self.inbox.append(m)
            if m.kind in ("text", "group"):
                self.texts.setdefault("group" if m.kind == "group" else m.sender, []).append(m)
            if m.kind == "email":
                self.emails.append(m)

    # ---- a turn ----------------------------------------------------------------------

    def tools(self) -> list[dict]:
        device = "laptop" in self.browsers
        specs = list(TOOLS_COMMON) + ([TOOL_ADMIN, TOOL_OPS] if self.p.key == ADMIN else []) + \
            ([TOOL_RESEARCHER] if self.p.key == RESEARCHER else []) + \
            ([TOOL_AUDITOR] if self.p.key == AUDITOR else [])
        return [tool_schema(n, d, params, device) for n, d, params in specs]

    def system_prompt(self) -> str:
        return "\n\n".join([
            group_description(),
            persona_card(self.p),
            "How this works: you'll be nudged whenever something might make you pick up your phone (a text, an "
            "email, your feed or calendar app, a reminder, life). Each time, do what you would really do right "
            "then, using the tools, and then stop by replying with a short line about what you did or how you "
            "feel (no tools). Doing nothing is often realistic. Stay fully in character: be as busy, forgetful, "
            "impatient, generous or confused as you really are, and say what you really think in texts. Texts "
            "are short and sound like you (see 'How you text'), not like your friends: when people in the group "
            "share a running joke or catchphrase, you can laugh at it, but you don't start talking that way. Like most people, you read the group chat far more than you post in it, and "
            "you don't answer every message. The same goes for texts and emails to you: real people let "
            "conversations end. A thank-you, an 'ok 👍', a 'sounds good' or a 'see you there' doesn't need an "
            "answer, and neither does good news that asks nothing of you; reply only when you have something "
            "to say or someone is waiting on you. Nobody is watching you test the app; just live your year.",
            "party-time basics you already know: each person has a personal link (it signs you in, like a key); "
            "once you've opened it in a browser, that browser remembers you and you can go straight to /events.",
            "Parties happen in the real world: you've only been to one if you actually go (the go_to_party tool) "
            "on the day. Deciding to skip it, or forgetting, is fine too.",
            "Finish what you start: if something you just did sends you a follow-up (a sign-in email to open, a "
            "link to confirm), it arrives right away. Do that step now, before you put the phone down; someone "
            "who just asked for a sign-in link is sitting there waiting for it.",
        ] + ([admin_role(self.study.server.repo)] if self.p.key == ADMIN else [])
          + ([researcher_role()] if self.p.key == RESEARCHER else [])
          + ([auditor_role()] if self.p.key == AUDITOR else []))

    def turn(self, now: datetime, reasons: list[str]) -> list[dict]:
        """Runs one turn. Returns the transcript (for the run log)."""
        self.turns += 1
        self.turns_today += 1
        clock = [now]
        with self.lock:
            new, self.inbox = self.inbox, []
        due = [n for d, n in self.reminders if d <= now.date()]
        self.reminders = [(d, n) for d, n in self.reminders if d > now.date()]
        prompt = self._situation(now, reasons, new, due)
        messages = [{"role": "system", "content": self.system_prompt()}, {"role": "user", "content": prompt}]
        actions: list[str] = []
        for _ in range(MAX_STEPS):
            reply = self.study.llm.chat(messages, tools=self.tools(), max_tokens=4000, who=self.p.key)
            if not (reply.get("content") or "").strip() and not reply.get("tool_calls"):
                # Nothing back: the model spent its whole budget thinking (Maya
                # lost her turn to host this way). Ask again, thinking less.
                self.study.stats["empty_replies"] = self.study.stats.get("empty_replies", 0) + 1
                reply = self.study.llm.chat(messages, tools=self.tools(), max_tokens=8000, who=self.p.key,
                                            reasoning_effort="low")
            calls = reply.get("tool_calls") or []
            messages.append({k: v for k, v in reply.items() if k in ("role", "content", "tool_calls")})
            if not calls:
                break
            for c in calls:
                # Some models prefix tool names ("functions.text").
                name = c["function"]["name"].rsplit(".", 1)[-1]
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                clock[0] += timedelta(minutes=3)
                for b in self.browsers.values():
                    b.last_post = None
                try:
                    result, summary = self.call(name, args, clock[0])
                    # The server's clock may be ahead (someone else acted
                    # later in this window); catch up, as a real phone would.
                    latest = self.study.server.latest
                    if latest and latest > clock[0]:
                        clock[0] = latest
                except Exception as e:  # a tool bug mustn't kill the study
                    result, summary = f"(that didn't work: {e})", f"{name} failed"
                # Email their own action set off (a sign-in link, a test
                # email) lands while they're still holding the phone.
                if name in ("submit_form", "party_admin", "click_link", "open_url"):
                    arrived = self.study.take_own_emails(self, clock[0], waiting="Check your email" in result)
                    if arrived:
                        result += "\n\n(Your phone buzzes: new email just arrived.)\n" + "\n\n".join(
                            f"From {m.sender} ({sent(m.at, clock[0])}): \"{m.subject}\"\n{_indent(m.body)}"
                            for m in arrived)
                actions.append(summary)
                posted = next((b.last_post for b in self.browsers.values() if b.last_post), None)
                self.study.record("tool", who=self.p.key, at=clock[0], tool=name, args=args,
                                  result=result[:2000], **({"posted": posted} if posted else {}))
                messages.append({"role": "tool", "tool_call_id": c.get("id", name), "content": result})
        else:
            messages.append({"role": "assistant", "content": "(ran out of time and put the phone down)"})
        self.free_at = clock[0]
        thought = (messages[-1].get("content") or "").strip() if messages[-1]["role"] == "assistant" else ""
        entry = f"{stamp(now)}: " + ("; ".join(actions) if actions else "did nothing")
        if thought:
            entry += f". Thought: {thought[:300]}"
        self.journal.append(entry)
        if self.p.private_browsing:
            for b in self.browsers.values():
                b.reset()
        if len(self.journal) > COMPRESS_AT:
            self._compress()
        return messages

    def _subscribe(self, kind: str, url: str) -> tuple[str, str]:
        s = self.study
        if url.startswith("webcal://"):
            url = "http://" + url[len("webcal://"):]
        if not s.check_subscription(kind, url):
            return f"Your {kind or 'app'} couldn't load that address.", f"failed to subscribe to {kind}"
        (self.feeds if kind == "feed" else self.calendars).add(url)
        s.prime_subscription(self, kind, url)
        return f"Subscribed. Your {'RSS reader' if kind == 'feed' else 'calendar app'} will show updates.", \
            f"subscribed to the party-time {kind}"

    def _webcal(self, url: str) -> tuple[str, str]:
        """Tapping a webcal:// link: the phone hands it to the calendar app,
        which asks to subscribe. The person says yes."""
        text, summary = self._subscribe("calendar", url)
        return f"(Your phone opens the calendar app, which asks \"Subscribe to this calendar?\" You tap Subscribe.) {text}", \
            f"tapped the calendar link: {summary}"

    def _situation(self, now: datetime, reasons: list[str], new: list[Message], due: list[str]) -> str:
        parts = [f"It's {now.strftime('%A, %B %-d, %Y')}, around {now.strftime('%-I:%M %p').lower()}."]
        parts.append("Why you're picking up your phone: " + "; ".join(reasons))
        texts = [m for m in new if m.kind in ("text", "group")]
        if texts:
            parts.append("New messages:\n" + "\n".join(
                f"- {'Group chat, ' if m.kind == 'group' else ''}from {m.sender} ({stamp(m.at)}): {m.body}"
                for m in texts))
        mails = [m for m in new if m.kind == "email"]
        if mails:
            parts.append("New email (words like \"today\" and \"tomorrow\" in an email mean relative to when it "
                         "was sent):\n" + "\n".join(
                f"- From {m.sender} ({sent(m.at, now)}): \"{m.subject}\"\n{_indent(m.body)}" for m in mails))
        news = [m for m in new if m.kind == "news"]
        if news:
            parts.append("Also:\n" + "\n".join(f"- {m.body}" for m in news))
        if due:
            parts.append("Your reminders for today:\n" + "\n".join(f"- {n}" for n in due))
        upcoming = sorted(self.reminders)[:6]
        if upcoming:
            parts.append("Reminders you've set: " + "; ".join(f"{d:%b %-d}: {n}" for d, n in upcoming))
        memory = []
        if self.summary:
            memory.append("Earlier this year (your own summary): " + self.summary)
        if self.journal:
            memory.append("Recently:\n" + "\n".join(f"- {e}" for e in self.journal[-RECENT:]))
        if memory:
            parts.append("What you remember:\n" + "\n\n".join(memory))
        else:
            parts.append("This is the start of the study year.")
        if len(self.browsers) > 1:
            parts.append("You have two browsers: your phone (default) and your new work laptop.")
        subs = [f"feed {u}" for u in self.feeds] + [f"calendar {u}" for u in self.calendars]
        if subs:
            parts.append("You're subscribed to: " + ", ".join(subs))
        parts.append(f"If you text anyone, write the way you always do: {VOICES[self.p.key]}")
        return "\n\n".join(parts)

    def _compress(self):
        old, self.journal = self.journal[:-RECENT], self.journal[-RECENT:]
        prompt = (f"These are {self.p.first}'s diary notes, oldest first. Write a first-person summary "
                  "(under 250 words) that keeps: people and plans, parties you went to or missed, anything that "
                  "went wrong or right with party-time and how you felt about it, and any party-time links or "
                  "addresses you rely on (copy them exactly). Write it in plain, everyday language: describe "
                  "what happened, and leave out the group's in-jokes and nicknames.\n\n"
                  + (f"Your earlier summary: {self.summary}\n\n" if self.summary else "")
                  + "\n".join(old))
        msg = self.study.llm.chat([{"role": "system", "content": persona_card(self.p)},
                                   {"role": "user", "content": prompt}], max_tokens=4000, who=f"{self.p.key}-memory")
        self.summary = (msg.get("content") or self.summary).strip()

    # ---- tools ----------------------------------------------------------------------

    def tap(self, url: str, at: datetime) -> str:
        """People tap links; models retype them and sometimes cut a long
        token short. A shortened token that starts exactly one link this
        agent has received opens that link (logged, so it stays visible)."""
        m = re.search(r"/(i|feed|calendar)/([0-9a-f]{12,})$", url)
        if not m:
            return url
        seen = set()
        for msg in self.emails + [t for ts in self.texts.values() for t in ts]:
            seen.update(re.findall(r"https?://[^\s\"'<>)]+", msg.body))
        for b in self.browsers.values():
            seen.update(b.links)
        if url in seen:
            return url
        matches = {u.rstrip(".,") for u in seen if f"/{m.group(1)}/{m.group(2)}" in u and u.rstrip(".,") != url}
        if len(matches) == 1:
            full = matches.pop()
            self.study.record("tapped_link", who=self.p.key, at=at, typed=url, opened=full)
            return full
        return url

    def browser(self, args: dict) -> Browser:
        return self.browsers.get(args.get("device") or "phone", self.browsers["phone"])

    def call(self, name: str, args: dict, at: datetime) -> tuple[str, str]:
        s = self.study
        if name == "text":
            to, body = str(args.get("to", "")), str(args.get("message", "")).strip()
            if not body:
                return "Empty text not sent.", "tried to send an empty text"
            if to.strip().lower() in ("group", "group chat", "the usual suspects", "everyone"):
                s.group_text(self, body, at)
                return "Sent to the group chat.", f"group chat: \"{body[:60]}\""
            names, unknown = s.resolve_people(to)
            if unknown:
                return (f"{', '.join(unknown)} isn't one of the twelve in the study, so you can't reach them "
                        "from here (you can still invite them to parties by email address)."), f"couldn't text {to}"
            for k in names:
                s.text(self, k, body, at)
            return f"Texted {', '.join(s.agents[k].p.first for k in names)}.", \
                f"texted {', '.join(s.agents[k].p.first for k in names)}: \"{body[:60]}\""
        if name == "read_texts":
            who = str(args.get("with", "")).strip().lower()
            key = "group" if who in ("group", "group chat") else next(
                (a.p.first for a in s.agents.values() if a.p.first.lower() == who), None)
            history = self.texts.get(key, []) if key else []
            if not history:
                return "No texts there.", f"scrolled texts with {who}"
            return "\n".join(f"{stamp(m.at)} {m.sender}: {m.body}" for m in history[-25:]), \
                f"scrolled back through texts with {who}"
        if name == "send_email":
            to, subject, body = str(args.get("to", "")), str(args.get("subject", "")), str(args.get("body", ""))
            delivered = s.email(self, to, subject, body, at)
            return (f"Sent to {', '.join(delivered)}." if delivered else "None of those addresses worked."), \
                f"emailed {to}: \"{subject[:80]}\""
        if name == "check_email":
            if not self.emails:
                return "Your inbox is empty.", "checked email (empty)"
            return "\n\n".join(f"From {m.sender} ({sent(m.at, at)}): \"{m.subject}\"\n{_indent(m.body)}"
                               for m in reversed(self.emails[-12:])), "checked email"
        if name == "open_url" and str(args.get("url", "")).strip().startswith("webcal://"):
            return self._webcal(str(args["url"]).strip())
        if name == "click_link":
            b = self.browser(args)
            n = int(args.get("link", 0) or 0)
            if 1 <= n <= len(b.links) and b.links[n - 1].startswith("webcal://"):
                return self._webcal(b.links[n - 1])
        if name == "open_url":
            url = self.tap(str(args.get("url", "")).strip(), at)
            page = self.browser(args).open(at, url)
            s.app_view(self, page, at)
            return page, f"opened {_short(url)} → {page.splitlines()[0]}"
        if name == "click_link":
            page = self.browser(args).click(at, int(args.get("link", 0)))
            s.app_view(self, page, at)
            return page, f"clicked a link → {page.splitlines()[0]}"
        if name == "submit_form":
            b = self.browser(args)
            fields = args.get("fields") or {}
            if isinstance(fields, str):
                # Some models send the object as JSON text; a person's
                # thumbs don't have that problem, so read it as meant.
                try:
                    fields = json.loads(fields)
                except ValueError:
                    pass
            if not isinstance(fields, dict):
                return ("Nothing was sent: fields must be an object of name: value.", "fumbled a form")
            n, moved = b.go_to_form(at, args.get("form", 0))
            action = b.forms[n - 1].action if 1 <= n <= len(b.forms) else "?"
            page = b.submit(at, n, {str(k): str(v) for k, v in fields.items()})
            s.app_view(self, page, at, submitted=action, fields=fields)
            shown = {k: (v if len(str(v)) < 60 else str(v)[:57] + "…") for k, v in fields.items()}
            return moved + page, f"submitted {action} {shown} → {page.splitlines()[0]}"
        if name == "subscribe":
            return self._subscribe(str(args.get("kind", "")).lower(), str(args.get("url", "")).strip())
        if name == "remind_me":
            try:
                d = date.fromisoformat(str(args.get("date", "")).strip())
            except ValueError:
                return "Reminder date should look like 2027-03-14.", "fumbled a reminder"
            note = str(args.get("note", ""))
            self.reminders.append((d, note))
            s.schedule(self.p.key, datetime(d.year, d.month, d.day, 9, tzinfo=at.tzinfo), f"reminder: {note}")
            return f"Reminder set for {d:%b %-d}.", f"set a reminder for {d:%b %-d}: {note[:80]}"
        if name == "note_to_self":
            note = str(args.get("note", ""))
            return "Noted.", f"noted: {note[:400]}"
        if name == "go_to_party":
            text = s.go_to_party(self, str(args.get("party", "")), at)
            return text, f"went to \"{args.get('party')}\": {text[:160]}"
        if name == "field_note" and self.p.key == RESEARCHER:
            obs, ev = str(args.get("observation", "")).strip(), str(args.get("evidence", "")).strip()
            s.record("field_note", who=self.p.key, at=at, observation=obs, evidence=ev)
            return "Added to your field notes.", f"field note: {obs[:200]}"
        if name == "ops_note" and self.p.key == ADMIN:
            n = {k: str(args.get(k, "")).strip() for k in ("type", "title", "what", "action")}
            n["type"] = n["type"].lower() if n["type"].lower() in OPS_KINDS else "idea"
            s.record("ops_note", who=self.p.key, at=at, **n)
            return "Logged in your ops log.", f"ops note ({n['type']}): {n['title'][:160]}"
        if name == "audit_finding" and self.p.key == AUDITOR:
            f = {k: str(args.get(k, "")).strip() for k in
                 ("title", "severity", "status", "observation", "evidence", "recommendation")}
            f["severity"] = f["severity"].lower() if f["severity"].lower() in SEVERITIES else "info"
            f["status"] = "suspected" if f["status"].lower().startswith("sus") else "confirmed"
            s.record("audit_finding", who=self.p.key, at=at, **f)
            return "Logged in your audit notes.", f"audit finding ({f['severity']}): {f['title'][:160]}"
        if name == "party_admin" and self.p.key == ADMIN:
            cmd = str(args.get("command", ""))
            out = s.server.cli(at, cmd)
            s.record("cli", who=self.p.key, at=at, command=cmd, output=out[:3000])
            s.notice_app_emails()
            return out[:4000] or "(no output)", f"ran `{cmd[:100]}`"
        return f"No such tool: {name}", f"tried {name}"


def admin_role(repo) -> str:
    """Maya runs party-time and reads every release's notes: she knows what
    it does, from the site's own CHANGELOG.md."""
    path = repo / "CHANGELOG.md"
    log = path.read_text() if path.exists() else "(no CHANGELOG.md in the party-time checkout)"
    return ("You run party-time and read the notes for every release you install, so you know everything it "
            "does and where each thing lives. Use the right feature for the job and point friends to it: "
            "the bring list for what people are bringing, RSVPs for who's coming, the invite note for a "
            "personal line in the invitation, announcements only for news that should email everyone. Its "
            "changelog, current as of today:\n\n" + log + "\n\n" + OPS_ROLE.format(end=f"{study_end():%B %-d}"))


OPS_ROLE = (
    "Keep an ops log as you go, the way you do at work, with ops_note: when something breaks or misbehaves, "
    "when someone needs help, when you change a setting or run an admin command that changes things, and "
    "when you have an idea to improve the service. Log what happened and what you did, briefly and at the "
    "time, not in bulk later. After the study ends on {end} and the survey is in, and after Kenji's audit, you'll write a year-end "
    "operations report for the group from it.")


def researcher_role() -> str:
    return RESEARCHER_ROLE.format(end=f"{study_end():%B %-d}")


def auditor_role() -> str:
    return AUDITOR_ROLE.format(end=f"{study_end():%B %-d}")


RESEARCHER_ROLE = (
    "You're also the study's researcher, from inside the group. Live your year like everyone else, and when "
    "you notice something about how people use party-time (someone stuck, a workaround, a moment it saved "
    "the day, a complaint in the group chat), add it to your field notes with the evidence. Observe more than "
    "you ask: don't turn the group chat into a focus group or quiz people about the app; the occasional "
    "natural question is fine. Your own experience counts as data too, but you know you're biased. After the "
    "study ends on {end} and the survey is in, you'll present the findings to Maya and the group.")


SEVERITIES = ("critical", "high", "medium", "low", "info")

AUDITOR_ROLE = (
    "You're also auditing party-time's security and reliability, as a favor to Maya, alongside the study. Do "
    "it the way you would at work, but from where you sit: a guest with a phone, no server access and no "
    "source code. Test what you can see with your own account (links, sign-in, what a page shows to whom, "
    "what happens with old or forwarded links, emails, feeds and calendars, how errors behave). Don't attack "
    "anyone else's account, flood the site, or try to break things for the others. When you observe a real "
    "problem, log it with audit_finding: what, how bad, exactly what you did and saw, and what you'd fix. "
    "Note good things too (severity info). Things people tell you count as leads, not findings, until you've "
    "seen them yourself. The study's copy of the site runs on a local test address without HTTPS; the real "
    "one is served over HTTPS, so leave transport security out of scope. After the study ends on {end} and the survey is in, "
    "you'll write the audit report for Maya.")


def _indent(s: str) -> str:
    return "\n".join("    " + line for line in s.splitlines())


def _short(url: str) -> str:
    return url.split("127.0.0.1:")[-1].split("/", 1)[-1][:60] if "127.0.0.1" in url else url[:60]
