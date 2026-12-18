# Backlog

## Fake time with libfaketime instead of a sim-clock build

Today the app needs a special build with an admin `POST /clock`, which the
harness calls before every request. libfaketime (`LD_PRELOAD` plus a timestamp
file it re-reads, `FAKETIME_NO_CACHE=1`) would let any app run on simulated
time unchanged: the harness writes the sim time to the file instead of calling
the endpoint.

- First test: the regular (non-sim-clock) party-time build under libfaketime on
  the study server. If it works, the sim-clock build isn't needed.
- Limit: it only catches programs that read time through libc. Static Go
  binaries and raw syscalls ignore it; for those, a small VM (QEMU/Firecracker)
  with time sync off and `date -s` is the fallback.
- Not Antithesis: it's a hosted deterministic hypervisor with no internet
  access (agents call the inference API) and no "set the date" control.

## Make the framework app-agnostic

Split into a generic core (clock and wakes, agents and memory, texts/group/
email, text browser, LLM client, survey, report, viewlog, logsite), an `App`
adapter per app (start/stop, set_clock via hook|faketime|vm, setup accounts,
extra tools, daily and poll hooks, survey questions, report sections, journal
stamp kinds), and a cast file (personas, voices, relationships, life events).
party-time becomes `apps/party_time.py`, the twelve friends `casts/friends.py`.
Open question: server-rendered HTML only, or JS apps via Playwright and the
accessibility tree.

## Harness artifacts found in year-1 (fixed, being checked by a 60-day run)

- **Feeds are polled once a day (8:xx am), calendars once a day (~noon).**
  Agents reported this as app bugs: "8:45am batches", "the feed ran a day
  behind", "the calendar ran 15 hours behind". A real feed reader polls every
  15-60 minutes; poll feeds hourly-ish and calendars every few hours.
- **`go_to_party` only knows app events, and fuzzy-matches anything.** Hannah's
  moving day (Aug 28) was planned in the group chat; 30 attempts were matched
  to old parties on other days and logged as "showed up on the wrong day", and
  the agents blamed party-time ("the go-button routed me to Rosa's"). Let it
  go somewhere that isn't in the app, only match events on that day, and
  describe it as a real-world action, not an app feature.
- **The survey arrives on Dec 31 with no warning.** Several agents counted
  that as a delivery bug. Tell them up front when it comes.
- (Not an artifact, for the record: "the app never speaks first" is real.
  App email was on, but party-time only emails to confirm a changed address;
  it sends no invitations or updates.)
- **Check the texting-voice fix** (commit 66d8ac7) with a 60-day run before the
  next full year; the shared "desk/stamp/docket" dialect took ~6 weeks to show.
