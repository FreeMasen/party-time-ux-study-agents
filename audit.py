#!/usr/bin/env python3
"""Have the study's auditor (Kenji) turn a finished run into an audit report.

    ./audit.py runs/year-1                # writes runs/year-1/audit.{json,html}
    ./audit.py runs/year-1 --render-only  # redraw the HTML from audit.json

New runs do this themselves after the survey; this is for older runs, or to
try again. The model and endpoint default to the ones the run used.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ptagents.llm import DEFAULT_BASE_URL, DEFAULT_KEY_FILE, LLM, read_key  # noqa: E402
from ptagents.audit import audit, render  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path, help="a finished run directory (runs/<name>)")
    ap.add_argument("--model", help="default: the run's model")
    ap.add_argument("--base-url", help="default: the run's endpoint")
    ap.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    ap.add_argument("--render-only", action="store_true", help="just redraw the HTML from audit.json")
    a = ap.parse_args()
    run = a.run.resolve()
    if a.render_only:
        print(render(run, json.loads((run / "audit.json").read_text())))
        return
    cfg = json.loads((run / "config.json").read_text()) if (run / "config.json").exists() else {}
    model = a.model or cfg.get("model")
    if not model or model == "None":
        sys.exit("--model is required (the run doesn't say which it used)")
    llm = LLM(a.base_url or cfg.get("base_url") or DEFAULT_BASE_URL, read_key(a.key_file), model, 0.7, 2,
              run / "usage-audit.jsonl")
    print(audit(run, llm))


if __name__ == "__main__":
    main()
