#!/usr/bin/env python3
"""Build the GitHub Pages site: an index of studies, each linking to its reports.

    ./pages.py              # writes _site/
    ./pages.py --out site   # somewhere else

A study is a directory in runs/ with at least one of the three reports:
Dev's presentation (presentation.html), Kenji's audit (audit.html) and
Maya's operations review (ops.html). A run's log viewer (runs/<name>.html,
from logsite.py: every text, email, page and comment) is published beside
them as log.html. Each report is one self-contained HTML
file, copied as is; nothing else from the run (logs, databases, tokens) is
published. The JSON next to each report, when it's there, supplies the
index's details (dates, scores, ratings).
"""

from __future__ import annotations

import argparse
import html
import json
import shutil
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORTS = [  # (file, data file, label, who wrote it)
    ("presentation.html", "presentation.json", "Findings", "Dev, the study's researcher"),
    ("audit.html", "audit.json", "Security audit", "Kenji, the auditor"),
    ("ops.html", "ops.json", "Operations review", "Maya, who runs the site"),
]


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def study(run: Path) -> dict | None:
    """What the index says about one run, or None if it has no reports."""
    reports = [(f, label, who) for f, _, label, who in REPORTS if (run / f).is_file()]
    if not reports:
        return None
    pres, audit, ops = (_load(run / d) for _, d, _, _ in REPORTS)
    cfg = _load(run / "config.json")
    span = next(((d.get("from"), d.get("to")) for d in (pres, audit, ops) if d.get("from")), (None, None))
    nums = pres.get("numbers") or {}
    return {
        "name": run.name,
        # Named by what it tested and for how long: the party-time commit's
        # subject (recorded in config.json) and the study's length.
        "title": " · ".join(x for x in (cfg.get("party_subject") or run.name, length(cfg.get("days"))) if x),
        "commit": (cfg.get("party_commit") or "")[:7],
        "effort": cfg.get("reasoning_effort") or "",
        "from": span[0], "to": span[1],
        # When it really ran (UTC): the study's own dates are simulated, and
        # every run so far simulates 2027.
        "ran": cfg.get("finished") or cfg.get("started") or "",
        "days": cfg.get("days"), "model": cfg.get("model"), "seed": cfg.get("seed"),
        "sus": nums.get("sus_mean"), "nps": nums.get("nps_score"), "people": nums.get("participants"),
        "risk": (audit.get("report") or {}).get("overall"),
        "health": (ops.get("report") or {}).get("health"),
        "reports": reports,
        # logsite.py writes runs/<name>.html next to the run's directory.
        "log": (run.parent / f"{run.name}.html").is_file(),
    }


def length(days) -> str:
    """'1 year', '3 months', '60 days', '4 days'."""
    try:
        d = int(days)
    except (TypeError, ValueError):
        return ""
    if d >= 365:
        return f"{d // 365} year" + ("s" if d >= 730 else "")
    if d >= 84 and d % 30 in (0, 1, 2, 28, 29):
        return f"{round(d / 30.4)} months"
    return f"{d} day" + ("s" if d != 1 else "")


def disambiguate(studies: list[dict]):
    """Runs of the same commit for the same length were compared on something
    else (the model, how hard it thinks): say what, so titles differ."""
    seen: dict[str, list[dict]] = {}
    for s in studies:
        seen.setdefault(s["title"], []).append(s)
    for same in seen.values():
        if len(same) > 1:
            for s in same:
                bits = [s["model"] or ""] + ([f"{s['effort']} reasoning"] if s["effort"] else [])
                s["title"] += f" ({', '.join(b for b in bits if b and b != 'None') or s['name']})"


def _when(s: dict) -> str:
    def day(d):
        try:
            return date.fromisoformat(d).strftime("%b %-d, %Y")
        except (TypeError, ValueError):
            return ""
    a, b = day(s["from"]), day(s["to"])
    return f"{a} – {b}" if a and b and a != b else a or b


def _ran(s: dict) -> str:
    try:
        return datetime.fromisoformat(s["ran"].replace("Z", "+00:00")).strftime("%b %-d, %Y")
    except (AttributeError, ValueError):
        return ""


def _num(x, places=0) -> str:
    try:
        return f"{float(x):.{places}f}" if places else f"{float(x):+.0f}"
    except (TypeError, ValueError):
        return "—"


def index(studies: list[dict]) -> str:
    e = lambda s: html.escape(str(s if s is not None else ""))  # noqa: E731
    cards = []
    for s in studies:
        facts = [f for f in (
            f"party-time {e(s['commit'])}" if s["commit"] else "",
            f"{e(s['people'])} people" if s["people"] else "",
            f"model {e(s['model'])}" if s["model"] and s["model"] != "None" else "",
            f"seed {e(s['seed'])}" if s["seed"] else "") if f]
        scores = "".join(f'<div><b>{v}</b><span>{label}</span></div>' for v, label in (
            (_num(s["sus"], 1) if s["sus"] is not None else "—", "SUS"),
            (_num(s["nps"]) if s["nps"] is not None else "—", "NPS"),
            (e(s["risk"] or "—"), "security risk"),
            (e(s["health"] or "—"), "service health")))
        links = "".join(f'<li><a href="{e(s["name"])}/{e(f)}">{e(label)}</a><span>{e(who)}</span></li>'
                        for f, label, who in s["reports"])
        if s["log"]:
            links += (f'<li><a href="{e(s["name"])}/log.html">Study log</a>'
                      '<span>every text, email, page and comment</span></li>')
        missing = [label for f, _, label, _ in REPORTS if f not in {r[0] for r in s["reports"]}]
        cards.append(f"""<article class="study">
  <header><h2><a href="{e(s['name'])}/{e(s['reports'][0][0])}">{e(s['title'])}</a></h2>
    <p class="run"><code>{e(s['name'])}</code>{' · ran ' + e(_ran(s)) if _ran(s) else ''}{' · simulated ' + e(_when(s)) if _when(s) else ''}{' · ' + ' · '.join(facts) if facts else ''}</p></header>
  <div class="scores">{scores}</div>
  <ul class="reports">{links}</ul>
  {f'<p class="missing">Not written for this run: {e(", ".join(missing))}</p>' if missing else ''}
</article>""")
    body = "\n".join(cards) or '<p class="empty">No reports yet: a run writes them when it finishes.</p>'
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>party-time UX studies</title>
<style>
:root {{ --paper: #f7f6f2; --ink: #1d2126; --dim: #5d6670; --rule: #d9d6cc; --card: #ffffff; --accent: #2f6f8f;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif; color-scheme: light; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --paper: #15181c; --ink: #e6e3dc; --dim: #9aa3ad; --rule: #2c3137; --card: #1c2025; --accent: #6cb4d9;
    color-scheme: dark; }}
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--paper); color: var(--ink); font: 15px/1.55 var(--sans); }}
main {{ max-width: 880px; margin: 0 auto; padding: 40px max(18px, env(safe-area-inset-right)) 80px max(18px, env(safe-area-inset-left)); }}
.kicker {{ font: 600 11px var(--mono); letter-spacing: .14em; text-transform: uppercase; color: var(--dim);
  border-top: 3px solid var(--ink); padding-top: 10px; }}
h1 {{ font-size: clamp(26px, 5vw, 38px); line-height: 1.15; margin: 22px 0 8px; letter-spacing: -.01em; }}
.lede {{ color: var(--dim); font-size: 17px; margin: 0 0 32px; max-width: 62ch; }}
.study {{ background: var(--card); border: 1px solid var(--rule); padding: 18px 20px; margin: 0 0 18px; }}
.study h2 {{ margin: 0; font-size: 20px; line-height: 1.3; }}
.study h2 a {{ color: inherit; text-decoration: none; }}
.study h2 a:hover {{ text-decoration: underline; }}
.run {{ margin: 4px 0 14px; color: var(--dim); font-size: 13px; }}
.run code {{ font: 12px var(--mono); }}
.scores {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 1px; background: var(--rule);
  border: 1px solid var(--rule); margin: 0 0 14px; }}
.scores div {{ background: var(--card); padding: 8px 12px; min-width: 0; }}
.scores b {{ display: block; font-size: 18px; text-transform: capitalize; }}
.scores span {{ font: 10.5px var(--mono); letter-spacing: .08em; text-transform: uppercase; color: var(--dim); }}
.reports {{ list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 8px 22px; }}
.reports a {{ color: var(--accent); font-weight: 600; }}
.reports span {{ color: var(--dim); font-size: 13px; margin-left: 6px; }}
.missing, .empty {{ color: var(--dim); font-size: 13px; margin: 10px 0 0; }}
.foot {{ margin-top: 36px; color: var(--dim); font: 12px var(--mono); }}
@media (max-width: 600px) {{ .scores {{ grid-template-columns: repeat(2, 1fr); }} .reports {{ flex-direction: column; }} }}
</style>
</head>
<body>
<main>
  <div class="kicker">party-time · UX studies</div>
  <h1>How twelve friends got on with party-time</h1>
  <p class="lede">Each study is a simulated stretch of a group's life with the app. At the end, three of them write
    it up: Dev presents the findings, Kenji audits security and reliability, and Maya reviews how the service ran.
    The study log shows everything that happened, day by day.</p>
  {body}
  <p class="foot">{len(studies)} {"study" if len(studies) == 1 else "studies"}, newest first. Built from runs/ by pages.py.</p>
</main>
</body>
</html>
"""


def build(runs: Path, out: Path) -> list[dict]:
    studies = [s for s in (study(d) for d in sorted(runs.iterdir()) if d.is_dir()) if s] if runs.is_dir() else []
    # Newest run first.
    studies.sort(key=lambda s: (s["ran"], s["to"] or "", s["name"]), reverse=True)
    disambiguate(studies)
    if out.exists() and any(out.iterdir()):
        # Only ever clear a site this script built (it leaves .nojekyll).
        if not (out / ".nojekyll").exists() or runs.resolve().is_relative_to(out.resolve()):
            raise SystemExit(f"{out} isn't an earlier build of this site; pick an empty or new --out")
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    for s in studies:
        (out / s["name"]).mkdir()
        for f, _, _ in s["reports"]:
            shutil.copy2(runs / s["name"] / f, out / s["name"] / f)
        if s["log"]:
            shutil.copy2(runs / f"{s['name']}.html", out / s["name"] / "log.html")
    (out / "index.html").write_text(index(studies))
    (out / ".nojekyll").write_text("")
    return studies


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=Path, default=HERE / "runs")
    ap.add_argument("--out", type=Path, default=HERE / "_site")
    a = ap.parse_args()
    studies = build(a.runs, a.out)
    print(f"{len(studies)} studies, {sum(len(s['reports']) for s in studies)} reports -> {a.out}")


if __name__ == "__main__":
    main()
