# Job alert Discord bot

A Discord bot that watches public job listings and posts new matches into the channels you
configure. It needs **no API keys** for job sites: it reads public, logged-out pages and keyless
feeds.

- Hourly alerts: new jobs from the last hour, per channel.
- `/jobs since:6h` to catch up on anything you missed while away.
- Per-channel setup with a role, a years-of-experience range, and a location.

```
/watch add role:software engineer yoe_min:3 yoe_max:10 location:India or remote
```

## Where jobs come from

| Source | How it is read | Has post time |
| --- | --- | --- |
| LinkedIn | Public guest search (`f_TPR` = "posted within" window) | yes (approximate, "20 minutes ago") |
| Instahyre | The public search the site itself uses, plus one detail request per new job for its experience range | **no** |
| Remote OK | Public JSON feed | yes |
| Himalayas | Public search API (role, country, seniority, newest first) | yes |
| Jobicy | Public JSON feed (last 7 days) | yes |
| We Work Remotely | Public RSS | yes |
| Ashby, Greenhouse, Lever | Company career boards listed in [`companies.json`](companies.json) | yes |

Ashby, Greenhouse and Lever are not search engines: each company publishes its own openings. There
is no public “list every company” API, so the bot follows a **curated** list in `companies.json`
(about 130 boards chosen for India or global-remote software hiring). Edit it freely; a slug is the
last part of the company's board URL, e.g. `jobs.ashbyhq.com/<slug>`. Unknown slugs are skipped and
logged. Polling thousands of boards would take hours, so the list is not exhaustive.

Good to know:

- **Instahyre shows no posting dates.** The first hourly run for a watch only records what is
  already listed (so your channel is not flooded). After that, jobs it has not seen before are
  posted. `/jobs` labels these results as "posting date not shown by site".
- **LinkedIn does not filter experience or remote reliably.** The bot filters on the job title
  (`Senior`, `SDE II`, ...) and on text it can read; remote-only watches only get LinkedIn jobs that
  say "remote". Other sources have real experience ranges or "N years" text.
- Sites sometimes block cloud/datacenter IPs (HTTP 403/429). A blocked source is skipped, retried
  later, and the channel gets **one** short notice after 3 failed hourly runs. The other sources
  keep working. Running from a home or residential connection is the most reliable.
- The bot is polite on purpose: one request at a time per site, at least 2 seconds apart, no
  cookies, no proxies, no captcha solving, shared caches so several channels do not multiply
  requests.

## Commands

| Command | Who | What it does |
| --- | --- | --- |
| `/watch add` | Manage Channels | Save an hourly alert for this channel |
| `/watch edit` | Manage Channels | Change any option of an alert; only the options you fill in change |
| `/watch list` | anyone | Show this channel's alerts (e-mail addresses are never shown, only how many) |
| `/watch pause`, `/watch resume`, `/watch remove` | Manage Channels | Manage an alert by its number |
| `/jobs` | anyone | Search now. `since` is `30m`..`7d`. With no `role`, uses this channel's watches |
| `/botstatus` | Manage Server | Source health and database statements used |

`/watch add` options:

- `role`: one or more titles, comma separated (`software engineer, backend developer`).
- `yoe_min`, `yoe_max`: years of experience (a job matches if its range overlaps yours; for
  3-10, a 2-5 or 8-12 year job matches, 0-1 or 12-15 does not).
- `location`: `India`, `Bangalore, Hyderabad`, or `India or remote`. Typing `remote` on its own
  means remote jobs open to India.
- `workplace`: a dropdown. `any` (default) means onsite, hybrid **or** remote. The others are
  `onsite`, `hybrid`, `remote`, `onsite+hybrid`, `hybrid+remote` and `onsite+remote`. Putting
  `remote` in the location (`India or remote`) always adds remote jobs. A job whose work type the
  site does not state still shows up for onsite and hybrid searches.
- `notify_role`: a Discord role to ping with each hourly post (the role must be mentionable, or
  the bot needs **Mention Everyone**).
- `emails`: comma separated e-mail addresses (up to 10) that also get each hourly update. See
  [E-mail alerts](#e-mail-alerts).

`/watch edit watch_id:3 ...` takes the same options and changes only the ones you pass. Extra
options: `clear_notify_role` (stop pinging a role) and `emails`, which **replaces** the whole list
(`emails:none` removes every address). Jobs that were already posted are not posted again after an
edit.

Limits: 10 watches per channel, 50 per server. Every new job found in an hourly run is posted
(in messages of up to 10 jobs).

## E-mail alerts

A watch can also e-mail its hourly results, through [Brevo](https://www.brevo.com) (free plan:
300 e-mails a day).

- One e-mail per address per hourly run, with **all** the new jobs and a link for each. Nothing is
  sent when there are no new jobs.
- The e-mail is sent after the Discord post, in the background. A slow or failing e-mail provider
  never delays or blocks Discord, and the e-mail reuses the jobs already found (no second search).
  It is best effort: if the bot restarts while an e-mail is being sent, that e-mail is not retried.
- Only the hourly alerts send e-mail. `/jobs` never does.
- Addresses are stored in your Postgres database (column `jobbot_watches.emails`).

Setup (values go in the server's `.env` only, never in git):

```
BREVO_API_KEY=your Brevo API key, starts with xkeysib- (SMTP & API -> API Keys; not an SMTP key, which starts with xsmtpsib-)
BREVO_SENDER_EMAIL=an address you verified in Brevo (Senders, Domains & IPs -> Senders)
BREVO_SENDER_NAME=Job Alerts
```

Brevo only sends from a verified sender. A Gmail address can be verified, but mail from it may be
filtered to spam; an address on your own domain, authenticated in Brevo, is much more reliable.
Without these two variables the bot works as before and simply does not send e-mail.

## Database (Prisma Postgres free plan friendly)

The bot stores watches, which jobs were already posted, and source health in **Postgres**. Any
Postgres works. [Prisma Postgres](https://www.prisma.io/postgres) free plan (200,000 operations
per month, one SQL statement = one operation, `BEGIN`/`COMMIT` count too) is plenty, because the
bot is built around that budget:

- Everything is cached in memory. Reading watches, checking "already seen" and `/jobs` cost **0**
  statements.
- Writes are single batched statements (no explicit transactions).
- A normal hourly run costs **1-4 statements**; startup costs 2-3. That is roughly 1,000-3,000 a
  month, so well under 200,000 even with many channels.
- `/health` never touches the database.
- Seen-job rows older than 14 days are deleted once a day.

Use the **direct** connection string (host `db.prisma.io`). Run the bot as **one** instance (the
cache assumes it is the only writer). If you leave `DATABASE_URL` empty the bot keeps data in
memory only, which is fine for a quick local test.

`/botstatus` shows how many statements the current run of the bot has used.

## Create the Discord bot

1. <https://discord.com/developers/applications> -> **New Application** -> **Bot** -> **Reset
   Token** and copy it into `DISCORD_TOKEN`.
2. No privileged intents are needed.
3. **OAuth2 -> URL Generator**: scopes `bot` and `applications.commands`; bot permissions **View
   Channels**, **Send Messages**, **Embed Links**. Open the URL to invite the bot.
4. In your server, give the bot access to the channel you want alerts in.

## Run it

```bash
cp .env.example .env        # fill DISCORD_TOKEN and DATABASE_URL
```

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

**Slash commands:** the first time (and whenever commands change) start once with
`SYNC_COMMANDS=1`, then remove it. Global commands can take up to an hour to show up. To see them
instantly while testing, also set `DEV_GUILD_ID=<your server id>` for that start.

## Hosting for free

The bot keeps a Discord connection open, so it must run as an always-on process (not a function
that sleeps). Because state lives in Postgres, the host's disk does not need to persist.

- **Oracle Cloud Always Free VM** is the best fit: it runs 24/7. Install Docker and use the
  compose file. (Oracle may reclaim VMs that sit idle for 7 days, keep an eye on it.)
- Free web services on Render/Koyeb go to sleep without traffic, which disconnects the bot. They
  only work if something pings `/health` often enough to keep them awake.
- Your own always-on PC or Raspberry Pi also works well, and a home IP is the least likely to be
  blocked by job sites.

`GET /health` (port `PORT`, default 8080) returns 200 when the bot is connected.

## Configuration

See [`.env.example`](.env.example). Notable settings: `POLL_INTERVAL_MINUTES` (default 60),
`ENABLED_SOURCES` (remove a name to turn a source off), `HTTP_MIN_DELAY_SECONDS`.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Tests use saved fixtures and an in-memory store, so they need no network or database.
