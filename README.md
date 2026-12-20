# party-time agents

A year-long UX study of [party-time](../mashton.party), lived by 12 LLM agents.

Twelve friends in St. Louis (personas in `ptagents/personas.py`) have enrolled
in a study of party-time, the invite app their friend Maya runs on her home
server. Each is an LLM agent with its own personality, habits and life events.
They text each other, use the group chat, email, plan birthdays and the
group's monthly party, and use the real app through a text-mode browser: they
open their links, read pages, RSVP, comment, invite people, change their
email. Maya also has the admin CLI. At the end of the year each agent fills
in a survey (SUS, task questions, NPS, and their own story) from what it
remembers.

## Time

The clock is event-driven. Simulated time jumps to the next thing that
happens (a text arriving, a reminder, a party) and doesn't move past it
until the turns it set off have finished, so a reply lands when the
persona's habits say it would, not when the LLM got around to it. Agents
who wake within the same window (`--window-minutes`, default 60) act in
parallel. Quiet weeks take no time; busy evenings take as long as the
model needs, so a year's wall time depends on the model and how chatty the
group is (expect hours, not minutes).

The party-time server's clock is moved to each agent's moment before every
request, so RSVP windows, link rotation limits and "upcoming" lists behave
as they would on those dates.

## When agents act

Agents don't act every day. They get a turn when something would make a
person pick up their phone:

- a text (sooner for quick repliers), a group-chat message that mentions them
  (or sometimes when it doesn't), an email (after their usual email delay),
  including the ones party-time itself sends;
- their RSS reader or calendar app showing something new, if they subscribed
  to their party-time feed or calendar (polled for free, outside the LLM);
- their weekly catch-up (for weekly people), reminders they set, their
  birthday coming up, their turn to host the monthly party, and the day of a
  party they're hosting;
- life: Jonah's new phone, Kenji's lost phone, Dev's new laptop, Hannah's
  move, Ines's sister arriving, storms or a flu two days before a party.

Each turn the agent sees the date, why it's looking, what's new, its
reminders, and its memory (a running diary, condensed into a summary as it
grows), then uses tools until it's done.

## Running

Needs Python 3.11+ (standard library only), Rust (to build party-time), and
an OpenAI-compatible API key. Vultr Inference is the default:

```sh
# Put the key in a file (or set VULTR_SERVERLESS_INFERENCE_API_KEY):
mkdir -p ~/.config/vultr && read -s K && printf %s "$K" > ~/.config/vultr/inference.key && chmod 600 ~/.config/vultr/inference.key

./run.py --list-models                 # what your key can use
./run.py --model <model> --days 7      # a short trial week
./run.py --model <model>               # the whole year (hours)
./run.py --stub --days 30              # no LLM: tests the harness in seconds
```

The first run builds party-time with the `sim-clock` feature from
`../mashton.party` into `.build/` (`--repo` and `--binary` change that).

Useful knobs: `--concurrency` (LLM requests at once, default 6),
`--temperature` (default 0.9), `--app-email off` (party-time without outgoing
email), `--seed`, `--base-url` for another OpenAI-compatible provider.

## Watching a run

`./viewlog.py runs/<run>` prints the log as a terminal log (simulated time,
who, what happened). `-f` follows a live run, `--sort` orders a finished one
by simulated time, `--only text,group_text` shows just the conversations,
`--who rosa,maya` just those people, `--pages` adds every page view.

`./logsite.py runs/<run>` writes `runs/<run>.html`, one self-contained page
with the run gzipped inside it (about 2 MB for a year), to open from disk or
send to someone. Pick a person and see their texts as a phone, their email on
an old green-screen computer, and their turns as a handwritten journal (a page
a month). The clock along the top winds the whole thing back to any moment:
drag it, step a day (`[` and `]`), type a date, or press ▶ to watch the year
play. The address bar keeps your place, e.g. `#phone-theo-group@2027-02-13T12:00`.

For a run that's still going, `./logsite.py runs/<run> --serve` serves the page
at http://127.0.0.1:8765 and rebuilds it on every reload. It listens on
localhost only; from another machine, `ssh -L 8765:localhost:8765 <host>`.

`./party-study-estimate.py runs/<run>/log.jsonl` says how far along a run is
and when it should finish: the simulation's rate, then which wrap-up phase
it's in (survey, presentation, audit, operations report), timed from the
finished runs beside it. `watch -n 2 ./party-study-estimate.py
runs/<run>/log.jsonl` counts it down.

## The researcher's presentation

Dev is a participant and also the study's researcher, the way Maya is a
participant and also the sysadmin. All year he has a `field_note` tool for
what he notices about how people use the app. After the survey he gets what a
real researcher would have (everyone's answers, the app's page analytics, the
parties and who came, his notes) and writes the deck's content: findings with
evidence, what worked, recommendations and the study's limits. The numbers
and charts are computed from the data, not written by the model, and every
quote is checked against what that person actually wrote or texted; any that
can't be found word for word are shown as paraphrases.

It's written to `presentation.html` (one file; arrow keys, click or swipe to
move, `#n` in the address bar for a slide) and `presentation.json`.
`./present.py runs/<run>` makes one for an older run or tries again;
`--render-only` redraws the HTML after editing the JSON.

## Output

Each run writes `runs/<timestamp>/`:

- `report.md`: numbers, then every agent's survey answers and story
- `survey.json`, `stats.json`, `config.json`
- `log.jsonl`: everything, in order: every turn (prompt, tool calls, results),
  text, email, page view, CLI command, party and complication
- `prompts/<agent>.txt`: each agent's system prompt
- `usage.jsonl`: tokens and latency per LLM call
- `server.log`, `party.duckdb`: the party-time server's log and database
