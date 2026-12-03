# CueCal

> [!WARNING]
> **CueCal is no longer maintained.** Development stopped in December 2026 and this repository is archived. It gets no fixes, including security fixes, and its dependencies are not updated. Do not install it for real use. If you installed it, run `cuecal service uninstall`, remove CueCal's access to your Google account (Google Account → Security → Third-party apps), and revoke any Slack, Cloudflare or LLM tokens you created for it.

Local-first agent that finds meeting invites buried in chat and email (Gmail, Slack, Zoho, any MCP source) and puts them on your calendar. Deterministic parsing does most of the work; an optional small local model and, only on escalation, a paid LLM fill in what parsing can't.

> **Status: pre-alpha (v0.1.1).** `cuecal run` works end to end with the deterministic extractor (Tiers 0–1): the Gmail, Slack and Zoho (MCP) sources, the Google Calendar sink, the pending queue and the background service have landed. The LLM tiers (2–3) are built and off until configured; the Tier 2 model choice is still open ([#121](https://github.com/116-Labs/cuecal/issues/121)). `cuecal auth google` signs in to Google Calendar; Gmail sign-in is not built yet. See [Status](#status).

## Why

Meeting invites rarely arrive as tidy calendar invitations. A Zoom link shows up in a Slack thread, a time gets agreed in a Zoho Cliq chat, a booking confirmation sits in email. Scheduling tools like Reclaim, Motion and Clockwise work from the calendar you already have; none of them read your messages to find the meetings that never made it there.

CueCal polls your message sources, pulls out the time, timezone, join link and context, and creates the event for you. Anything it isn't sure about waits in an approval queue instead of landing on your calendar silently.

## How it works

```
Sources (pluggable)           Extractor (tiered)                 Sinks (pluggable)
├─ Gmail     (native)         T0  link regex, or [tier0] model   ├─ Google Calendar
├─ Slack     (native)    ──►  T1  .ics / known templates    ──►  └─ more via plugins
├─ Zoho Mail (MCP)            T2  local LLM (opt-in)
├─ Zoho Cliq (MCP)            T3  paid LLM, escalation only (opt-in)
└─ any MCP server             └─ confidence and end-time checks → auto-create or pending queue

State: SQLite (cursors, event links, pending queue, near-misses, per-sink delivery status,
       paid-LLM and Tier 0 Workers AI daily usage, per-candidate extraction telemetry)
Secrets: OS keychain via keyring, never in the config file
```

- **Sources.** Gmail and Slack have native, read-only adapters. Every other source goes through one generic MCP client driven by a per-server mapping file, so adding a source means writing a mapping, not code.
- **Tier 0: decide.** By default (with no `[tier0]` table), the link regex is the Tier 0 gate. When `[tier0]` is configured, `cuecal run` classifies each message through a local `llama-server` decision host (`Tier0Client`), continuing `new_invite` above `high` to Tier 1/2, sending lower-confidence `new_invite` to `pending`, recording `reschedule` and `cancel` without scheduling, capturing below-`low` answers in `cuecal misses`, and dropping non-invites (model hosting, eval and threshold tuning remain open in [#21](https://github.com/116-Labs/cuecal/issues/21), [#47](https://github.com/116-Labs/cuecal/issues/47) and [#80](https://github.com/116-Labs/cuecal/issues/80)). If the local `[tier0]` host raises `Tier0Unavailable`, CueCal logs one degraded-mode warning per run and falls back to the regex gate; an optional `[tier0.workers_ai]` table (`enabled = false` by default) can query Cloudflare Workers AI (`@cf/cloudflare/clef-flash` by default) before the regex fallback, using a keyring secret referenced by `api_key_secret` under its own positive `daily_token_cap` (optional, not required, and verified against local mock servers only). Regex always extracts the join URL, meeting ID and passcode; those never come from an LLM, and the meeting ID is the dedupe key.
- **Tier 1: parse.** `.ics` / `text/calendar` attachments and known invite templates (Zoom, Google Calendar, Zoho) are parsed deterministically. A candidate is high-confidence only when its start time and timezone are both unambiguous.
- **Tier 2: local LLM (opt-in, `[llm.local]`).** For a regex-only partial or a Tier 1 candidate below high confidence, a local Ollama model fills in only the time, title and attendees, as schema-constrained JSON. Its answer passes a validation gate: the JSON matches the schema, the start is no earlier than the message's receipt minus `start_past_window_hours`, the end is after the start, and the model's confidence is at least `min_confidence`. An unknown timezone falls back to `[llm].timezone`. `keep_alive` (default `30s`) unloads the model between batches. If Ollama cannot be reached or times out, Tier 2 is skipped for the rest of that run.
- **Tier 2.5: invite and start check (opt-in, `[llm.check]`, needs `[tier0]`).** When Tier 2 fails, the decision model at `[tier0].host` is asked what the message is before any Tier 3 call. A `not_invite` or `mentions_meeting` answer at or above `invite_threshold` (provisionally `0.9`) is dropped and recorded in `cuecal misses`; a decisive `reschedule` or `cancel` is only logged. Neither reaches Tier 3, the calendar or the pending queue. A decisive `new_invite`, when Tier 2 failed only on "end must be after start" or on `[llm].min_confidence`, gets a start question over the distinct starts in Gemma's answer and the Tier 0/1 partial (yes/no for one, a choice with `none of these` for several). A start confirmed at or above `start_threshold` (provisionally `0.9`) goes to `cuecal pending` without a Tier 3 call, never to the calendar; an "end must be after start" failure gets an end 30 minutes after the confirmed start. Anything else, or no answer from the host, goes on to Tier 3, and the pending reason keeps the Tier 2.5 note if Tier 3 cannot run. Keep it off in real use for now: its thresholds are still provisional until they are tuned on the eval fixtures (#172).
- **Tier 3: paid LLM (opt-in, `[llm.paid]`).** Anthropic or any OpenAI-compatible server (llama.cpp, LM Studio, OpenRouter). It runs once, only when Tier 2 fails (host down, timeout, bad JSON, gate failure) or is not configured, under a daily token and USD cap kept in the state DB. At a cap, Tier 3 is skipped and you get a log line and a notification. A Tier 3 response counts toward the cap even when its answer is unusable, and one without usable token counts caps the rest of that day. With `api_key_secret` set, `base_url` must be `https://`. A failed Tier 2/3 keeps the Tier 0/1 result and sends it to the pending queue; the run never stops for it.
- **Routing.** `cuecal run` auto-creates a candidate when its confidence clears `thresholds.auto_create` and any end time it carries is after its start; that is also the only test applied after an LLM tier. A candidate without an end time can still be auto-created; the Google Calendar sink gives it a 30-minute duration. Candidates below the confidence threshold, with an end before their start, or whose LLM escalation failed go to the pending queue.
- **Dedupe.** The same meeting often arrives from both chat and email. `cuecal run` does not discard a candidate just because its meeting ID is already linked in the state DB. Before auto-creating an event it skips a match with a calendar event, including a hand-made event's conference meeting ID; a meeting without an end time is searched as 30 minutes long. Candidates headed for the pending queue are never skipped this way. For Google Calendar, events with the same meeting ID and a start within 15 minutes represent the same instance: the sink updates that event, while a later start creates a separate event. Zoho matches by start time and title. If the calendar lookup fails during a write, the sink error sends the candidate to the pending queue; the run does not fall back to the state DB link.

Nothing is tied to one person's setup: accounts, calendars, sources, models and thresholds are all configuration.

## Status

| Area | State |
|---|---|
| Package, CLI, config, keyring secrets, SQLite state, plugin registry | Done ([#2](https://github.com/116-Labs/cuecal/issues/2)) |
| Extractor Tier 0 (link regex) and Tier 1 (`.ics` + templates) | Done ([#6](https://github.com/116-Labs/cuecal/issues/6)) |
| Tier 0 decision model (Clef-flash, with Laya as the baseline) replacing the regex gate | Client, `cuecal run` routing, degraded regex fallback and opt-in Workers AI fallback built against mock servers ([#81](https://github.com/116-Labs/cuecal/issues/81)); local model hosting, eval and threshold tuning open ([#21](https://github.com/116-Labs/cuecal/issues/21), [#47](https://github.com/116-Labs/cuecal/issues/47), [#80](https://github.com/116-Labs/cuecal/issues/80)) |
| Gmail, Slack and generic MCP (Zoho Mail/Cliq) sources; broadened fetch and the near-miss CLI (`misses`, `missed`) | Done ([#3](https://github.com/116-Labs/cuecal/issues/3), [#4](https://github.com/116-Labs/cuecal/issues/4), [#5](https://github.com/116-Labs/cuecal/issues/5), [#46](https://github.com/116-Labs/cuecal/issues/46)) |
| `cuecal run` pipeline: source → extract → dedupe → route → sink | Done ([#48](https://github.com/116-Labs/cuecal/issues/48)) |
| Google Calendar sink | Done ([#50](https://github.com/116-Labs/cuecal/issues/50)); open bug: a meeting-ID update can move an earlier recurring instance's event ([#65](https://github.com/116-Labs/cuecal/issues/65)) |
| Google sign-in and calendar picker (`cuecal auth google`) | Built, Calendar scopes only; real sign-in on Windows and macOS unverified ([#51](https://github.com/116-Labs/cuecal/issues/51)). Until Gmail sign-in lands, the Gmail source reports "Gmail not authorized" |
| Pending queue (`pending`, `approve`, `reject`, `edit`) | Done ([#40](https://github.com/116-Labs/cuecal/issues/40)) |
| Pending notifications (desktop, ntfy) | Done ([#41](https://github.com/116-Labs/cuecal/issues/41)); desktop notifications are macOS only, so on Windows and Linux only ntfy delivers |
| Dedupe | Done: meeting-ID matching and start-time/title and hand-made-event matching run in `cuecal run`; the sinks match by `cuecalMeetingId` marker or start time and title when they create ([#39](https://github.com/116-Labs/cuecal/issues/39), [#124](https://github.com/116-Labs/cuecal/issues/124)) |
| Secondary sinks: fan-out with per-sink retry | Done ([#42](https://github.com/116-Labs/cuecal/issues/42)) |
| Google Meet provisioning and provider replacement | Partial: `cuecal run` and `cuecal approve` add a Meet link to events they create without one when `[conference] provision_for = "any_linkless"`. It never replaces another provider's link there, and skips `organizer_only`, because cuecal is always the organizer of what it creates ([#43](https://github.com/116-Labs/cuecal/issues/43)) |
| Calendar mirroring (secondary calendars into the target) | Done; final manual check open ([#17](https://github.com/116-Labs/cuecal/issues/17)) |
| Zoho Calendar sink (MCP write adapter, one-way sync) | Built; tool names unverified against a live Zoho MCP server ([#44](https://github.com/116-Labs/cuecal/issues/44)) |
| Background service (macOS launchd, Windows Task Scheduler) | Done ([#11](https://github.com/116-Labs/cuecal/issues/11), [#89](https://github.com/116-Labs/cuecal/pull/89)) |
| Eval fixture layout | Done ([#52](https://github.com/116-Labs/cuecal/pull/52)); fixture corpus and `cuecal eval` runner open ([#36](https://github.com/116-Labs/cuecal/issues/36), [#37](https://github.com/116-Labs/cuecal/issues/37)) |
| Extractor Tiers 2–3 (local and paid LLM) | Built, tested against mocked providers only ([#8](https://github.com/116-Labs/cuecal/issues/8)); Tier 2 model choice and eval results open ([#121](https://github.com/116-Labs/cuecal/issues/121)) |

The v1 epic is [#1](https://github.com/116-Labs/cuecal/issues/1). Beyond v1: reschedule and cancellation sync ([#12](https://github.com/116-Labs/cuecal/issues/12)), propagating events to Zoho Calendar ([#20](https://github.com/116-Labs/cuecal/issues/20), [#44](https://github.com/116-Labs/cuecal/issues/44)), and local model hosting on the Windows box ([#78](https://github.com/116-Labs/cuecal/issues/78)). Calendar mirroring and Meet provisioning, also planned as post-v1, have already landed; see the table.

For a recurring meeting ID, primary calendar events are tracked per event instance. Secondary sinks still track one delivery per meeting ID and remain associated with the first primary event; syncing additional instances and reschedules is deferred to [#12](https://github.com/116-Labs/cuecal/issues/12).

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

### Install a published release

The `release` branch always points at the newest published [release](https://github.com/116-Labs/cuecal/releases), so one command installs it on macOS, Windows and Linux (it needs `git` on your machine):

```sh
uv tool install git+https://github.com/116-Labs/cuecal@release
```

To upgrade to the newest release:

```sh
uv tool upgrade cuecal
```

Without git, install the wheel attached to a release instead (the URL changes with each version):

```sh
uv tool install https://github.com/116-Labs/cuecal/releases/download/v<version>/cuecal-<version>-py3-none-any.whl
```

Maintainers publish releases from a Mac with `scripts/release.sh` (`--dry-run` builds and smoke-tests without publishing).

### 1. Install as a standalone CLI command (Recommended)

```sh
git clone https://github.com/116-Labs/cuecal.git
cd cuecal
uv tool install --editable .
```

This installs `cuecal` directly onto your `PATH`. You can then run commands directly:

```sh
cuecal init     # writes the default config and creates the state DB
cuecal doctor   # reports config, sink credentials, DB, keyring backend and registered plugins
```

### 2. Or run via `uv run` (Development)

```sh
uv sync
uv run cuecal init
uv run cuecal doctor
```

Working today: `init`, `doctor`, `auth slack`, `auth google`, `run [--once]`, `pending`, `approve`, `reject`, `edit`, `misses`, `missed`, `mirror calendars|prune`, `service install|uninstall|status`, `eval --tier 1|2|3`. Every command accepts `--dry-run` and `-v/--verbose`; `--dry-run` suppresses side effects only in commands that implement it.

### Google sign-in

CueCal signs in to Google with your own OAuth client, so you create one once:

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project and enable the **Google Calendar API**.
2. Configure the **OAuth consent screen**. With a Google Workspace organization, choose user type **Internal**. Otherwise choose **External** and set the publishing status to **In production**: the app may stay unverified, but in **Testing** mode Google expires refresh tokens after 7 days.
3. Create an **OAuth client ID** of type **Desktop app** and download its JSON. Keep it outside the repository.
4. Run, on the machine itself and in a desktop session:

   ```sh
   cuecal auth google --client-json <file>
   ```

Your browser opens on Google's sign-in page; CueCal asks only for `calendar.events` and `calendar.calendarlist.readonly`. Google returns to a one-off listener on `127.0.0.1`, so the browser must run on the same machine: there is no paste-the-URL or remote-host path, and the command fails when no browser can be opened. On Windows, run it in an interactive desktop session, not over SSH: Credential Manager is not readable from SSH sessions.

The credentials, including the OAuth client ID and secret, go into the OS keyring as entry `google` (or the name under `[secrets] google`). CueCal refreshes the access token itself. If Google refuses a refresh (revoked access, or a Testing-mode token past 7 days), commands stop with a message to run `cuecal auth google` again; without `--client-json` it reuses the stored client.

Next, CueCal lists the calendars you can write to and asks you to pick one by number (`--calendar ID` skips the question). The choice is written as `[mirror] target_calendar` in `config.toml`, leaving the rest of the file untouched. The Google Calendar sink creates events there, dedupe searches it, and calendar mirroring writes there too; unset, it is `primary`. The target cannot also be one of `mirror.source_calendars`. Picking a different calendar makes the next run mirror the whole lookahead window into it again. Mirrors already on the old calendar stay there and stop updating, so delete them in Google Calendar if you no longer want them. Stop a running `cuecal run` first: the command refuses while one holds the run lock. If you cancel the picker or the config write fails, the previous sign-in is kept.

### Background service

`cuecal service install` runs `cuecal run --once` every `poll_interval_seconds`, appending its output to `cuecal.stdout.log` and `cuecal.stderr.log` in the platform log dir:

- **macOS:** a launchd agent (`~/Library/LaunchAgents/com.cuecal.agent.plist`).
- **Windows:** a Task Scheduler task named `CueCal`, run as the installing user only while they are logged on (so it can read their Credential Manager vault), from logon and from install time, rounded up to whole minutes. It launches through `conhost.exe --headless`, so no console window flashes. Install it from a desktop session, not over SSH.

Other platforms exit non-zero with "not supported". `cuecal service status` shows the service state (on Windows also the task's last result and next run) and run statistics, and `cuecal service uninstall` removes it.

### Config and data

| What | Default location | Override |
|---|---|---|
| Config (TOML) | platform config dir, e.g. `~/Library/Application Support/cuecal/config.toml` on macOS | `CUECAL_CONFIG` |
| State DB (SQLite) | platform data dir, e.g. `~/Library/Application Support/cuecal/state.db` on macOS | `CUECAL_DB` |

The config holds only keyring entry *names* under `[secrets]`. CueCal refuses to load a config that contains something that looks like a raw token.

Besides `[secrets]`, the loader also accepts the `[thresholds]` (only `auto_create`; everything below it goes to the pending queue), `[gmail]`, `[limits]`, `[notify]`, `[conference]`, `[mirror]`, `[llm]` and `[tier0]` (including optional `[tier0.workers_ai]`) tables and rejects unknown keys; `cuecal init` writes a commented starting config. Configs written by v0.1.1 or earlier contain `[llm].tiers` and `thresholds.pending`, which no longer exist: delete both before upgrading. The new `[llm]` and `[tier0]` keys are documented in the starting config.

`[llm.paid]` names its API key through `api_key_secret`, a key under `[secrets]`; store the key itself in the OS keyring under service `cuecal` with the entry name `[secrets]` gives. `cuecal doctor` and each `cuecal run` check that entry before any extraction; a run without it turns Tier 3 off. Prices (`input_usd_per_mtok`, `output_usd_per_mtok`) are yours to set: there is no built-in price table. `[tier0.workers_ai]` (`enabled = false` by default) likewise takes `account_id`, `api_key_secret` (an entry under `[secrets]`, read from the OS keyring only when `[tier0]` raises `Tier0Unavailable`), `model`, `timeout_seconds` and its own positive `daily_token_cap`; any missing secret, failure, unknown token usage or reached cap falls back to the regex gate. The cap is soft: it is checked before each request, so the request that crosses it still completes. A timeout, connection reset or HTTP error after the request was sent counts as unknown usage and stops Workers AI for that day. `cuecal run --dry-run` never calls Workers AI or writes its usage; Tier 0 then falls back to the regex gate. A valid `.ics` invitation is never dropped by a negative Tier 0 decision on the message text. Finally, the external service is neither required nor verified against live Cloudflare in CI. Without `[llm].timezone`, CueCal reads the system zone from `TZ` or `/etc/localtime`. When neither names an IANA zone (the case on Windows unless `TZ` is set), every LLM-filled candidate goes to the pending queue with a warning, so set `[llm].timezone` there.

`cuecal eval --tier 2` runs the fixtures through Ollama, with your `[llm.local]` or its defaults (`--model` overrides); `--tier 3` needs `[llm.paid]`. Eval usage never counts against the run's daily cap. With `[llm.check]` `enabled = true`, `--tier 2` asks the `[tier0]` host as Tier 2.5 after each Gemma failure and counts what would still reach Tier 3 without calling it. The report then lists those fixtures, the Tier 2.5 results, any `new_invite` fixture Tier 2.5 dropped, and any start it confirmed that differs from the expected one.

`sink` names the primary sink. `secondary_sinks` lists extra sinks that receive each event only after the primary write succeeds. A failed secondary write never undoes the primary event; it is recorded per sink in the state DB, shown with its error under `cuecal service status`, and retried automatically on the next run while the sink stays listed in `secondary_sinks`. Failures for a sink removed from that list are no longer retried and are marked as such in the status output.

After the first write, each secondary copy follows the primary event one-way. Every run re-reads the primary event of each upcoming meeting. A changed title, start/end or join URL is patched into the copy, and a deleted or cancelled primary event deletes it. A failed read of the primary changes nothing. If the secondary refuses an update as a permission error, the meeting goes to the pending queue with the raw upstream error as the reason. `--dry-run` prints the planned updates and deletes.

#### Zoho Calendar

Add `"zoho-calendar"` to `secondary_sinks` and store a Zoho MCP access token as keyring entry `zoho` (service `cuecal`). The sink writes through the tools named in the shipped mapping `zoho-calendar.toml`, in its `[write]` table. To change tool or field names, copy that file to `mappings/` next to your config. `cuecal doctor` checks that the server exposes the create/update/delete tools and that their input schemas accept the title, time, location and description fields. Copies carry the title, time, join URL and a short description only; attendees are never sent. On the first write, an existing Zoho event that starts within 15 minutes of the meeting and has a similar title is patched instead of creating a second one.

## Plugins

Sources, extractor providers and sinks register through Python entry points:

```toml
[project.entry-points."cuecal.sources"]
my-source = "my_package.source:MySource"
```

The groups are `cuecal.sources`, `cuecal.extractors` and `cuecal.sinks`. `cuecal doctor` lists what is registered and flags plugins that fail to load.

## Development

```sh
uv sync
uv run ruff check .
uv run pytest
```

CI runs both gates on every push and pull request. Commits follow [Conventional Commits](https://www.conventionalcommits.org/), and each pull request lands as a single commit.

## License

CueCal is pre-release and not yet licensed for reuse. The source is visible so the project can be developed in the open, but no license is granted yet: all rights are reserved until the first shareable version ships with an open-source license.

Gaal renders its skills (`.claude/skills/gaal-*`, `.agents/skills/gaal-*`) from its templates when it dispatches a run, so they are not committed here; `gaal skills render` writes them locally, to read or to run one by hand.
