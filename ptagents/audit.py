"""The auditor's end-of-study report.

Kenji audits party-time's security and reliability all year, from the outside
(a guest with a phone), logging findings as he goes. After the survey he gets
his findings, the app's error pages and sign-in activity, and what everyone
said about trust and getting in, and writes the report's content as JSON.
Numbers come from the data, quotes are checked against what people actually
wrote, and audit.html turns it into a report page in one file.
"""

from __future__ import annotations

import collections
import json
import re
from pathlib import Path

from .personas import AUDITOR, P, PERSONAS, group_description, persona_card
from .present import check_quotes, load_log

HERE = Path(__file__).resolve().parent
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}

ASK = """The study is over, and so is your audit. Write the audit report for Maya.

Below are your audit notes from the year, what the app's logs show, and what everyone said about trust and getting \
in. Write it the way you would at work: a finding is something you observed, stated as the risk to people; rank by \
severity; say plainly what's confirmed and what's suspected; give each a fix someone could act on; list what's \
done well; and be honest about the limits (you tested from the outside, as one guest, without the source code). \
Merge duplicate notes into one finding. Quotes must be words people actually wrote or texted, copied exactly; \
otherwise describe what you observed in "observation". Plain language: Maya runs it, but the group may read it too.

Reply with only a JSON object:
{{"title": "the report's title",
 "subtitle": "one line under it",
 "overall": "low" | "moderate" | "high" | "critical",
 "overall_reason": "one sentence: why that rating",
 "summary": ["3 to 5 short sentences: the short version"],
 "scope": "one or two sentences: what you tested and how",
 "findings": [{{"title": "the risk, stated as what can happen",
               "severity": "critical" | "high" | "medium" | "low" | "info",
               "status": "confirmed" | "suspected",
               "area": "sign-in" | "links" | "privacy" | "email" | "feeds" | "reliability" | "data" | "other",
               "description": "two or three sentences: what you saw and how it happens",
               "impact": "one sentence: what it means for people",
               "evidence": [{{"observation": "what you did and saw"}} or {{"quote": "exact words", "who": "first name"}}],
               "recommendation": "what to change",
               "effort": "small" | "medium" | "large"}}],
 "positives": ["things done well, one sentence each"],
 "limitations": ["limits of this audit, one sentence each"],
 "closing": "one sentence to end on"}}

At most 10 findings, most severe first.

{materials}"""


def numbers(rows: list[dict]) -> dict:
    """The log's security-relevant facts, counted here so the model can't misstate them."""
    pages = [r for r in rows if r["kind"] == "page"]
    errors = collections.Counter()
    for r in pages:
        if r.get("status", 200) >= 400:
            errors[(re.sub(r"/[0-9a-f]{16,}", "/…", r["head"].split(" — ")[0]), r.get("who", "?"))] += 1
    heads = [r.get("head", "") for r in pages]
    emails = [r for r in rows if r["kind"] == "app_email"]
    return {
        "findings_logged": sum(1 for r in rows if r["kind"] == "audit_finding"),
        "page_views": len(pages),
        "error_pages": sum(errors.values()),
        "errors": [{"page": p, "who": w, "times": n} for (p, w), n in errors.most_common(15)],
        "sign_in_emails": sum(1 for r in emails if str(r.get("subject", "")).startswith("Sign in")),
        "expired_link_pages": sum(1 for h in heads if "That link has expired" in h),
        "sign_in_first_pages": sum(1 for h in heads if "Sign in to see this page" in h),
        "whose_link_pages": sum(1 for h in heads if "Whose link is this" in h or "This link is" in h),
        "app_emails": len(emails),
    }


def materials(survey: list[dict], rows: list[dict], nums: dict) -> str:
    notes = [r for r in rows if r["kind"] == "audit_finding"]
    out = ["## Your audit notes, in the order you logged them"]
    out += [f"- {n['at'][:10]} [{n.get('severity')}, {n.get('status')}] {n.get('title')}: {n.get('observation')} "
            f"(evidence: {n.get('evidence')}; you'd fix: {n.get('recommendation')})" for n in notes] or \
        ["(none: you didn't log any, so lean on the logs and what people said)"]
    out += ["",
            "## What the app's logs show",
            f"- {nums['page_views']} page views by the group, {nums['error_pages']} error pages",
            f"- {nums['app_emails']} emails from the app, {nums['sign_in_emails']} of them sign-in links",
            f"- \"That link has expired\" shown {nums['expired_link_pages']} times; \"Sign in to see this page\" "
            f"{nums['sign_in_first_pages']} times; \"This link is someone else's\" {nums['whose_link_pages']} times",
            "- Error pages (page, person, times): " + "; ".join(
                f"{e['page']} {P[e['who']].first if e['who'] in P else e['who']} ×{e['times']}" for e in nums["errors"]),
            "",
            "## What people said about trust and getting in (survey, 1-5)"]
    for r in survey:
        if "error" in r:
            continue
        t = r.get("tasks") or {}
        out.append(f"- {r['name']}: trust {t.get('trust')}, access {t.get('access')}. Disliked: "
                   + " / ".join(map(str, r.get("disliked") or [])))
    return "\n".join(out)


def stub_report() -> dict:
    return {"title": "party-time: security and reliability audit", "subtitle": "Stub run: canned content",
            "overall": "low", "overall_reason": "Stub.", "summary": ["Made without a model, to test the pipeline."],
            "scope": "None.", "findings": [{"title": "Stub finding", "severity": "info", "status": "confirmed",
                                            "area": "other", "description": "Canned.", "impact": "None.",
                                            "evidence": [{"observation": "The pipeline ran."}],
                                            "recommendation": "Run it for real.", "effort": "small"}],
            "positives": ["The pipeline ran."], "limitations": ["No model was used."], "closing": "Thanks."}


def audit(run: Path, llm, survey: list[dict] | None = None, stub: bool = False) -> Path:
    """Writes audit.json and audit.html into the run directory."""
    survey = survey if survey is not None else json.loads((run / "survey.json").read_text())
    rows = load_log(run)
    nums = numbers(rows)
    if stub:
        report = stub_report()
    else:
        from .study import _json
        me = P[AUDITOR]
        messages = [{"role": "system", "content": group_description() + "\n\n" + persona_card(me)},
                    {"role": "user", "content": ASK.format(materials=materials(survey, rows, nums))}]
        err = None
        for attempt in range(3):
            try:
                msg = llm.chat(messages, json_mode=attempt == 0, max_tokens=12000, who=f"{AUDITOR}-audit",
                               reasoning_effort=None if attempt == 0 else "low")
                report = _json(msg.get("content") or "")
                break
            except Exception as e:  # noqa: BLE001 - try again, then give up loudly
                err = e
        else:
            raise RuntimeError(f"the auditor couldn't write the report: {err}")
    report["findings"] = sorted(report.get("findings") or [],
                                key=lambda f: SEVERITY_ORDER.get(str(f.get("severity")), 5))
    for i, f in enumerate(report["findings"]):
        f["id"] = f"PT-{i + 1:02d}"
    check_quotes(report, survey, rows)
    first_day = next((r["at"][:10] for r in rows if r.get("at")), "")
    last_day = max((r.get("at", "")[:10] for r in rows), default="")
    data = {"report": report, "numbers": nums, "run": run.name, "from": first_day, "to": last_day,
            "auditor": {"name": P[AUDITOR].name, "job": P[AUDITOR].job},
            "people": [{"key": p.key, "first": p.first} for p in PERSONAS]}
    (run / "audit.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return render(run, data)


def render(run: Path, data: dict) -> Path:
    page = (HERE / "audit.html").read_text()
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    title = str(data["report"].get("title", "party-time audit")).replace("<", "&lt;")
    out = run / "audit.html"
    out.write_text(page.replace("__TITLE__", title, 1).replace("__REPORT__", blob, 1))
    return out
