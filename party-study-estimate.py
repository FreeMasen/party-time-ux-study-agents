#!/usr/bin/env python3
"""Estimate how much longer until the simulated clock in a JSONL log reaches the end of the run.

- Real elapsed time: now minus the birth (creation) time of a file.
- Simulated progress: the `.at` timestamp on the last line of a JSONL file,
  measured from the start of that year (or from --sim-start).
- The rate (simulated time per real time) is used to project the real time
  remaining until the simulated clock reaches the end of the run: --sim-end,
  else --days from the start, else the run's own length (days in the
  config.json beside the log), else the end of the year.
- The rate is measured up to the last write to the log, not up to now: the
  simulated clock moves in jumps (a busy hour can take minutes of real time),
  and measuring to now made the estimate drift later between jumps instead
  of counting down.
- After the simulation the run still has the survey and three reports. Each
  phase is estimated from how long it took in the finished runs beside this
  one, and the phase in progress counts down from when it started.

Usage:
    python party-study-estimate.py LOG.jsonl [--birth-file FILE] [--sim-start ISO] [--days N | --sim-end ISO]
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone


def _linux_statx_birth(path: str) -> float | None:
    """Read btime via the statx(2) syscall (glibc 2.28+, kernel 4.11+)."""
    import ctypes
    import ctypes.util

    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    if not hasattr(libc, "statx"):
        return None
    AT_FDCWD, STATX_BTIME = -100, 0x800
    buf = ctypes.create_string_buffer(256)  # sizeof(struct statx)
    if libc.statx(AT_FDCWD, os.fsencode(path), 0, STATX_BTIME, buf) != 0:
        return None
    raw = buf.raw
    mask = int.from_bytes(raw[0:4], "little")
    if not mask & STATX_BTIME:  # filesystem doesn't record birth time
        return None
    sec = int.from_bytes(raw[80:88], "little", signed=True)  # stx_btime.tv_sec
    nsec = int.from_bytes(raw[88:92], "little")  # stx_btime.tv_nsec
    return sec + nsec / 1e9


def _stat_cmd_birth(path: str) -> float | None:
    """Fallback: GNU coreutils `stat -c %W` (0 or '-' when unknown)."""
    import subprocess

    try:
        out = subprocess.run(["stat", "-c", "%W", path], capture_output=True, text=True, check=True).stdout.strip()
        val = float(out)
        return val if val > 0 else None
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None


def file_birth(path: str) -> datetime:
    ts = getattr(os.stat(path), "st_birthtime", None)  # macOS / BSD / Windows
    if ts is None and sys.platform.startswith("linux"):
        ts = _linux_statx_birth(path) or _stat_cmd_birth(path)
    if ts is None:
        sys.exit(f"error: could not read birth time for {path}; pass --birth-file or check filesystem support")
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()


def last_line(path: str) -> str:
    """Return the last non-empty line, reading backwards so large files are cheap."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        buf = b""
        while pos > 0:
            step = min(4096, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            lines = buf.rstrip(b"\r\n").split(b"\n")
            if len(lines) > 1 or pos == 0:
                line = lines[-1].strip()
                if line:
                    return line.decode("utf-8")
                buf = b"\n".join(lines[:-1])  # trailing blank line(s); keep looking
                if not buf:
                    break
    raise ValueError(f"{path} has no non-empty lines")


def last_timed(path: str) -> dict:
    """The last line with an  timestamp (some records have none)."""
    try:
        rec = json.loads(last_line(path))
        if rec.get("at"):
            return rec
    except ValueError:
        pass
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 2_000_000))
        lines = f.read().splitlines()
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("at"):
            return rec
    raise ValueError(f"{path} has no line with an  timestamp")


def run_days(path: str) -> int | None:
    """The run's length in days, from the config.json beside the log."""
    cfg = os.path.join(os.path.dirname(os.path.abspath(path)), "config.json")
    try:
        with open(cfg) as f:
            return int(json.load(f)["days"])
    except (OSError, KeyError, ValueError, TypeError):
        return None


# The run's wrap-up, in order: each phase ends when its file appears.
PHASES = [("Survey", "survey.json", 150), ("Dev's presentation", "presentation.json", 120),
          ("Kenji's audit report", "audit.json", 120), ("Maya's operations report", "ops.json", 120)]


def mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def phase_seconds(run_dir: str) -> list[float]:
    """How long each wrap-up phase took in the finished runs beside this one
    (the median), else a default. A phase's start is the previous one's end."""
    runs = os.path.dirname(os.path.abspath(run_dir))
    took: list[list[float]] = [[] for _ in PHASES]
    for name in os.listdir(runs):
        d = os.path.join(runs, name)
        if not os.path.isdir(d) or os.path.samefile(d, run_dir):
            continue
        prev = mtime(os.path.join(d, "log.jsonl"))
        for i, (_, f, _) in enumerate(PHASES):
            end = mtime(os.path.join(d, f))
            if prev is None or end is None:
                break
            # Reports rebuilt by hand later aren't timings of the run.
            if 10 < end - prev < 1200:
                took[i].append(end - prev)
            prev = end
    out = []
    for i, (_, _, default) in enumerate(PHASES):
        t = sorted(took[i])
        out.append(t[len(t) // 2] if t else default)
    return out


def sim_over(run_dir: str) -> bool:
    """The simulation has ended: the survey is done, or the run's console log
    (runs/<name>.log, from run.py | tee) says so."""
    if os.path.exists(os.path.join(run_dir, "survey.json")):
        return True
    try:
        with open(os.path.abspath(run_dir) + ".log", errors="replace") as f:
            return "==> The year is over" in f.read()
    except OSError:
        return False


def fmt(td: timedelta) -> str:
    secs = int(td.total_seconds())
    sign = "-" if secs < 0 else ""
    secs = abs(secs)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = [f"{d}d"] if d else []
    parts.append(f"{h:02}h{m:02}m{s:02}s")
    return sign + " ".join(parts)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("jsonl", help="JSONL file whose last line has an `at` timestamp")
    ap.add_argument("--birth-file", help="file whose creation time marks the real start (default: the JSONL file)")
    ap.add_argument("--sim-start", help="simulated start time, ISO 8601 (default: Jan 1 of the `at` year)")
    ap.add_argument("--days", type=int, help="the run's length in days (default: from config.json beside the log)")
    ap.add_argument("--sim-end", help="simulated end time, ISO 8601 (overrides --days)")
    args = ap.parse_args()

    birth = file_birth(args.birth_file or args.jsonl)
    now = datetime.now().astimezone()
    real_elapsed = now - birth
    # When the simulated clock last moved: the log's last write.
    moved = datetime.fromtimestamp(os.path.getmtime(args.jsonl), tz=timezone.utc).astimezone()
    run_dir = os.path.dirname(os.path.abspath(args.jsonl))

    record = last_timed(args.jsonl)
    at = datetime.fromisoformat(record["at"])  # e.g. 2027-10-24T09:04:00-05:00
    tz = at.tzinfo

    sim_start = (
        datetime.fromisoformat(args.sim_start)
        if args.sim_start
        else datetime(at.year, 1, 1, tzinfo=tz)
    )
    days = args.days or run_days(args.jsonl)
    if args.sim_end:
        year_end = datetime.fromisoformat(args.sim_end)
    elif days:
        # The run ends at midnight after its last day.
        year_end = datetime(sim_start.year, sim_start.month, sim_start.day, tzinfo=tz) + timedelta(days=days)
    else:
        year_end = datetime(at.year + 1, 1, 1, tzinfo=tz)

    sim_elapsed = at - sim_start
    sim_remaining = max(year_end - at, timedelta(0))

    print(f"Born:              {birth.isoformat(timespec='seconds')}")
    print(f"Now:               {now.isoformat(timespec='seconds')}")
    print(f"Real elapsed:      {fmt(real_elapsed)}")
    print(f"Log last written:  {moved.isoformat(timespec='seconds')}  ({fmt(now - moved)} ago)")
    print()
    print(f"Sim start:         {sim_start.isoformat()}")
    print(f"Sim current (.at): {at.isoformat()}")
    print(f"Sim elapsed:       {fmt(sim_elapsed)}")
    print(f"Sim remaining:     {fmt(sim_remaining)}  (to {year_end.isoformat()})")

    sim_real = moved - birth  # the real time the simulation has taken so far
    if sim_real.total_seconds() <= 0 or sim_elapsed.total_seconds() <= 0:
        sys.exit("Not enough progress to estimate a rate.")

    rate = sim_elapsed / sim_real  # simulated seconds per real second
    pct = min(100.0, sim_elapsed / (year_end - sim_start) * 100)
    print()
    print(f"Rate:              {rate:,.2f}x  (1 real hour ≈ {fmt(timedelta(hours=rate))} sim)")

    # The wrap-up: survey and reports, each from the end of the one before.
    took = phase_seconds(run_dir)
    if sim_over(run_dir):
        print("Simulation:        done" + (" (the clock stopped at the last event)" if sim_remaining else ""))
        start, remaining, current = moved, timedelta(0), None
        for (label, f, _), secs in zip(PHASES, took):
            end = mtime(os.path.join(run_dir, f))
            if end is not None:
                start = datetime.fromtimestamp(end, tz=timezone.utc).astimezone()
                continue
            est = timedelta(seconds=secs)
            if current is None:
                current = label
                est = max(est - (now - start), timedelta(0))
            remaining += est
        print(f"Phase:             {current or 'finished'}")
    else:
        print(f"Progress:          {pct:.1f}% of the simulation")
        sim_left = max(moved + sim_remaining / rate - now, timedelta(0))
        remaining = sim_left + timedelta(seconds=sum(took))
        print(f"Sim left:          {fmt(sim_left)}  then survey and reports ≈ {fmt(timedelta(seconds=sum(took)))}")
    print(f"Est. remaining:    {fmt(remaining)}")
    print(f"Est. finish:       {(now + remaining).isoformat(timespec='seconds')}")


if __name__ == "__main__":
    main()

