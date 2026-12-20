"""The admin's year-end operations report.

Maya runs party-time all year: she installs it, adds people, answers their
questions and fixes what breaks, logging it with ops_note as she goes. After
the survey (and after Kenji's audit, which she answers) she gets her notes,
what the server's logs show, the messages people sent her directly and the
survey, and writes the report's content as JSON. Numbers come from the data,
quotes are checked against what people actually wrote, and ops.html turns it
into a report page in one file.
"""

from __future__ import annotations

import collections
import json
import re
from pathlib import Path

from .personas import ADMIN, AUDITOR, P, PERSONAS, group_description, persona_card
from .present import check_quotes, load_log

HERE = Path(__file__).resolve().parent
OPS_KINDS = ("incident", "support", "change", "idea")

ASK = """The study is over. Write your year-end operations report on party-time, as the person who runs it.

Below are your ops notes from the year, what the server's logs show, the admin commands you ran, the messages \
people sent you directly, what everyone said in the survey, and {kenji}'s audit findings. Write it the way you'd \
write a service review at the hospital, for the group: how the service did, what broke and why, what people \
needed help with and what would let them help themselves, what you changed, your answer to each audit finding, \
and a plan for next year where every item says how you'll know it worked. Judge things by how many people they \
hit and how badly, not by who complained loudest. No blame: describe what the app or the setup did. Quotes must \
be words people actually wrote or texted, copied exactly. Numbers must come from the logs below. Plain language.

Reply with only a JSON object:
{{"title": "the report's title",
 "subtitle": "one line under it",
 "health": "healthy" | "needs attention" | "struggling",
 "health_reason": "one sentence: why",
 "summary": ["3 to 5 short sentences: the short version"],
 "service": "one or two sentences: what ran, where, and for whom",
 "incidents": [{{"title": "what broke, as people saw it", "when": "date or period", "impact": "who it hit and how",
                "cause": "why it happened, as best you know", "fix": "what was done or should be",
                "status": "resolved" | "open"}}],
 "support": [{{"theme": "what people needed help with", "who": ["first names"], "times": a number,
              "handled": "how you handled it", "self_service": "what would let them do it themselves",
              "evidence": [{{"quote": "exact words", "who": "first name"}} or {{"observation": "what you saw"}}]}}],
 "changes": [{{"what": "a change you made to the service or its settings", "why": "the reason"}}],
 "audit_response": [{{"finding": "{kenji}'s finding, by its ID and title", "decision": "fix now" | "next release" |
                     "later" | "accept", "plan": "what you'll do, or why you accept the risk"}}],
 "plan": [{{"item": "what to improve", "why": "the problem it solves", "measure": "how you'll know it worked",
           "priority": "high" | "medium" | "low"}}],
 "went_well": ["things that worked, one sentence each"],
 "closing": "one sentence to end on"}}

At most 8 incidents, 8 support themes and 10 plan items; leave a list empty if there's nothing for it.

{materials}"""


def numbers(rows: list[dict]) -> dict:
    """The service's facts, counted here so the model can't misstate them."""
    pages = [r for r in rows if r["kind"] == "page"]
    status = collections.Counter(r.get("status", 200) // 100 for r in pages)
    errors = collections.Counter()
    for r in pages:
        if r.get("status", 200) >= 400:
            errors[re.sub(r"/[0-9a-f]{16,}", "/…", r["head"].split(" — ")[0])] += 1
    emails = [r for r in rows if r["kind"] == "app_email"]

    def kind(subject: str) -> str:
        s = subject.lower()
        for word, name in (("sign in", "sign-in links"), ("invited", "invitations"), ("replied", "replies"),
                           ("news from", "announcements"), ("reminder", "reminders"), ("digest", "digests"),
                           ("confirm", "email confirmations")):
            if word in s:
                return name
        return "changes and other"
    cli = [r for r in rows if r["kind"] == "cli"]
    commands = collections.Counter((str(r.get("command", "")).split() + ["", ""])[1] or "(none)" for r in cli)
    direct = [r for r in rows if r["kind"] in ("text", "email") and r.get("to") == ADMIN]
    days = sorted({r["at"][:10] for r in rows if r.get("at")})
    return {
        "days": len(days),
        "people": len({r.get("who") for r in pages if r.get("who")}),
        "page_views": len(pages),
        "ok_pages": status.get(2, 0) + status.get(3, 0),
        "client_errors": status.get(4, 0),
        "server_errors": status.get(5, 0),
        # Status 0: the page never loaded (no answer, a bad address).
        "unreachable": status.get(0, 0),
        "errors": [{"page": p, "times": n} for p, n in errors.most_common(10)],
        "app_emails": len(emails),
        "emails_by_kind": dict(collections.Counter(kind(str(r.get("subject", ""))) for r in emails).most_common()),
        "admin_commands": len(cli),
        "commands_by_name": dict(commands.most_common()),
        "snapshots": sum("snapshot" in str(r.get("command", "")) for r in cli),
        "messages_to_admin": len(direct),
        "notes_logged": sum(1 for r in rows if r["kind"] == "ops_note"),
    }


def materials(survey: list[dict], rows: list[dict], nums: dict, audit: dict | None) -> str:
    notes = [r for r in rows if r["kind"] == "ops_note"]
    out = ["## Your ops notes, in the order you logged them"]
    out += [f"- {n['at'][:10]} [{n.get('type')}] {n.get('title')}: {n.get('what')} (you did: {n.get('action')})"
            for n in notes] or ["(none: you didn't log any, so lean on the logs and messages below)"]
    out += ["",
            "## What the server's logs show",
            f"- {nums['days']} days, {nums['people']} people using the site, {nums['page_views']} page views",
            f"- {nums['ok_pages']} pages served fine, {nums['client_errors']} refused or not found (4xx), "
            f"{nums['server_errors']} server errors (5xx), {nums['unreachable']} that never loaded (no answer or "
            "a bad address)",
            "- Error pages (page, times): " + ("; ".join(f"{e['page']} ×{e['times']}" for e in nums["errors"]) or "none"),
            f"- {nums['app_emails']} emails from the app: "
            + (", ".join(f"{n} {k}" for k, n in nums["emails_by_kind"].items()) or "none"),
            f"- {nums['admin_commands']} admin commands run: "
            + (", ".join(f"{k} ×{n}" for k, n in nums["commands_by_name"].items()) or "none")
            + f"; {nums['snapshots']} backups (snapshots)",
            "",
            "## Admin commands you ran"]
    out += [f"- {r['at'][:16]} `{r.get('command')}`" for r in rows if r["kind"] == "cli"][:40] or ["(none)"]
    out += ["", "## Messages people sent you directly"]
    direct = [r for r in rows if r["kind"] in ("text", "email") and r.get("to") == ADMIN]
    out += [f"- {r['at'][:16]} {P[r['sender']].first if r['sender'] in P else r['sender']} ({r['kind']}): "
            + str(r.get("body", "")).replace("\n", " ")[:600] for r in direct][:40] or ["(none)"]
    out += ["", "## What people said in the survey (1-5 scores)"]
    for r in survey:
        if "error" in r:
            continue
        t = r.get("tasks") or {}
        out.append(f"- {r['name']}: " + ", ".join(f"{k} {v}" for k, v in t.items())
                   + ". Disliked: " + " / ".join(map(str, r.get("disliked") or []))
                   + ". Wished: " + " / ".join(map(str, r.get("wish") or [])))
    out += ["", f"## {P[AUDITOR].first}'s audit findings (answer each in audit_response)"]
    findings = (audit or {}).get("report", {}).get("findings") or []
    out += [f"- {f.get('id')} [{f.get('severity')}] {f.get('title')}: {f.get('recommendation')}" for f in findings] \
        or ["(no audit report this run)"]
    return "\n".join(out)


def settings(cfg: dict) -> str:
    """How the site was set up this run, from the run's config."""
    extra = cfg.get("server_setting") or "[]"
    return ("## How you set the site up\n"
            f"- Outgoing email: {cfg.get('app_email', 'unknown')}\n"
            f"- Settings (party-time.env): {extra}\n"
            "- Before you plan something, check the changelog: if the app already does it, the fix is "
            "telling people where it is (or changing a setting), not building it.")


def _repo(cfg: dict) -> Path:
    """The party-time checkout the run used, or the usual sibling checkout."""
    for p in (cfg.get("repo"), str(HERE.parent.parent / "mashton.party")):
        if p and (Path(p) / "CHANGELOG.md").exists():
            return Path(p)
    return HERE.parent.parent / "mashton.party"


def stub_report() -> dict:
    return {"title": "party-time: the year in operations", "subtitle": "Stub run: canned content",
            "health": "healthy", "health_reason": "Stub.", "summary": ["Made without a model, to test the pipeline."],
            "service": "None.", "incidents": [], "support": [], "changes": [], "audit_response": [],
            "plan": [{"item": "Run it for real", "why": "Stub.", "measure": "A real report.", "priority": "low"}],
            "went_well": ["The pipeline ran."], "closing": "Thanks."}


def ops_report(run: Path, llm, survey: list[dict] | None = None, stub: bool = False) -> Path:
    """Writes ops.json and ops.html into the run directory."""
    survey = survey if survey is not None else json.loads((run / "survey.json").read_text())
    rows = load_log(run)
    nums = numbers(rows)
    audit = json.loads((run / "audit.json").read_text()) if (run / "audit.json").exists() else None
    if stub:
        report = stub_report()
    else:
        from .study import _json
        from .agent import admin_role
        me = P[ADMIN]
        cfg = json.loads((run / "config.json").read_text()) if (run / "config.json").exists() else {}
        ask = ASK.format(kenji=P[AUDITOR].first,
                         materials=materials(survey, rows, nums, audit) + "\n\n" + settings(cfg))
        # She knows what the app already does (its changelog), so the plan
        # doesn't ask for features it has.
        system = group_description() + "\n\n" + persona_card(me) + "\n\n" + admin_role(_repo(cfg))
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": ask}]
        err = None
        for attempt in range(3):
            try:
                msg = llm.chat(messages, json_mode=attempt == 0, max_tokens=12000, who=f"{ADMIN}-ops",
                               reasoning_effort=None if attempt == 0 else "low")
                report = _json(msg.get("content") or "")
                break
            except Exception as e:  # noqa: BLE001 - try again, then give up loudly
                err = e
        else:
            raise RuntimeError(f"the admin couldn't write the report: {err}")
    # check_quotes reads evidence from "findings"; support themes carry the quotes here.
    check_quotes({"findings": report.get("support") or []}, survey, rows)
    first_day = next((r["at"][:10] for r in rows if r.get("at")), "")
    last_day = max((r.get("at", "")[:10] for r in rows), default="")
    data = {"report": report, "numbers": nums, "run": run.name, "from": first_day, "to": last_day,
            "admin": {"name": P[ADMIN].name, "job": P[ADMIN].job},
            "audit_ids": [f.get("id") for f in ((audit or {}).get("report", {}).get("findings") or [])],
            "people": [{"key": p.key, "first": p.first} for p in PERSONAS]}
    (run / "ops.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return render(run, data)


def render(run: Path, data: dict) -> Path:
    page = (HERE / "ops.html").read_text()
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    title = str(data["report"].get("title", "party-time operations")).replace("<", "&lt;")
    out = run / "ops.html"
    out.write_text(page.replace("__TITLE__", title, 1).replace("__REPORT__", blob, 1))
    return out
