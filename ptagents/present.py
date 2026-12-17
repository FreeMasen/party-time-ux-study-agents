"""The researcher's end-of-study presentation.

After the survey, the study's researcher (a participant, like Maya is also the
sysadmin) gets what a real researcher would have: everyone's survey answers,
the app's own analytics, the parties and who came, and their field notes. They
write the deck's content as JSON; the numbers and charts come from the data,
not from the model, and every quote is checked against what people actually
said. deck.html turns it into a slide deck in one file.
"""

from __future__ import annotations

import collections
import json
import re
import statistics
from pathlib import Path

from .personas import P, PERSONAS, RESEARCHER, group_description, persona_card

HERE = Path(__file__).resolve().parent

TASK_LABELS = {
    "notice": "Found out about invitations in time",
    "rsvp": "RSVPing was quick and easy",
    "who": "Knew who else was coming",
    "comments": "Comments worked for asking the host",
    "trust": "Trust only invited people see events",
    "access": "Never had trouble getting in",
    "host": "Hosting was easy",
    "changes": "Heard about changes in time",
}

ASK = """It's the first week of January. Time to turn the study into the presentation for Maya and the group.

Below is everything you have: the numbers (already worked out), the app's own analytics, the parties, everyone's \
survey answers, and your field notes. Write the deck's content. Be a good researcher: findings ranked by how much \
they hurt people, each backed by evidence from more than one person where you can; say what worked, not just what \
didn't; recommendations someone could act on; and an honest slide on the limits of this study (including that \
you were a participant too). Quotes must be things people actually wrote or texted, copied exactly; if you're \
summarizing, put it in "detail", not in a quote. Use first names. Plain language: this is for the group, not a \
conference.

Reply with only a JSON object:
{{"title": "the deck's title",
 "subtitle": "one line under it",
 "summary": ["3 to 5 short sentences: the short version"],
 "findings": [{{"title": "a finding, stated as what happens to people",
               "severity": "high" | "medium" | "low",
               "detail": "two or three sentences: what happens, how often, why it matters",
               "who": ["first names of the people it affected"],
               "evidence": [{{"quote": "exact words", "who": "first name"}}]}}],
 "worked": ["things that worked, one sentence each"],
 "recommendations": [{{"title": "what to build or change", "why": "one sentence, tied to a finding",
                      "effort": "small" | "medium" | "large"}}],
 "caveats": ["limits of this study, one sentence each"],
 "closing": "one sentence to end on"}}

At most 6 findings and 6 recommendations.

{materials}"""


def load_log(run: Path) -> list[dict]:
    rows = []
    with open(run / "log.jsonl") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def numbers(survey: list[dict], rows: list[dict]) -> dict:
    """Everything quantitative on the slides, computed here so the model can't misstate it."""
    ok = [r for r in survey if "error" not in r]
    sus = {r["who"]: r.get("sus_score") for r in ok if r.get("sus_score") is not None}
    nps_raw = {r["who"]: r.get("nps") for r in ok if isinstance(r.get("nps"), (int, float))}
    promoters = sum(1 for v in nps_raw.values() if v >= 9)
    detractors = sum(1 for v in nps_raw.values() if v <= 6)
    tasks = {r["who"]: r.get("tasks") or {} for r in ok}
    task_means = {}
    for k in TASK_LABELS:
        vals = [t.get(k) for t in tasks.values() if isinstance(t.get(k), (int, float))]
        task_means[k] = round(statistics.mean(vals), 2) if vals else None
    parties = [r for r in rows if r["kind"] == "party"]
    pages = [r for r in rows if r["kind"] == "page"]
    errors = collections.Counter()
    for r in pages:
        if r.get("status", 200) >= 400:
            errors[(re.sub(r"/[0-9a-f]{16,}", "/…", r["head"].split(" — ")[0]), r["who"])] += 1
    return {
        "participants": len(PERSONAS),
        "responses": len(ok),
        "sus": sus,
        "sus_mean": round(statistics.mean(sus.values()), 1) if sus else None,
        "nps": nps_raw,
        "nps_score": round(100 * (promoters - detractors) / len(nps_raw)) if nps_raw else None,
        "promoters": promoters, "detractors": detractors,
        "tasks": tasks, "task_means": task_means,
        "parties": [{"date": p["date"], "event": p["event"], "came": len(p["attended"]),
                     "attended": p["attended"]} for p in parties],
        "mean_attendance": round(statistics.mean(len(p["attended"]) for p in parties), 1) if parties else None,
        "page_views": len(pages),
        "forms": sum(1 for r in pages if r.get("submitted")),
        "error_pages": sum(errors.values()),
        "errors": [{"page": page, "who": who, "times": n} for (page, who), n in errors.most_common(15)],
        "views_by_page": collections.Counter(
            re.sub(r"/\d+", "/N", re.sub(r"/[0-9a-f]{16,}(\.ics)?", "/…", r["head"].split(" — ")[0].split("] ")[-1]))
            for r in pages).most_common(12),
    }


def materials(survey: list[dict], rows: list[dict], nums: dict) -> str:
    notes = [r for r in rows if r["kind"] == "field_note"]
    out = ["## Numbers",
           f"- {nums['responses']} of {nums['participants']} answered the survey",
           f"- SUS mean {nums['sus_mean']} (68 is the usual 'average'); by person: "
           + ", ".join(f"{P[k].first} {v}" for k, v in nums["sus"].items()),
           f"- NPS {nums['nps_score']} ({nums['promoters']} promoters, {nums['detractors']} detractors); by person: "
           + ", ".join(f"{P[k].first} {v}" for k, v in nums["nps"].items()),
           "- Task ratings (mean of 1-5): " + "; ".join(
               f"{TASK_LABELS[k]} {v}" for k, v in nums["task_means"].items() if v is not None),
           "",
           "## The app's analytics",
           f"- {nums['page_views']} page views, {nums['forms']} forms submitted, {nums['error_pages']} error pages",
           "- Most-viewed pages: " + ", ".join(f"{p} ({n})" for p, n in nums["views_by_page"]),
           "- Error pages (page, person, times): " + "; ".join(
               f"{e['page']} {P[e['who']].first if e['who'] in P else e['who']} ×{e['times']}" for e in nums["errors"]),
           "",
           "## Parties (from the app; who came)",
           *[f"- {p['date']} {p['event']}: {p['came']} came ({', '.join(P[k].first for k in p['attended'] if k in P)})"
             for p in nums["parties"]],
           "",
           "## Survey answers"]
    for r in survey:
        if "error" in r:
            out.append(f"\n### {r['name']}: (no answer)")
            continue
        out += [f"\n### {r['name']} (SUS {r.get('sus_score')}, NPS {r.get('nps')})",
                f"Tasks: {json.dumps(r.get('tasks'))}",
                "Liked: " + " / ".join(map(str, r.get("liked") or [])),
                "Disliked: " + " / ".join(map(str, r.get("disliked") or [])),
                "Wishes: " + " / ".join(map(str, r.get("wish") or [])),
                f"Story: {r.get('story', '')}",
                f"Slide quote: {r.get('quote', '')}"]
    out += ["", "## Your field notes"]
    out += [f"- {n['at'][:10]}: {n['observation']} (evidence: {n['evidence']})" for n in notes] or \
        ["(none: you didn't keep any this year, so lean on the survey and analytics)"]
    return "\n".join(out)


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", s.lower()).split())


def check_quotes(deck: dict, survey: list[dict], rows: list[dict]):
    """Mark each quote verified if those words appear in what that person (or anyone) wrote."""
    said = collections.defaultdict(list)
    for r in survey:
        for k in ("liked", "disliked", "wish"):
            said[r["who"]] += [str(x) for x in r.get(k) or []]
        said[r["who"]] += [str(r.get("story", "")), str(r.get("quote", ""))]
    for r in rows:
        if r["kind"] in ("text", "group_text"):
            said[r["sender"]].append(r["body"])
        elif r["kind"] == "email":
            said[r["sender"]].append(r.get("body", ""))
    by_first = {p.first.lower(): p.key for p in PERSONAS}
    everyone = "\n".join(_norm(t) for ts in said.values() for t in ts)
    for f in deck.get("findings", []):
        for e in f.get("evidence", []):
            q = _norm(str(e.get("quote", "")))
            key = by_first.get(str(e.get("who", "")).strip().lower())
            mine = "\n".join(_norm(t) for t in said.get(key, []))
            e["verified"] = bool(q) and (q in mine or q in everyone)


def stub_deck(survey: list[dict]) -> dict:
    ok = [r for r in survey if "error" not in r]
    return {"title": "party-time: a year in the group", "subtitle": "Stub run: canned content",
            "summary": ["This deck was made without a model, to test the pipeline."],
            "findings": [{"title": "Stub finding", "severity": "medium", "detail": "Canned.",
                          "who": [P[r["who"]].first for r in ok[:3]],
                          "evidence": [{"quote": str(r.get("quote", "")), "who": P[r["who"]].first} for r in ok[:2]]}],
            "worked": ["The pipeline ran."], "recommendations": [{"title": "Run it for real", "why": "Stub.",
                                                                  "effort": "small"}],
            "caveats": ["No model was used."], "closing": "Thanks."}


def present(run: Path, llm, survey: list[dict] | None = None, stub: bool = False) -> Path:
    """Writes presentation.json and presentation.html into the run directory."""
    survey = survey if survey is not None else json.loads((run / "survey.json").read_text())
    rows = load_log(run)
    nums = numbers(survey, rows)
    if stub:
        deck = stub_deck(survey)
    else:
        from .study import _json  # the survey's lenient JSON reader
        me = P[RESEARCHER]
        messages = [{"role": "system", "content": group_description() + "\n\n" + persona_card(me)},
                    {"role": "user", "content": ASK.format(materials=materials(survey, rows, nums))}]
        err = None
        for attempt in range(3):
            try:
                msg = llm.chat(messages, json_mode=attempt == 0, max_tokens=12000, who=f"{RESEARCHER}-presentation",
                               reasoning_effort=None if attempt == 0 else "low")
                deck = _json(msg.get("content") or "")
                break
            except Exception as e:  # noqa: BLE001 - try again, then give up loudly
                err = e
        else:
            raise RuntimeError(f"the researcher couldn't write the presentation: {err}")
    check_quotes(deck, survey, rows)
    first_day = next((r["at"][:10] for r in rows if r.get("at")), "")
    last_day = max((r.get("at", "")[:10] for r in rows), default="")
    data = {"deck": deck, "numbers": nums, "run": run.name, "from": first_day, "to": last_day,
            "presenter": {"name": P[RESEARCHER].name, "job": P[RESEARCHER].job},
            "people": [{"key": p.key, "first": p.first, "name": p.name} for p in PERSONAS],
            "tasks": TASK_LABELS,
            "quotes": [{"who": r["who"], "quote": r.get("quote", "")} for r in survey if r.get("quote")]}
    (run / "presentation.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return render(run, data)


def render(run: Path, data: dict) -> Path:
    page = (HERE / "deck.html").read_text()
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    title = str(data["deck"].get("title", "party-time study")).replace("<", "&lt;")
    out = run / "presentation.html"
    out.write_text(page.replace("__TITLE__", title, 1).replace("__DECK__", blob, 1))
    return out
