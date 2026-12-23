"""Runs the year: the clock, who gets nudged when, the world outside the
app (texts, email, feeds, calendars, parties, life), the survey, the report.

Time is event-driven: the simulated clock jumps to the next thing that
happens (a text arriving, a reminder, a party) and doesn't move past it
until the turns it set off have finished. Agents who wake within the same
window (an hour by default) take their turns in parallel, each at its own
moment; beyond that window, cause always comes before effect. A quiet week
takes no time at all; a busy evening takes as long as the LLM needs.
"""

from __future__ import annotations

import argparse
import difflib
import collections
import heapq
import itertools
import json
import random
import re
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .agent import Agent, Message, stamp
from .llm import DEFAULT_BASE_URL, DEFAULT_KEY_FILE, LLM, LLMError, StubLLM, read_key
from .personas import (ADMIN, AUDITOR, MONTH_HOSTS, set_study_days, P, PERSONAS, RESEARCHER, SEASONAL_IDEAS, YEAR, group_description,
                       persona_card)
from .audit import audit
from .ops import ops_report
from .present import present
from .world import Browser, Server

TZ = ZoneInfo("America/Chicago")
# People glance at their phone every so often and answer what's piled up,
# less often the busier the day has been. These nudges don't wait.
GLANCE_GAP = timedelta(minutes=90)
URGENT = ("you're hosting", "you said ", "life:", "reminder:", "Day one", "a calendar reminder")
DAY_START, DAY_HOURS = 7, 16  # 7am to 11pm
CALENDAR_SYNC_HOURS = (7, 10, 13, 16, 19, 22)  # subscribed calendars refresh every few hours
SURVEY_NOTICE_DAYS = 30  # everyone's told when the survey comes, this long before
OUTDOORS = re.compile(r"yard|backyard|park|garden|lake|beach|orchard|bonfire|porch|patio|picnic|field|cabin", re.I)



def clip(text: str, n: int) -> str:
    """At most about `n` characters, cut at a word, with "…" if cut."""
    text = " ".join(text.split())
    if len(text) <= n:
        return text
    return text[:n].rsplit(" ", 1)[0].rstrip(",;:") + "…"

class Study:
    def __init__(self, args, server: Server, llm, out: Path):
        self.args, self.server, self.llm, self.out = args, server, llm, out
        self.rng = random.Random(args.seed)
        self.start = date(YEAR, 1, 1)
        self.days = args.days
        set_study_days(args.days)
        self.window = timedelta(minutes=args.window_minutes)
        self.agents = {p.key: Agent(p, self) for p in PERSONAS}
        self.wakes: list = []
        # Turns schedule wakes from worker threads while the loop pops them.
        self.wake_lock = threading.Lock()
        self.seq = itertools.count()
        self.log_lock = threading.Lock()
        self.logf = open(out / "log.jsonl", "a")
        self.attending: dict[int, set[str]] = {}
        # When the group chat last woke each agent, to keep chatter from
        # waking everyone over and over.
        self.last_chat_wake: dict[str, datetime] = {}
        self.events: dict[int, dict] = {}
        self.warned: set[tuple[int, str]] = set()
        self.stats = {"turns": 0, "texts": 0, "group": 0, "emails": 0, "app_emails": 0, "pages": 0,
                      "errors": 0, "forms": 0, "cli": 0, "turn_failures": 0,
                      "empty_replies": 0}
        self.clock = datetime(YEAR, 1, 1, DAY_START, tzinfo=TZ)
        self.server_tick = self.clock
        self.day = -1
        self.started = time.time()

    # ---- the clock --------------------------------------------------------------------

    def now(self) -> datetime:
        """The simulated present: the start of the window being played."""
        return self.clock

    def schedule(self, key: str, when: datetime, reason: str):
        """Wake an agent at `when`, moved into waking hours if needed."""
        if when.hour < DAY_START:
            when = when.replace(hour=DAY_START, minute=self.rng.randint(0, 59))
        elif when.hour >= DAY_START + DAY_HOURS:
            when = (when + timedelta(days=1)).replace(hour=DAY_START, minute=self.rng.randint(10, 90) % 60)
        with self.wake_lock:
            heapq.heappush(self.wakes, (when, next(self.seq), key, reason))

    def record(self, kind: str, **kw):
        self._count_fact(kind, kw)
        kw = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in kw.items()}
        with self.log_lock:
            self.logf.write(json.dumps({"kind": kind, **kw}, ensure_ascii=False) + "\n")
            self.logf.flush()

    def _count_fact(self, kind: str, kw: dict):
        """Tallies what each person did, for the survey's factual recap (see
        `recap`): memory summaries drop things (Theo forgot his feed)."""
        if not hasattr(self, "facts"):
            self.facts: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
            self.first_seen: dict[tuple[str, str], str] = {}
        who = kw.get("who")
        if kind == "tool" and who:
            tool, result = kw.get("tool"), str(kw.get("result") or "")
            ok = result.startswith("[200]")
            fields = (kw.get("args") or {}).get("fields") or {}
            if tool == "submit_form" and ok and isinstance(fields, dict):
                if "response" in fields:
                    self.facts[who]["RSVPs sent"] += 1
                elif "content" in fields:
                    self.facts[who]["comments posted"] += 1
                elif "/sign-in" in result[:200] or "Check your email" in result:
                    self.facts[who]["sign-in emails asked for"] += 1
            elif tool == "subscribe":
                what = "feed (RSS/Atom)" if (kw.get("args") or {}).get("kind") == "feed" else "calendar"
                self.first_seen.setdefault((who, what), str(kw.get("at", ""))[:10])
            elif tool in ("open_url", "click_link") and ok:
                self.facts[who]["party-time pages opened"] += 1
        elif kind == "app_email":
            k = next((k for k, a in self.agents.items() if a.p.email in str(kw.get("to", ""))), None)
            if k:
                subject = str(kw.get("subject", ""))
                label = ("invitations" if subject.startswith("You're invited") else
                         "reminders" if subject.startswith(("Today", "Tomorrow")) else
                         "sign-in emails" if subject.startswith("Sign in") else
                         "change notices" if subject.startswith(("New ", "Cancelled", "Back on")) else "other")
                self.facts[k][f"emails from party-time: {label}"] += 1
        elif kind in ("attending", "went_offapp") and who:
            self.facts[who]["parties you went to"] += 1
        elif kind == "feed_news" and who:
            self.facts[who]["times your feed reader showed new party-time items"] += 1
        elif kind == "calendar_news" and who:
            self.facts[who]["times your calendar showed party-time changes"] += 1

    def recap(self, a: Agent) -> str:
        """What the phone's history says this person did all year."""
        f = getattr(self, "facts", {}).get(a.p.key, collections.Counter())
        subs = [f"{what} (since {day})" for (who, what), day in getattr(self, "first_seen", {}).items()
                if who == a.p.key]
        lines = [f"- Subscribed to: {', '.join(subs) if subs else 'nothing (no feed or calendar subscription)'}"]
        lines += [f"- {k}: {v}" for k, v in sorted(f.items())]
        return "\n".join(lines)

    # ---- setup ------------------------------------------------------------------------

    def setup(self):
        maya = P[ADMIN]
        self.server.init(maya.name, maya.email)
        self.server.start()
        first = datetime(YEAR, 1, 1, 8, tzinfo=TZ)
        csv = self.out / "friends.csv"
        csv.write_text("name,email\n" + "".join(f"{p.name},{p.email}\n" for p in PERSONAS if p.key != ADMIN))
        self.server.cli(first, f"guest import {csv}")
        csv.unlink()
        guests = {g["guest"]["name"]: g["guest"] for g in self.server.admin_get("/guests")}
        maya_link = guests[maya.name]["link"]
        # Guest ids stay put when people rename themselves or change email.
        self.guest_ids = {guests[p.name]["guest_id"]: p.key for p in PERSONAS}
        self.agents[ADMIN].journal.append(
            f"December: set up party-time on my home server (party-admin init), and imported the other eleven "
            f"as guests (party-admin guest import). My own link: {maya_link}")
        self.schedule(ADMIN, first + timedelta(hours=1),
                      "Day one of the study. Everyone else is imported in party-time but nobody has their "
                      "personal link yet; you meant to send them out today")
        for k, a in self.agents.items():
            p = a.p
            for ev in p.life:
                self.schedule(k, datetime(ev.when.year, ev.when.month, ev.when.day, 9, tzinfo=TZ), f"life: {ev.kind}")
            bday = date(YEAR, *p.birthday)
            plan = max(date(YEAR, 1, 2), bday - timedelta(days=28))
            self.schedule(k, datetime(plan.year, plan.month, plan.day, 19, tzinfo=TZ),
                          f"your birthday is {bday:%A, %B %-d}; do you want to do something for it?")
            if p.checks == "weekly":
                d = self.start + timedelta(days=(p.weekday - self.start.weekday()) % 7 or 7)
                while d < self.start + timedelta(days=self.days):
                    self.schedule(k, datetime(d.year, d.month, d.day, 19, 30, tzinfo=TZ),
                                  "your usual weekly catch-up on email and plans")
                    d += timedelta(days=7)
        for m, k in MONTH_HOSTS.items():
            nudge = date(YEAR, 1, 2) if m == 1 else date(YEAR, m - 1, 20)
            self.schedule(k, datetime(nudge.year, nudge.month, nudge.day, 18, tzinfo=TZ),
                          f"it's your turn to host the group's {_month(m)} party (this year: {SEASONAL_IDEAS[m]})")
        (self.out / "prompts").mkdir(exist_ok=True)
        for k, a in self.agents.items():
            (self.out / "prompts" / f"{k}.txt").write_text(a.system_prompt())

    # ---- the run ----------------------------------------------------------------------

    def run(self):
        end = datetime.combine(self.start + timedelta(days=self.days), datetime.min.time(), TZ)
        last_report = 0.0

        def take_turn(key: str, at: datetime, reasons: list[str]):
            a = self.agents[key]
            try:
                messages = a.turn(at, reasons)
                self.record("turn", who=key, at=at, reasons=reasons,
                            messages=[m for m in messages if m["role"] != "system"])
            except LLMError as e:
                self.stats["turn_failures"] += 1
                self.record("turn_failed", who=key, at=at, reasons=reasons, error=str(e))
            except Exception as e:
                self.stats["turn_failures"] += 1
                self.record("turn_failed", who=key, at=at, reasons=reasons, error=repr(e))
            finally:
                self.stats["turns"] += 1

        with ThreadPoolExecutor(max_workers=self.args.concurrency) as pool:
            while self.wakes and self.wakes[0][0] < end:
                t = self.wakes[0][0]
                # Cross midnight first: a new day schedules its own wakes,
                # some of which may come before `t`.
                if (t.date() - self.start).days > self.day:
                    self.day += 1
                    d = self.start + timedelta(days=self.day)
                    self.clock = max(self.clock, datetime.combine(d, datetime.min.time(), TZ))
                    self.new_day(d)
                    continue
                self.tick_server_clock(t)
                self.clock = max(self.clock, t)
                batch: dict[str, tuple[datetime, list[str]]] = {}
                while self.wakes and self.wakes[0][0] < self.clock + self.window:
                    with self.wake_lock:
                        when, _, key, reason = heapq.heappop(self.wakes)
                    if reason.startswith("_poll"):
                        # Feed and calendar apps poll for free; they only
                        # wake the agent when something's new.
                        (self.poll_feeds if reason == "_poll feed" else self.poll_calendars)(self.agents[key], when)
                        continue
                    a = self.agents[key]
                    ready = a.free_at + GLANCE_GAP * (1 + a.turns_today / 3)
                    if when < ready and not reason.startswith(URGENT) and key not in batch:
                        self.schedule(key, ready, reason)  # read with whatever else piles up
                        continue
                    first, reasons = batch.get(key, (when, []))
                    batch[key] = (min(first, when), reasons + [reason])
                if not batch:
                    continue
                futures = []
                for key, (when, reasons) in batch.items():
                    at = max(when, self.agents[key].free_at)
                    futures.append(pool.submit(take_turn, key, at, list(dict.fromkeys(reasons))))
                for f in futures:
                    f.result()
                self.notice_app_emails()
                if time.time() - last_report > 5:
                    last_report = time.time()
                    self.progress(self.clock, len(batch))
        self.progress(self.clock, 0)
        print("\n==> The year is over", file=sys.stderr)
        self.resolve_parties(self.start + timedelta(days=self.days - 1))

    def progress(self, now: datetime, in_flight: int):
        u = self.llm.usage()
        tokens = u.get("prompt_tokens", 0) + u.get("completion_tokens", 0)
        wall = time.time() - self.started
        print(f"\r{now:%a %b %d %I%p} day {self.day + 1}/{self.days}  {wall / 60:.0f}m elapsed  "
              f"turns {self.stats['turns']}  last batch {in_flight}  calls {u.get('calls', 0)}  tokens {tokens:,}  "
              f"texts {self.stats['texts']}  pages {self.stats['pages']}  failures {self.stats['turn_failures']}  empty {self.stats['empty_replies']}   ",
              end="", file=sys.stderr, flush=True)

    # ---- daily and hourly world ---------------------------------------------------------

    def new_day(self, d: date):
        for a in self.agents.values():
            a.turns_today = 0
        if self.day > 0:
            self.resolve_parties(d - timedelta(days=1))
        try:
            self.events = {e["id"]: e for e in self.server.admin_get("/events")}
        except Exception:
            pass
        for e in self.events.values():
            start = _local(e["starts_at"])
            hosts = self.host_keys(e)
            if start.date() == d:
                self.nudge_guests(e, start, hosts)
            if e["cancelled"]:
                continue
            if start.date() == d:
                for h in hosts:
                    self.schedule(h, start.replace(hour=max(DAY_START, start.hour - 6)),
                                  f"you're hosting \"{e['title']}\" today at {start:%-I:%M %p}")
            if start.date() == d + timedelta(days=2) and (e["id"], "complication") not in self.warned:
                self.warned.add((e["id"], "complication"))
                roll = self.rng.random()
                if OUTDOORS.search(e["location"] + " " + e["title"]) and roll < 0.25:
                    news = (f"The forecast for {start:%A} looks bad: thunderstorms all afternoon and evening, right "
                            f"when \"{e['title']}\" is planned at {e['location']}.")
                elif roll < 0.06:
                    news = f"You've come down with a nasty flu, two days before \"{e['title']}\"."
                else:
                    news = None
                if news:
                    for h in hosts:
                        self.agents[h].deliver(Message("news", "life", datetime(d.year, d.month, d.day, 9, tzinfo=TZ), news))
                        self.schedule(h, datetime(d.year, d.month, d.day, 9, tzinfo=TZ), "life: something came up")
                    self.record("complication", event=e["title"], news=news)
        if self.day == max(0, self.days - SURVEY_NOTICE_DAYS):
            end = self.start + timedelta(days=self.days - 1)
            for k in self.agents:
                self.agents[k].deliver(Message(
                    "news", "study", datetime(d.year, d.month, d.day, 9, tzinfo=TZ),
                    f"A note from the study: the end-of-study survey about party-time comes on {end:%A, %B %-d}. "
                    "It's from the study team, not something the app sends."))
        for k, a in self.agents.items():
            for ev in a.p.life:
                if ev.when == d:
                    if ev.kind in ("new phone", "lost phone"):
                        a.browsers["phone"].reset()
                        a.browsers["phone"].keychain.clear()
                        if ev.kind == "new phone":
                            a.texts.clear()
                    if ev.kind == "new laptop":
                        a.browsers["laptop"] = Browser(self.server, f"{k}-laptop")
                    a.deliver(Message("news", "life", datetime(d.year, d.month, d.day, 9, tzinfo=TZ), ev.told))
            # A feed reader shows what's new when its owner opens it, so polls
            # follow their habits. A calendar app syncs subscriptions on its own
            # every few hours (and pops up today's reminders).
            if a.feeds:
                for h in a.p.feed_hours:
                    self.schedule(k, datetime(d.year, d.month, d.day, h, self.rng.randint(0, 59), tzinfo=TZ),
                                  "_poll feed")
            if a.calendars:
                for h in CALENDAR_SYNC_HOURS:
                    self.schedule(k, datetime(d.year, d.month, d.day, h, self.rng.randint(0, 59), tzinfo=TZ),
                                  "_poll calendar")

    def nudge_guests(self, e: dict, start: datetime, hosts: list[str]):
        """People who said yes or maybe remember the party on the day. That
        includes cancelled parties: whether they heard is what's tested."""
        try:
            rows = self.server.admin_get(f"/events/{e['id']}/rsvps")
        except Exception:
            return
        for row in rows:
            key = self.guest_ids.get(row["guest"]["guest_id"])
            if key and key not in hosts and row.get("response") in ("yes", "maybe"):
                self.schedule(key, start - timedelta(hours=3),
                              f"you said {row['response']} to \"{e['title']}\", and it's today")

    def poll_feeds(self, a: Agent, now: datetime):
        fresh = []
        for url in list(a.feeds):
            for eid, title, summary, posted in self.feed_entries(url):
                if eid not in a.seen_feed:
                    a.seen_feed.add(eid)
                    when = f" (posted {stamp(posted)})" if posted else ""
                    fresh.append(f"{title}{when}" + (f": {summary}" if summary else ""))
        if fresh:
            self.record("feed_news", who=a.p.key, at=now, items=len(fresh))
            a.deliver(Message("news", "feed", now, "You opened your RSS reader; new party-time items since you "
                              "last looked:\n    " + "\n    ".join(fresh)))
            self.schedule(a.p.key, now, "your RSS reader shows new party-time items")

    def poll_calendars(self, a: Agent, now: datetime):
        changes, today = [], []
        for url in list(a.calendars):
            for uid, sig, summary, start in self.calendar_events(url):
                old = a.seen_calendar.get(uid)
                if old is None:
                    changes.append(f"new: {summary} ({start})")
                elif old != sig:
                    changes.append(f"changed: {summary} ({start})")
                a.seen_calendar[uid] = sig
                if start.startswith(now.strftime("%a %b %-d")) and (uid, now.date().isoformat()) not in self.warned:
                    self.warned.add((uid, now.date().isoformat()))
                    today.append(f"{summary} at {start}")
        if changes:
            self.record("calendar_news", who=a.p.key, at=now, items=len(changes))
            a.deliver(Message("news", "calendar", now, "Your calendar app synced party-time: " + "; ".join(changes)))
            self.schedule(a.p.key, now, "your calendar app shows party-time changes")
        if today:
            a.deliver(Message("news", "calendar", now, "Calendar reminder for today: " + "; ".join(today)))
            self.schedule(a.p.key, now, "a calendar reminder popped up")

    def feed_entries(self, url: str) -> list[tuple[str, str, str, datetime | None]]:
        try:
            body = urllib.request.urlopen(url, timeout=10).read()
            root = ET.fromstring(body)
        except Exception:
            return []
        ns = {"a": "http://www.w3.org/2005/Atom"}
        out = []
        for e in root.findall("a:entry", ns):
            eid = (e.findtext("a:id", "", ns) or "") + (e.findtext("a:updated", "", ns) or "")
            summary = " ".join(re.sub("<[^>]+>", " ", e.findtext("a:summary", "", ns) or
                                      e.findtext("a:content", "", ns) or "").split())
            try:
                posted = datetime.fromisoformat((e.findtext("a:updated", "", ns) or "").replace("Z", "+00:00"))
                posted = posted.astimezone(TZ)
            except ValueError:
                posted = None
            out.append((eid, e.findtext("a:title", "", ns) or "", summary, posted))
        return out

    def calendar_events(self, url: str) -> list[tuple[str, str, str, str]]:
        try:
            text = urllib.request.urlopen(url, timeout=10).read().decode("utf-8", "replace")
        except Exception:
            return []
        text = re.sub(r"\r?\n[ \t]", "", text)
        out = []
        for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
            props = {}
            for line in block.strip().splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    props[k.split(";")[0]] = v
            when = props.get("DTSTART", "")
            try:
                start = datetime.strptime(when[:15], "%Y%m%dT%H%M%S")
                if when.endswith("Z"):
                    start = start.replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ)
                shown = start.strftime("%a %b %-d %-I:%M %p")
            except ValueError:
                shown = when
            summary = props.get("SUMMARY", "").replace("\\,", ",")
            status = props.get("STATUS", "")
            if status == "CANCELLED":
                summary += " (CANCELLED)"
            out.append((props.get("UID", summary), "|".join([when, summary, props.get("LOCATION", ""), status]),
                        summary, shown))
        return out

    def check_subscription(self, kind: str, url: str) -> bool:
        if kind not in ("feed", "calendar") or not url.startswith(self.server.base):
            return False
        return bool(self.feed_entries(url) if kind == "feed" else self.calendar_events(url)) or \
            _status(url) == 200

    def prime_subscription(self, a: Agent, kind: str, url: str):
        if kind == "feed":
            a.seen_feed.update(eid for eid, _, _, _ in self.feed_entries(url))
        else:
            for uid, sig, _, _ in self.calendar_events(url):
                a.seen_calendar[uid] = sig

    # ---- people ---------------------------------------------------------------------

    def resolve_people(self, to: str) -> tuple[list[str], list[str]]:
        keys, unknown = [], []
        for name in re.split(r"[,&]| and ", to):
            n = name.strip().lower().split(" ")[0] if name.strip() else ""
            if not n:
                continue
            k = next((k for k, a in self.agents.items() if a.p.first.lower() == n or k == n), None)
            (keys if k else unknown).append(k or name.strip())
        return list(dict.fromkeys(keys)), unknown

    def lag(self, hours: float) -> timedelta:
        return timedelta(hours=min(hours * 3, max(0.05, self.rng.expovariate(1 / max(hours, 0.05)))))

    def text(self, sender: Agent, key: str, body: str, at: datetime):
        if key == sender.p.key:
            return
        r = self.agents[key]
        r.deliver(Message("text", sender.p.first, at, body))
        sender.texts.setdefault(r.p.first, []).append(Message("text", "you", at, body))
        self.schedule(key, at + self.lag(r.p.text_lag_hours), f"a text from {sender.p.first}")
        self.stats["texts"] += 1
        self.record("text", at=at, sender=sender.p.key, to=key, body=body)

    def group_text(self, sender: Agent, body: str, at: datetime):
        sender.texts.setdefault("group", []).append(Message("group", "you", at, body))
        for k, r in self.agents.items():
            if k == sender.p.key:
                continue
            r.deliver(Message("group", sender.p.first, at, body))
            # People mostly read the group chat; a busy thread doesn't make
            # everyone pick up their phone again and again. Unread messages
            # wait for their next look.
            mentioned = re.search(rf"\b{re.escape(r.p.first)}\b", body, re.I)
            last = self.last_chat_wake.get(k)
            if mentioned:
                if last and at - last < timedelta(hours=1):
                    continue
                when = at + self.lag(r.p.text_lag_hours)
            else:
                if (last and at - last < timedelta(hours=8)) or self.rng.random() >= 0.15:
                    continue
                when = at + self.lag(r.p.text_lag_hours * 3)
            self.last_chat_wake[k] = when
            self.schedule(k, when, f"the group chat ({sender.p.first})")
        self.stats["group"] += 1
        self.record("group_text", at=at, sender=sender.p.key, body=body)

    def email(self, sender: Agent, to: str, subject: str, body: str, at: datetime) -> list[str]:
        sent = []
        for part in re.split(r"[,;]", to):
            addr = part.strip().strip("<>").lower()
            if not addr:
                continue
            k = next((k for k, a in self.agents.items() if addr in (a.p.email, a.p.first.lower(), k)), None)
            if k:
                r = self.agents[k]
                r.deliver(Message("email", f"{sender.p.name} <{sender.p.email}>", at, body, subject))
                self.schedule(k, at + timedelta(days=min(r.p.email_lag_days * 3,
                                                          self.rng.expovariate(1 / r.p.email_lag_days))),
                              f"an email from {sender.p.first}")
                sent.append(r.p.email)
            elif "@" in addr:
                sent.append(addr)  # someone outside the study
        self.stats["emails"] += 1
        self.record("email", at=at, sender=sender.p.key, to=to, subject=subject, body=body)
        return sent

    def notice_app_emails(self):
        for msg in self.server.take_outbox():
            to = str(msg["To"] or "").lower()
            k = next((k for k, a in self.agents.items() if a.p.email in to), None)
            body = msg.get_content() if not msg.is_multipart() else msg.get_body(("plain",)).get_content()
            self.record("app_email", to=to, subject=str(msg["Subject"]), body=body, at=self.now())
            self.stats["app_emails"] += 1
            if k:
                r, at = self.agents[k], self.now()
                r.deliver(Message("email", str(msg["From"]), at, body, str(msg["Subject"])))
                self.schedule(k, at + timedelta(days=min(r.p.email_lag_days, self.rng.expovariate(2 / r.p.email_lag_days))),
                              "an email from party-time")

    def take_own_emails(self, a: Agent, at: datetime, waiting: bool) -> list[Message]:
        """Emails to `a` that their own action just set off, delivered in the
        same turn (shown in the tool result and kept for check_email, not
        repeated as new next turn). The app sends in the background, so when
        the page said one is on its way, give it a moment to land."""
        msgs = []
        for _ in range(20 if waiting else 1):
            msgs = self.server.take_outbox(to=a.p.email)
            if msgs or not waiting:
                break
            time.sleep(0.1)
        out = []
        for msg in msgs:
            body = msg.get_content() if not msg.is_multipart() else msg.get_body(("plain",)).get_content()
            self.record("app_email", to=a.p.email, subject=str(msg["Subject"]), body=body, at=at, in_turn=True)
            self.stats["app_emails"] += 1
            m = Message("email", str(msg["From"]), at, body, str(msg["Subject"]))
            with a.lock:
                a.emails.append(m)
            out.append(m)
        return out

    def tick_server_clock(self, to: datetime):
        """A real server's clock runs all the time; the simulated one only
        moves when someone visits. Step it hourly up to `to`, so reminders
        and batched change emails go out when they would for real."""
        while self.server_tick + timedelta(hours=1) <= to:
            self.server_tick += timedelta(hours=1)
            self.clock = max(self.clock, self.server_tick)
            try:
                self.server.set_clock(self.server_tick)
            except Exception:
                continue
            self.notice_app_emails()

    def app_view(self, a: Agent, page: str, at: datetime, submitted: str | None = None, fields=None):
        m = re.match(r"\[(\d+)\]", page)
        status = int(m.group(1)) if m else 0
        self.stats["pages"] += 1
        if submitted:
            self.stats["forms"] += 1
        if status >= 400 or status == 0:
            self.stats["errors"] += 1
        self.record("page", who=a.p.key, at=at, status=status, head=page.splitlines()[0] if page else "",
                    submitted=submitted)

    # ---- parties ----------------------------------------------------------------------

    def host_keys(self, e: dict) -> list[str]:
        return [k for k, a in self.agents.items() if a.p.name in e.get("hosts", [])]

    def go_to_party(self, a: Agent, name: str, at: datetime) -> str:
        try:
            self.events = {e["id"]: e for e in self.server.admin_get("/events")}
        except Exception:
            pass
        # Today's parties match loosely; a party on another day only when the
        # name is unmistakable (going on the wrong day is a real mistake, but
        # most "misses" were plans made by text that the app never knew about).
        today = {e["title"].lower(): e for e in self.events.values() if _local(e["starts_at"]).date() == at.date()}
        other = {e["title"].lower(): e for e in self.events.values() if e["title"].lower() not in today}
        e = _match(name, today, 0.4, loose=True) or _match(name, other, 0.85)
        if e is None:
            self.record("went_offapp", who=a.p.key, at=at, party=name)
            return (f"You head out to {name}. (It isn't a party-time event, so the app has nothing to say about "
                    "it; you'll remember who was there.)")
        start = _local(e["starts_at"])
        where = e["location"] or "the host's place"
        if e["cancelled"]:
            result = f"You get to {where}. Lights off, nobody's there: \"{e['title']}\" was called off."
            self.record("showed_up_cancelled", who=a.p.key, at=at, event=e["title"])
        elif start.date() != at.date():
            result = (f"You get to {where}. Nobody's there. (\"{e['title']}\" is on "
                      f"{start:%A, %B %-d}, not today.)")
            self.record("showed_up_wrong_day", who=a.p.key, at=at, event=e["title"], starts=e["starts_at"])
        else:
            self.attending.setdefault(e["id"], set()).add(a.p.key)
            result = f"You head to \"{e['title']}\" at {where} for {start:%-I:%M %p}. You'll remember who was there."
            self.record("attending", who=a.p.key, at=at, event=e["title"])
        return result

    def resolve_parties(self, d: date):
        for e in self.events.values():
            if _local(e["starts_at"]).date() != d or e["cancelled"]:
                continue
            came = sorted(self.attending.get(e["id"], set()) | set(self.host_keys(e)))
            names = ", ".join(self.agents[k].p.first for k in came) or "only the hosts"
            for k in came:
                self.agents[k].journal.append(f"{d:%a %b %-d}: went to \"{e['title']}\". Also there: {names}.")
            self.record("party", event=e["title"], date=d.isoformat(), attended=came)

    # ---- the survey ---------------------------------------------------------------------

    def survey(self) -> list[dict]:
        results = []

        end = self.start + timedelta(days=self.days - 1)

        def one(a: Agent):
            memory = (f"Your summary of earlier in the year: {a.summary}\n\n" if a.summary else "") + \
                     "Your diary:\n" + "\n".join(f"- {e}" for e in a.journal)
            ask = SURVEY_PROMPT.format(sus="\n".join(f"{i + 1}. {s}" for i, s in enumerate(SUS_ITEMS)),
                                       tasks="\n".join(f"- {k}: {v}" for k, v in TASK_ITEMS.items()))
            memory += ("\n\nFacts from your phone's history this year (your memory is fuzzier than this; where they "
                       "disagree, trust these):\n" + self.recap(a))
            messages = [{"role": "system", "content": group_description() + "\n\n" + persona_card(a.p)},
                        {"role": "user", "content": f"It's {end:%A, %B %-d}, the last day of the study.\n\n"
                                                    f"{memory}\n\n{ask}"}]
            for attempt in range(3):
                try:
                    # A retry asks for less reasoning, in case thinking used up the reply.
                    msg = self.llm.chat(messages, json_mode=attempt == 0, max_tokens=8000, who=f"{a.p.key}-survey",
                                        reasoning_effort=None if attempt == 0 else "low")
                    data = _json(msg.get("content") or "")
                    data["sus_score"] = _sus(data.get("sus", []))
                    return {"who": a.p.key, "name": a.p.name, "turns": a.turns, **data}
                except (LLMError, ValueError) as e:
                    err = str(e)
            return {"who": a.p.key, "name": a.p.name, "error": err}

        with ThreadPoolExecutor(max_workers=self.args.concurrency) as pool:
            results = list(pool.map(one, self.agents.values()))
        return results


SUS_ITEMS = [
    "I think that I would like to use this system frequently.",
    "I found the system unnecessarily complex.",
    "I thought the system was easy to use.",
    "I think that I would need the support of a technical person to be able to use this system.",
    "I found the various functions in this system were well integrated.",
    "I thought there was too much inconsistency in this system.",
    "I would imagine that most people would learn to use this system very quickly.",
    "I found the system very cumbersome to use.",
    "I felt very confident using the system.",
    "I needed to learn a lot of things before I could get going with this system.",
]
TASK_ITEMS = {
    "notice": "I found out about new invitations in time.",
    "rsvp": "Responding to an invitation was quick and easy.",
    "who": "I knew who else was coming.",
    "comments": "Comments were a good way to ask the host questions.",
    "trust": "I trust that only invited people can see our events.",
    "access": "I never had trouble getting into the site.",
    "host": "Hosting a party through the site was easy (skip with null if you never hosted).",
    "changes": "When a party was cancelled or moved, I found out in time (null if it never came up).",
}
SURVEY_PROMPT = """The researchers' end-of-study survey about party-time. Answer as yourself, from what you actually \
remember (it's fine to be blunt, unfair, funny, or to say you barely used it). Reply with only a JSON object:

{{"sus": [ten integers 1-5, one per statement below, 1 = strongly disagree, 5 = strongly agree],
 "tasks": {{"notice": 1-5, "rsvp": 1-5, "who": 1-5, "comments": 1-5, "trust": 1-5, "access": 1-5,
           "host": 1-5 or null, "changes": 1-5 or null}},
 "nps": 0-10 (how likely you'd recommend party-time to a friend who organizes things),
 "liked": [things you liked, in your own words],
 "disliked": [things that annoyed you or went wrong],
 "wish": [what you'd change],
 "story": "a paragraph, in your own voice, about your year with the app and the group",
 "quote": "one sentence the researchers could put on a slide"}}

SUS statements:
{sus}

Task statements:
{tasks}
"""


def _match(name: str, titles: dict, cutoff: float, loose: bool = False) -> dict | None:
    """The event whose title best matches `name`; `loose` also accepts shared words."""
    match = difflib.get_close_matches(name.lower(), list(titles), n=1, cutoff=cutoff)
    if not match and loose:
        words = set(re.findall(r"\w+", name.lower())) - {"the", "a", "party", "s"}
        scored = sorted(titles, key=lambda t: -len(words & set(re.findall(r"\w+", t))))
        match = scored[:1] if scored and words & set(re.findall(r"\w+", scored[0])) else []
    return titles[match[0]] if match else None


def _sus(values) -> float | None:
    try:
        v = [int(x) for x in values][:10]
    except (TypeError, ValueError):
        return None
    if len(v) != 10:
        return None
    return sum((x - 1) if i % 2 == 0 else (5 - x) for i, x in enumerate(v)) * 2.5


def _json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON in the reply")
    return json.loads(m.group(0))


def _local(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=TZ)


def _status(url: str) -> int:
    try:
        return urllib.request.urlopen(url, timeout=10).status
    except Exception:
        return 0


def _month(m: int) -> str:
    return date(YEAR, m, 1).strftime("%B")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def party_commit(repo: Path) -> dict:
    """Which party-time commit this run tests (the reports' site names runs by it)."""
    try:
        out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%H%n%s"], capture_output=True,
                             text=True, check=True).stdout.splitlines()
        dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, check=True).stdout.strip()
        return {"party_commit": out[0], "party_subject": out[1], "party_dirty": str(bool(dirty))}
    except (OSError, subprocess.CalledProcessError, IndexError):
        return {}


# ---- the report -------------------------------------------------------------------------

def write_report(out: Path, study: Study, survey: list[dict], usage: dict, wall: float):
    ok = [r for r in survey if "sus" in r]
    sus = [r["sus_score"] for r in ok if r.get("sus_score") is not None]
    nps = [int(r["nps"]) for r in ok if isinstance(r.get("nps"), (int, float))]
    promoters = sum(1 for n in nps if n >= 9)
    detractors = sum(1 for n in nps if n <= 6)
    lines = [
        f"# party-time: {study.days} days with 12 agents" if study.days < 365 else "# party-time: a year with 12 agents", "",
        f"Model `{usage.get('model')}`, {study.days} simulated days in {wall / 60:.0f} minutes "
        f"({study.args.window_minutes:g}-minute windows), seed {study.args.seed}.", "",
        "## Numbers", "",
        f"- Turns: {study.stats['turns']} ({study.stats['turn_failures']} failed); LLM calls {usage.get('calls', 0)}, "
        f"tokens {usage.get('prompt_tokens', 0):,} in / {usage.get('completion_tokens', 0):,} out, "
        f"retries {usage.get('retries', 0)} {usage.get('retry_reasons') or ''}",
        f"- Texts {study.stats['texts']}, group-chat messages {study.stats['group']}, personal emails "
        f"{study.stats['emails']}, emails from the app {study.stats['app_emails']}",
        f"- Pages viewed {study.stats['pages']}, forms submitted {study.stats['forms']}, error pages "
        f"{study.stats['errors']}",
        f"- Mean SUS {sum(sus) / len(sus):.1f} (n={len(sus)})" if sus else "- No SUS scores",
        f"- NPS {round(100 * (promoters - detractors) / len(nps))} (n={len(nps)})" if nps else "- No NPS",
        "", "## Survey responses", "",
    ]
    for r in survey:
        lines.append(f"### {r['name']}")
        if "error" in r:
            lines += [f"_No response: {r['error']}_", ""]
            continue
        lines.append(f"SUS {r.get('sus_score')}, NPS {r.get('nps')}, {r.get('turns')} turns. "
                     f"Tasks: {json.dumps(r.get('tasks'))}")
        if r.get("quote"):
            lines.append(f"> {r['quote']}")
        lines.append("")
        for k in ("liked", "disliked", "wish"):
            items = r.get(k) or []
            if items:
                lines.append(f"**{k.capitalize()}:** " + " / ".join(str(x) for x in items))
        if r.get("story"):
            lines += ["", str(r["story"])]
        lines.append("")
    (out / "report.md").write_text("\n".join(lines))


# ---- entry point --------------------------------------------------------------------------

def main(argv=None):
    here = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description="A year of party-time, lived by 12 LLM agents.")
    ap.add_argument("--repo", type=Path, default=here.parent / "mashton.party", help="the party-time checkout")
    ap.add_argument("--binary", type=Path, help="a party-time built with --features sim-clock (default: build one)")
    ap.add_argument("--out", type=Path, help="run directory (default: runs/<timestamp>)")
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--window-minutes", type=float, default=60.0,
                    help="agents waking within this much simulated time act in parallel")
    ap.add_argument("--model", help="model id (see --list-models)")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    ap.add_argument("--temperature", type=float, default=0.9)
    ap.add_argument("--reasoning-effort", default="",
                    help="passed to reasoning models if set (low, medium, high); default: the model's own")
    ap.add_argument("--concurrency", type=int, default=6, help="LLM requests in flight at once")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--app-email", choices=["on", "off"], default="on",
                    help="party-time sends email (to the agents' inboxes)")
    ap.add_argument("--server-setting", action="append", default=[], metavar="PARTY_X=VALUE",
                    help="a server setting, as party-time init writes them to party-time.env (repeatable)")
    ap.add_argument("--stub", action="store_true", help="no LLM: canned behavior, to test the harness")
    ap.add_argument("--list-models", action="store_true")
    args = ap.parse_args(argv)

    if args.list_models:
        llm = LLM(args.base_url, read_key(args.key_file), "", 0, 1)
        print("\n".join(sorted(m for m in llm.models() if m)))
        return
    out = (args.out or here / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")).resolve()
    out.mkdir(parents=True, exist_ok=False)
    binary = args.binary
    if binary is None:
        target = here / ".build"
        print(f"==> Building party-time (sim-clock) from {args.repo}", file=sys.stderr)
        subprocess.run(["cargo", "build", "--features", "sim-clock", "--target-dir", str(target)],
                       cwd=args.repo, check=True)
        binary = target / "debug" / "party-time"
    if args.stub:
        llm = StubLLM(args.seed)
    else:
        if not args.model:
            raise SystemExit("--model is required (try --list-models)")
        llm = LLM(args.base_url, read_key(args.key_file), args.model, args.temperature, args.concurrency,
                  out / "usage.jsonl", reasoning_effort=args.reasoning_effort)
    config = {k: str(v) for k, v in vars(args).items()}
    config.update(party_commit(args.repo))
    # When it really ran (the study's own dates are all simulated), so the
    # reports site can put the newest run first.
    config["started"] = _utc_now()
    (out / "config.json").write_text(json.dumps(config, indent=2))
    settings = {}
    for kv in args.server_setting:
        k, sep, v = kv.partition("=")
        if not sep or not k.startswith("PARTY_"):
            ap.error(f"--server-setting wants PARTY_NAME=value, not {kv!r}")
        settings[k] = v
    server = Server(binary.resolve(), args.repo.resolve(), out, app_email=args.app_email == "on", settings=settings)
    study = Study(args, server, llm, out)
    started = time.time()
    try:
        study.setup()
        print(f"==> {args.days} days, event-driven ({args.window_minutes:g}-minute windows); log in {out}",
              file=sys.stderr)
        study.run()
        print("==> Survey", file=sys.stderr)
        responses = study.survey()
        (out / "survey.json").write_text(json.dumps(responses, indent=2, ensure_ascii=False))
        usage = llm.usage()
        (out / "stats.json").write_text(json.dumps({**study.stats, **usage}, indent=2))
        config["finished"] = _utc_now()
        (out / "config.json").write_text(json.dumps(config, indent=2))
        write_report(out, study, responses, usage, time.time() - started)
        print(f"==> Report: {out / 'report.md'}", file=sys.stderr)
        print(f"==> {P[RESEARCHER].first} is writing the presentation", file=sys.stderr)
        try:
            print(f"==> Presentation: {present(out, llm, responses, stub=args.stub)}", file=sys.stderr)
        except Exception as e:  # the run's data is safe; ./present.py can try again
            print(f"==> No presentation ({e}); try ./present.py {out}", file=sys.stderr)
        print(f"==> {P[AUDITOR].first} is writing the audit report", file=sys.stderr)
        try:
            print(f"==> Audit report: {audit(out, llm, responses, stub=args.stub)}", file=sys.stderr)
        except Exception as e:  # ./audit.py can try again
            print(f"==> No audit report ({e}); try ./audit.py {out}", file=sys.stderr)
        print(f"==> {P[ADMIN].first} is writing the operations report", file=sys.stderr)
        try:
            print(f"==> Operations report: {ops_report(out, llm, responses, stub=args.stub)}", file=sys.stderr)
        except Exception as e:  # ./ops.py can try again
            print(f"==> No operations report ({e}); try ./ops.py {out}", file=sys.stderr)
    finally:
        server.stop()
