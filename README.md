# Job alert Discord bot

A Discord bot that watches public job listings and posts new matches into the channels you
configure, with optional e-mail copies. It needs **no API keys for job sites**: it reads public,
logged-out pages and keyless feeds. The only credentials it uses are your own: a Discord bot token,
a Postgres connection string, and (optionally) a Brevo key for e-mail.

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Where jobs come from](#where-jobs-come-from)
- [How a job is matched](#how-a-job-is-matched)
- [Commands](#commands)
- [E-mail alerts](#e-mail-alerts)
- [Company watchlist](#company-watchlist)
- [Database](#database-prisma-postgres-free-plan-friendly)
- [Setup](#setup)
- [Deploying](#deploying)
- [Operating the bot](#operating-the-bot)
- [Configuration reference](#configuration-reference)
- [Security and privacy](#security-and-privacy)
- [Troubleshooting](#troubleshooting)
- [Project layout](#project-layout)
- [Tests](#tests)

## Features

- **Hourly alerts.** Every hour each active watch posts the jobs that appeared since the last run,
  to the channel it was created in. Every new job is posted, not just the first few.
- **Catch-up search.** `/jobs since:6h` finds what you missed while away (10 minutes to 7 days).
- **Per-channel watches.** A watch is a job title list, a years-of-experience range, a location
  and a work type (onsite, hybrid, remote). A channel can have several.
- **Editable watches.** `/watch edit` changes any option without recreating the watch, and never
  reposts jobs that were already posted.
- **E-mail copies.** A watch can e-mail the same hourly jobs to up to 10 addresses, all new jobs in
  one e-mail with a link per job.
- **Company watchlist.** `/companywatch add` follows specific companies (e.g. Google, Stripe). Each
  company watch has its own filters and sends only the matching jobs, by e-mail, Discord, or both.
- **Nine sources**, mixing job boards, remote feeds and company career boards.
- **Survives restarts.** Watches and "already posted" memory live in Postgres.
- **Polite and cheap.** Rate-limited, cached, and built around a free Postgres plan.

```
/watch add role:software engineer yoe_min:3 yoe_max:10 location:India or remote
/watch add role:backend engineer emails:me@example.com, team@example.com
/watch edit watch_id:1 location:Bangalore, Hyderabad workplace:hybrid+remote
```

## How it works

The bot is a single long-running Python process. It keeps one outbound connection to Discord and
wakes up on a timer. Nothing connects *to* the bot except the optional health check.

```mermaid
flowchart TD
    timer[Hourly timer] --> windows[Pick a look-back window per source]
    windows --> collect[Fetch each source and filter by the watch]
    collect --> fresh[Drop jobs already seen in this channel]
    fresh --> enrich[Read years of experience from detail pages, within a budget]
    enrich --> accepted[Accepted jobs]
    accepted --> discord[Post all jobs to the channel]
    discord -->|delivered| seen[Mark jobs as seen in Postgres]
    seen --> mail[Background task: e-mail the same jobs]
    discord -->|failed| retry[Not marked seen, retried next hour]
```

Step by step, for each active watch:

1. **Window.** Each source is asked for jobs posted since it last worked successfully (plus a small
   margin), at least 65 minutes and at most 24 hours back. A source that was down for a while
   therefore catches up when it returns.
2. **Collect and filter.** The source is fetched (results are cached for 10 minutes, so watches
   with the same search share one request) and each job is checked against the watch.
3. **Baseline for undated sources.** Some sources (Instahyre) show no posting date. The first time
   a watch sees such a source, the bot only records what is already listed, so your channel is
   not flooded. After that, only listings it has not seen are posted.
4. **Skip what was already posted.** A job is "seen" per channel, keyed by source and job id.
5. **Read experience from the listing.** Where a source does not state years in its list view
   (LinkedIn), the bot may open the job's public detail page to read it, within a fixed budget per
   run. Jobs that do not fit the experience range are dropped; jobs whose years cannot be read
   are still posted, just without a years label.
6. **Post.** All accepted jobs are sent to the channel, newest first, in messages of up to 10 job
   cards. The optional role ping is on the first message.
7. **Remember.** Only after Discord accepted the post are the jobs marked as seen. If posting
   failed, nothing is marked, so the same jobs are retried next hour.
8. **E-mail.** If the watch has addresses and e-mail is configured, a background task sends one
   e-mail per address using the **same list** of jobs. Nothing is searched or filtered again, and
   the e-mail never delays or blocks Discord.

`/jobs` is a separate, on-demand search. It uses the same fetching and filtering, never marks jobs
as seen, and never sends e-mail.

## Where jobs come from

| Source | How it is read | Has post time |
| --- | --- | --- |
| LinkedIn | Public guest search (the "posted within" window), plus the public job page for experience | yes (approximate, "20 minutes ago") |
| Instahyre | The public search the site itself uses, plus one detail request per new job for its experience range | **no** |
| Remote OK | Public JSON feed | yes |
| Himalayas | Public search API (role, country, seniority, newest first) | yes |
| Jobicy | Public JSON feed (last 7 days) | yes |
| We Work Remotely | Public RSS | yes |
| Ashby, Greenhouse, Lever, SmartRecruiters | Company career boards listed in [`companies.json`](companies.json) | yes |
| Workday | Per-company `*.myworkdayjobs.com` careers sites listed in `companies.json` | yes (list dates often relative) |

Ashby, Greenhouse, Lever, SmartRecruiters and Workday are not search engines: each company
publishes its own openings. There is no public "list every company" API, so the bot follows a
**curated** list in `companies.json`. Edit it freely.

- **Ashby / Greenhouse / Lever / SmartRecruiters:** slug = last part of the board URL
  (`jobs.ashbyhq.com/<slug>`, `boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`,
  `jobs.smartrecruiters.com/<id>`).
- **Workday:** full careers URL or `{tenant, wd, site, label}` (e.g.
  `nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite`). Workday needs POST and may be blocked
  by Cloudflare from some cloud IPs; failed boards are skipped.

Enable **any combination** of those five board sources (1–5) via `ENABLED_SOURCES` (comma
separated). The default turns all five on. Unknown slugs / boards are skipped and logged.

Turn a source off by removing its name from `ENABLED_SOURCES`.

Good to know:

- **Instahyre shows no posting dates.** `/jobs` leaves it out unless you pass
  `include_undated:True`, and labels its results "posting date not shown by site".
- **LinkedIn does not filter experience or remote reliably.** Its public search ignores the
  work-type filter, so work type and years come from the title and from text the bot can read. A
  remote-only watch only gets LinkedIn jobs that say "remote". Other sources have real
  experience ranges or "N years" text.
- **LinkedIn sometimes answers 429 at random.** The bot retries a few times with a growing pause,
  keeps whatever it already collected, and only then treats the site as blocking it (a 15 minute
  cool-down).
- **Sites sometimes block cloud/datacenter IPs** (HTTP 403/429). A blocked source is skipped and
  retried later, and the channel gets **one** short notice after 3 failed hourly runs. The other
  sources keep working. A home or residential connection is the most reliable.
- **Polite on purpose:** one request at a time per site, at least 2 seconds apart, no cookies, no
  proxies, no captcha solving, and shared caches so several channels do not multiply requests.

## How a job is matched

A job must pass all of these for a watch (or a `/jobs` search):

- **Title.** At least one of the `role` titles matches the job title. Up to 5 titles per watch.
- **Experience.** When the listing states years, its range must overlap yours. With `yoe_min:3
  yoe_max:10`, a 2-5 or 8-12 year job matches; 0-1 or 12-15 does not. The bot only uses years the
  listing actually states (a range, "5+ years", "3 yrs of experience"), never a guess from the
  title. Titles such as `Senior`, `Staff`, `Principal` or `SDE II` are used to filter LinkedIn jobs
  whose years are not stated. If a listing does not state years, the card shows none.
- **Location.** One of your locations (up to 4) appears in the job's location, or the job is
  remote and your search includes remote. `India or remote` means India plus remote jobs;
  `remote` alone means remote jobs open to India.
- **Work type.** `workplace` is `any` (onsite, hybrid or remote) or a mix. A job whose work type
  the site does not state still matches onsite and hybrid searches.
- **Not a duplicate.** The same company, title and location from two sources is shown once.

Each job card shows the title (linked), company, location, years (only if stated), the work-type
badge, how long ago it was posted, and the source.

## Commands

| Command | Who | What it does |
| --- | --- | --- |
| `/watch add` | Manage Channels | Save an hourly alert for this channel |
| `/watch edit` | Manage Channels | Change any option of an alert; only the options you fill in change |
| `/watch list` | anyone | Show this channel's alerts (e-mail addresses are never shown, only how many) |
| `/watch pause`, `/watch resume`, `/watch remove` | Manage Channels | Manage an alert by its number |
| `/companywatch add` | Manage Server | Watch named companies (by e-mail, Discord, or both) |
| `/companywatch edit`, `/companywatch list` | Manage Server (`list`: anyone) | Change or show company watches |
| `/companywatch pause`, `/companywatch resume`, `/companywatch remove` | Manage Server | Manage a company watch by its number |
| `/jobs` | anyone | Search now. With no `role`, uses this channel's watches |
| `/botstatus` | Manage Server | Source health and database statements used |
| `/botaccess set`, `/botaccess clear`, `/botaccess show` | Manage Server | Choose, remove or show the role that may use the bot (see below) |

### Letting a role use the bot

By default `/watch` needs **Manage Channels** and `/companywatch` and `/botstatus` need **Manage
Server**. To let a group of people use the bot without handing out those permissions, pick one
role:

```
/botaccess set role:@Job-hunters
```

- Everyone holding that role can use `/watch`, `/companywatch` and `/botstatus` in **any channel**,
  whatever their other permissions. People with the normal permissions keep working too.
- **Only Manage Server can change it.** Role members cannot give access to others, and `/botaccess`
  itself is hidden from them.
- `/botaccess show` tells you the current role, `/botaccess clear` removes it. `@everyone` is
  refused. One role per server. If the role is deleted in Discord, nobody has access through it
  until you choose a new one.
- It does not override Discord itself: members still need Discord's **Use Application Commands**
  permission in the channel (and the bot needs **Send Messages** and **Embed Links** there to post
  jobs). A server admin can also restrict commands per role or channel under Server Settings,
  Integrations.
- The bot reads the member's roles from the command Discord sends, and keeps the chosen role in
  memory, so the check costs no database statement. Saving the role is one statement.

### `/watch add`

| Option | Meaning |
| --- | --- |
| `role` | One or more titles, comma separated (`software engineer, backend developer`). Required. |
| `yoe_min`, `yoe_max` | Years of experience, default 0 to 50. |
| `location` | `India`, `Bangalore, Hyderabad`, or `India or remote`. Default `India`. |
| `workplace` | Dropdown: `any` (default), `onsite`, `hybrid`, `remote`, `onsite+hybrid`, `hybrid+remote`, `onsite+remote`. |
| `notify_role` | A Discord role to ping with each hourly post. The role must be mentionable, or the bot needs **Mention Everyone**. |
| `emails` | Comma separated e-mail addresses (up to 10) that also get each hourly update. See [E-mail alerts](#e-mail-alerts). |

### `/watch edit`

`/watch edit watch_id:3 ...` takes the same options and changes **only the ones you pass**. The
number comes from `/watch list`.

- `clear_notify_role:True` stops pinging a role (`notify_role` sets a new one).
- `emails` **replaces** the whole list. `emails:none` removes every address.
- Changing `role`, `yoe_*`, `location` or `workplace` rebuilds the search. Jobs that were already
  posted are not posted again, and the watch keeps its "already seen" memory.
- Checks: `yoe_min` cannot exceed `yoe_max`, at least one job title is required, and invalid
  e-mail addresses are rejected with the list of bad entries.
- The reply is visible only to you.

### `/jobs`

`/jobs since:24h role:... yoe_min:... yoe_max:... location:... workplace:... private:True
include_undated:True`

- `since`: `30m`, `1h`, `6h`, `24h`, `3d` ... between 10 minutes and 7 days (default `24h`).
- Without `role`, it runs this channel's watches (active ones first).
- Shows up to the newest **100** matches, in messages of 10. The reply starts with a `Searched:`
  line echoing the exact query that was run, so you can check it.
- `private:True` shows the result only to you. `include_undated:True` also lists Instahyre.
- One search per user every 30 seconds, and at most two searches at once across the bot.

### Limits

10 watches per channel, 50 per server, 5 job titles and 4 locations per watch, 10 e-mail
addresses per watch. Company watches: 10 per server, 8 companies per watch.

## E-mail alerts

A watch can also e-mail its hourly results through [Brevo](https://www.brevo.com) (free plan:
300 e-mails a day).

- **One e-mail per address per hourly run**, holding **all** the new jobs, each with its link
  (HTML and plain text). Nothing is sent when there are no new jobs.
- **Recipients do not see each other.** Each address gets its own copy.
- **Non-blocking.** The e-mail is sent after the Discord post, in the background. A slow or failing
  e-mail provider never delays Discord, never stops jobs being marked as seen, and never fails
  the hourly run. Errors are only logged.
- **Same jobs, no recomputation.** The e-mail reuses the list already found for Discord.
- **Only after Discord succeeds.** If the Discord post fails, the jobs are retried next hour and
  the e-mail goes out then, so you never get the same jobs twice.
- **Best effort.** It is not queued in the database: if the bot restarts while an e-mail is being
  sent, that e-mail is not retried. A rejected request (bad key, unverified sender) is logged and
  not retried; rate limits and server errors are retried twice.
- **Only the hourly alerts send e-mail.** `/jobs` never does.
- **Privacy.** Addresses are stored in your Postgres database (column `jobbot_watches.emails`).
  `/watch list` shows only a count, and the logs contain only recipient counts, never addresses.
  Each e-mail's footer tells recipients how to be removed (a server admin runs `/watch edit`).
- **Daily allowance.** Brevo's free plan allows 300 e-mails a day, counted per recipient. Several
  watches with several addresses that all have new jobs every hour can reach that. When the limit
  is hit, sends fail and are logged.

### Setup

Values go in the server's `.env` only, never in git:

```
BREVO_API_KEY=your Brevo API key, starts with xkeysib- (SMTP & API -> API Keys; not an SMTP key, which starts with xsmtpsib-)
BREVO_SENDER_EMAIL=an address you verified in Brevo (Senders, Domains & IPs -> Senders)
BREVO_SENDER_NAME=Job Alerts
```

1. Create a Brevo account and an **API key** (the HTTP API is used, not SMTP).
2. Verify a **sender** address. Brevo only sends from a verified sender.
3. If your Brevo account has *authorised IPs* turned on (Security -> Authorised IPs), add the
   public IP of the machine that runs the bot, or the API answers `401 unrecognised IP address`.
4. Put the three variables in `.env` and restart the bot.

A Gmail address can be verified as a sender, but mail from it may be filtered to spam; an address
on your own domain, authenticated in Brevo, is much more reliable. Without the key and sender the
bot works as before and simply does not send e-mail (the `/watch` replies say so).

## Company watchlist

A company watch follows a list of companies instead of a search. It uses the same hourly fetch as
every other watch, keeps only jobs from those companies, and delivers them your way.

```
/companywatch add companies:Google, Stripe emails:me@example.com
/companywatch add companies:Razorpay delivery:discord notify_role:@Recruiting
/companywatch add companies:Google, Meta delivery:both emails:me@example.com notify_user:@Subhadip
/companywatch edit watch_id:4 companies:Google, Stripe, Atlassian
/companywatch list
```

**Delivery** (`delivery`, default `email`):

| Choice | What happens |
| --- | --- |
| `email` (default) | Matching jobs go to the watch's addresses. Discord is not used. |
| `discord` | Matching jobs are posted to the channel where the watch was created. |
| `both` | Both of the above. Discord and e-mail are each sent once. |

- **Nothing is sent when nothing matches.** No e-mail and no Discord message for an hour with no
  matching jobs.
- **Mentions** (`notify_role`, `notify_user`) are used only with Discord delivery. For e-mail-only
  watches they are ignored; the bot says so when you set them.
- **Each company watch has its own filters**: `role`, `yoe_min`, `yoe_max`, `location` and
  `workplace`, the same options as `/watch add`. The defaults are `software engineer`, any years,
  `India`, any work type.
- **Needs Manage Server** (or the bot access role from `/botaccess set`). Creating, editing, pausing
  and removing company watches is restricted, because they can e-mail people outside the server.

### How a company watch matches

- **Company name.** Whole words, case-insensitive, legal suffixes ignored. `Google` matches
  `Google`, `Google India Pvt. Ltd.` and `Google Cloud`. It does not match `Metadata`.
- **Everything else** is the same as a normal watch: title, experience, location and work type
  (see [How a job is matched](#how-a-job-is-matched)).
- **Up to 8 companies** per watch, separated by commas. `companies` **replaces** the whole list on
  `/companywatch edit`.

### Computed once

A company watch does not run its own search. Its jobs come from the same hourly collection as the
other watches, and each job's detail page is read at most once per run however many watches
match it. Watches that share the same search share one collection. Each company watch keeps its
own "already sent" memory, so one watch never hides jobs from another.

LinkedIn is the exception. Its public search has no company filter, so the bot searches LinkedIn
by company name: a company watch that includes LinkedIn runs **one LinkedIn search per company**
each hour (at most 8 per watch). That is the extra load a company watch adds.

### Delivery never blocks Discord

The e-mail is sent in the background, after the Discord step, exactly as for normal watches. A
failed Discord post means nothing is marked and no e-mail goes out, and both are retried next hour.
A failed e-mail is logged and does not stop Discord or the next watch.

### Limits and notes

- An **e-mail-only** company watch waits (without losing jobs) when e-mail is not configured in the
  bot, and the `/companywatch` reply tells you so.
- A company watch posts to the channel it was created in, and skips jobs that channel has already
  received from a normal watch.
- Company watches do not appear in `/watch list`, and `/watch` commands refuse their numbers.
- Brevo's daily allowance (300 e-mails on the free plan) applies to company e-mails too.

## Database (Prisma Postgres free plan friendly)

The bot stores watches, which jobs were already posted, per-watch baselines and source health in
**Postgres**. Any Postgres works. [Prisma Postgres](https://www.prisma.io/postgres) free plan
(200,000 operations per month, one SQL statement = one operation, `BEGIN`/`COMMIT` count too) is
plenty, because the bot is built around that budget:

- Everything is cached in memory. Reading watches, checking "already seen" and `/jobs` cost **0**
  statements.
- Writes are single batched statements (no explicit transactions).
- A normal hourly run costs **1-4 statements**; startup costs 2-3. That is roughly 1,000-3,000 a
  month, so well under 200,000 even with many channels.
- `/health` never touches the database.
- Seen-job rows older than 14 days are deleted once a day.

| Table | Holds |
| --- | --- |
| `jobbot_watches` | One row per watch: channel, role, years, location, work type, ping role, enabled flag, e-mail addresses |
| `jobbot_seen` | Jobs already posted per channel (source, job id, time). This is the "do not repost" memory |
| `jobbot_baselines` | Which undated sources a watch has already recorded |
| `jobbot_source_status` | Per source: last success, consecutive failures, last error. Decides each source's look-back window |
| `jobbot_guild_settings` | Per server: the bot access role chosen with `/botaccess set` |

There is no table of "jobs waiting to be sent": new jobs are found fresh from the sources each
hour, and `jobbot_seen` decides which of them are new. After a restart the bot reloads these
tables, and the look-back window (based on `last_ok_at`) covers the time it was down.

Tables are created automatically on first start. When a newer version adds a column, a small
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` migration runs at startup, so upgrading needs no manual
SQL.

Use the **direct** connection string for your provider. Run the bot as **one** instance (the cache
assumes it is the only writer). If you leave `DATABASE_URL` empty the bot keeps data in memory
only, which is fine for a quick local test but loses everything on restart.

`/botstatus` shows how many statements the current run of the bot has used.

## Setup

### 1. Create the Discord bot

1. <https://discord.com/developers/applications> -> **New Application** -> **Bot** -> **Reset
   Token** and copy it into `DISCORD_TOKEN`.
2. No privileged intents are needed.
3. **OAuth2 -> URL Generator**: scopes `bot` and `applications.commands`; bot permissions **View
   Channels**, **Send Messages**, **Embed Links**. Open the URL to invite the bot.
4. In your server, give the bot access to the channel you want alerts in.

### 2. Configure

```bash
cp .env.example .env        # then fill DISCORD_TOKEN and DATABASE_URL
```

`.env` is in `.gitignore`. See the [configuration reference](#configuration-reference).

### 3. Run it

With Docker:

```bash
docker compose up -d --build
docker compose logs -f
```

Without Docker (Python 3.11+):

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
PYTHONPATH=src python -m jobbot                   # Windows PowerShell: $env:PYTHONPATH="src"; python -m jobbot
```

### 4. Register the slash commands

The first time (and whenever commands or their options change, for example after upgrading to a
version that adds `/watch edit`) start the bot once with `SYNC_COMMANDS=1`, then set it back to
`0`. Syncing is rate limited by Discord, so it never happens on a normal start.

Global commands can take up to an hour to show up. To see them instantly while testing, also set
`DEV_GUILD_ID=<your server id>` for that start.

### 5. Add your first watch

In the channel you want alerts in (you need **Manage Channels**):

```
/watch add role:software engineer yoe_min:3 yoe_max:10 location:India or remote
```

New matching jobs are posted there every hour. Use `/jobs since:24h` to look back.

## Deploying

The bot keeps a Discord connection open, so it must run as an always-on process (not a function
that sleeps). Because state lives in Postgres, the host's disk does not need to persist.

- **Oracle Cloud Always Free VM** is a good fit: it runs 24/7. A 1 GB RAM VM is enough (add a
  little swap). Install Docker, clone the repo, create `.env`, and use the compose file. Oracle may
  reclaim VMs that sit idle for 7 days, so keep an eye on it.
- Free web services on Render/Koyeb go to sleep without traffic, which disconnects the bot. They
  only work if something pings `/health` often enough to keep them awake.
- Your own always-on PC or Raspberry Pi also works well, and a home IP is the least likely to be
  blocked by job sites.

The container runs as a non-root user, restarts automatically (`unless-stopped`), has a health
check, and rotates its logs (5 files of 10 MB).

### Updating a deployed bot

```bash
cd <the folder with the repo>
git pull --ff-only
docker compose up -d --build
```

The bot restarts in about 20 seconds. Watches and "already posted" memory are in Postgres, so
nothing is lost or reposted. If the update adds or changes slash commands, set `SYNC_COMMANDS=1` in
`.env` for that one restart, then set it back to `0`.

## Operating the bot

- **Health:** `GET /health` (port `PORT`, default 8080) returns 200 when the bot is connected. It
  does not touch the database. Set `PORT=0` to turn it off.
- **Logs:** `docker compose logs -f`. Each hourly run logs how many watches ran, jobs posted,
  jobs baselined, source errors and database statements. Each slash command is logged by name.
- **Source health:** `/botstatus` (Manage Server) lists each source's last success, failures and
  the database statements used this session.
- **Outage notices:** after 3 failed hourly runs of a source, each channel with a watch gets one
  short notice. It resets when the source recovers.
- **Pause an alert:** `/watch pause`, `/watch resume`. If a channel is deleted, its watch is
  paused automatically.
- **Edit the company list** in `companies.json`. In `docker-compose.yml`, uncomment the `volumes`
  lines to change it without rebuilding the image.
- **Run one instance only.** The in-memory cache assumes a single writer.

## Configuration reference

All settings are environment variables, normally in `.env` (copy `.env.example`). Real environment
variables win over `.env`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DISCORD_TOKEN` | required | Bot token from the Discord developer portal |
| `DATABASE_URL` | empty | Postgres connection string. Empty = in-memory only |
| `SYNC_COMMANDS` | `0` | `1` for one start after commands change |
| `DEV_GUILD_ID` | empty | With `SYNC_COMMANDS=1`: sync to this server only (instant) |
| `COMPANIES_FILE` | `companies.json` | Ashby / Greenhouse / Lever boards to follow |
| `POLL_INTERVAL_MINUTES` | `60` | How often the bot looks for new jobs (minimum 15) |
| `HTTP_MIN_DELAY_SECONDS` | `2` | Minimum delay between two requests to the same site (minimum 0.5) |
| `ENABLED_SOURCES` | all nine | Comma separated list of sources to use |
| `PORT` | `8080` | Health endpoint port. `0` disables it |
| `LOG_LEVEL` | `INFO` | Python log level |
| `BREVO_API_KEY` | empty | Brevo API key (`xkeysib-...`). Empty = e-mail off |
| `BREVO_SENDER_EMAIL` | empty | Verified Brevo sender address. Needed for e-mail |
| `BREVO_SENDER_NAME` | `Job Alerts` | Name shown as the sender |

## Security and privacy

- **Secrets stay out of git.** `.env` is ignored. `.env.example` contains only empty
  placeholders. Put the Discord token, database URL and Brevo key in `.env` on the server only,
  with restrictive permissions (`chmod 600 .env`).
- **If a secret is ever pasted somewhere public** (chat, a screenshot, a commit), rotate it: reset
  the Discord token, change the database password, and create a new Brevo API key.
- **The bot never logs secrets.** The Brevo key is not printed, and the e-mailer object hides it
  from debug output. Logs contain recipient counts, not e-mail addresses.
- **E-mail addresses** are stored in your database and never shown in Discord: `/watch add` shows
  only how many addresses were saved, `/watch edit` replies are private to the person who ran the
  command, and `/watch list` shows only a count.
- **Permissions.** Creating, editing, pausing and removing watches needs **Manage Channels**.
  `/companywatch` and `/botstatus` need **Manage Server**. Members of the optional bot access role
  (`/botaccess set`) can use all of them. Pings only mention the configured role or user, never
  `@everyone`.
- **Job sites** are only read through public pages and feeds, with no logins or cookies.

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| Slash commands do not appear or are outdated | Start once with `SYNC_COMMANDS=1` (and `DEV_GUILD_ID` for instant results), then set it back to `0`. Global commands can take up to an hour |
| "The application did not respond" | The command took too long, or the bot was restarting. Try again; check the logs |
| Nothing is posted in a channel | Check `/watch list` (is it active?), that the bot can **Send Messages** and **Embed Links** there, and `/botstatus` for source failures. A watch only posts jobs it has not seen before |
| First run of a watch posts nothing for Instahyre | Expected: the first run only records what is listed (baseline) |
| A source keeps failing | Sites block datacenter IPs now and then. It is retried automatically; `/botstatus` shows the last error |
| E-mail says "not set up on this bot yet" | Set `BREVO_API_KEY` and `BREVO_SENDER_EMAIL` in `.env` and restart |
| Logs show `unrecognised IP address` from Brevo | Add the bot machine's public IP to Brevo's authorised IPs |
| Logs show a sender error from Brevo | The sender address is not verified in Brevo |
| E-mail arrives in spam | Use a sender on your own authenticated domain instead of a free-mail address |
| `database is not reachable` | Check `DATABASE_URL`; the bot retries and the command can be run again |
| `/jobs` says "Slow down" | One search per user every 30 seconds |

## Project layout

```
src/jobbot/
  main.py         start-up, signal handling
  bot.py          the Discord client and the hourly loop
  commands.py     /watch, /jobs and /botstatus
  poller.py       the hourly run for every watch
  service.py      fetches all sources, caches results, applies filters
  filters.py      title, experience, location and work-type matching
  publisher.py    posts jobs to a channel
  emailer.py      Brevo client and e-mail content
  emails.py       e-mail address parsing and validation
  formatting.py   Discord job cards
  store.py        in-memory state with Postgres write-through
  models.py       Job, SearchQuery and Watch
  config.py       environment settings
  http.py         polite HTTP client with a circuit breaker
  health.py       /health endpoint
  sources/        one module per job source
companies.json    followed Ashby / Greenhouse / Lever boards
tests/            unit tests with saved fixtures
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Tests use saved fixtures and an in-memory store, so they need no network, database or Discord
connection. They cover filtering, the sources' parsers, the store, the hourly run, the commands'
registration, e-mail address handling and e-mail content, and that e-mail failures never affect
Discord posting.
