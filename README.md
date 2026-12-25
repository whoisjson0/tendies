# Tendies 🍗

A Discord economy where your server earns wages, builds companies, hires friends, funds businesses, and argues about monetary policy. Each Discord server has its own nuggies (`nug`), treasury pool, businesses, and ledger.

**Set it up:** add the bot (`/invite` prints the link). It posts one short welcome with a **Start playing** button, and that's the whole setup. Managers can change where it posts, the tax rate and more with `/settings`, but nothing needs it. A server where nobody worked that day gets no daily post.

**Start playing:** tap **Start playing** or type `/play`. That card shows your money and job, and always has one button for the next thing worth doing: find a job, clock in, work your shift, start a company. Wages arrive at midnight. `/help` is one short screen if you want the rules, and `/bug` drafts a public [GitHub issue](https://github.com/whoisjson0/tendies/issues) for you to submit.

Production days follow the desktop server's local calendar, including DST. Weekdays run midnight to midnight; Friday wages settle at Saturday midnight. Markets close on weekends. Investment, share purchases, dividends, and acquisition acceptance reopen Monday; there is no pending-trade queue. `/market` shows prices. New shares come from companies raising money; existing ones change hands between players with `/sell`.

[DESIGN.md](DESIGN.md) is the complete gameplay and operating contract, including accounting, time, failure recovery, and deferred features.

[CHANGELOG.md](CHANGELOG.md) lists what changed and when.

## Development

Requires Git, [uv](https://docs.astral.sh/uv/getting-started/installation/), and Python 3.12 (uv can install it). Checks need no Discord token, SSH, or deployer, so this works in cloud-agent checkouts:

```sh
git clone https://github.com/whoisjson0/tendies.git
cd tendies
./scripts/pipeline.sh check
```

To run a development bot, create a **separate Discord application/token** and use a separate database:

```sh
cp .env.example .env
chmod 600 .env
# Edit .env to supply the DEVELOPMENT token.
uv run tendies
```

Enable **Message Content Intent** and **Server Members Intent** in the [Discord Developer Portal](https://discord.com/developers/applications). Invite with `bot` and `applications.commands` scopes and View Channels, Send Messages, Embed Links, Read Message History, and Use External Emojis permissions (`347136`, `INVITE_PERMISSIONS` in `config.py`; the bot's own glyphs are custom emojis from another server). Turn on **Public Bot** in the portal if other people should be able to add it. Slash commands register at startup; if an older invite lacks application-command access, reauthorize the bot with both scopes. Joining a server sets up its economy, and commands do the same if that was missed.

The bot suppresses all mentions globally. It pings only the person a message is about: a company's owner when someone applies or bids for the company, an applicant who got hired, and people who asked for clock-in reminders. Without **Embed Links**, it asks for the missing permission in plain text instead of failing silently. Calendar-mode startup that finds the stored game day ahead of the host's local today (leftover from an accelerated playtest or `$setday`) snaps the cursor back to today without settling anything.

| Setting | Behavior |
|---|---|
| `DISCORD_TOKEN` | Required bot token. Use distinct production/development applications. |
| `DATABASE_URL` | Development example uses `sqlite+aiosqlite:///tendies-dev.db`; production path comes from `deploy.toml`. |
| `COMMAND_PREFIX` | `$` by default. Mentioning the bot always works too. |
| `MANAGER_ROLE` | `Tendies Manager`; Manage Server permission also grants Manager access. |
| `GAME_TIME_MODE` | `calendar` by default; `accelerated` explicitly enables development intervals. |
| `GAME_TIMEZONE` | Optional IANA zone; unset means the host's timezone, with DST. |
| `TICK_INTERVAL_SECONDS` | Only used in accelerated mode. Example: `60`. Does not shorten production days. |
| `GITHUB_REPOSITORY` | `whoisjson0/tendies`, used for `/bug` issue links. |
| `TENDIES_HEALTH_FILE` | Production readiness heartbeat path; normally set by `deploy.toml`. |

For fast playtesting, set `GAME_TIME_MODE=accelerated` and `TICK_INTERVAL_SECONDS=60` in the development environment. `$setday` and `$forcetick` are available only in that mode. Tests use isolated databases and never connect to Discord.

## Commands

Everything can be played from these. Answers are private to whoever asked, except the moments worth sharing: a company opens, someone gets hired, a round opens or takes an investment, shares go up for sale or sell, a buyout, a streak bonus of 5 days or more.

| Command | What it does |
|---|---|
| `/play` | Your card, with a button for the next step. Clocking out, leaving a job and your shift are here too |
| `/jobs` | Who's hiring, with a menu to apply. State jobs hire you on the spot |
| `/clockin` | Clock in for today |
| `/balance` | Wallet, shares, streak, reminders |
| `/found` | A form to start a company, with the price up front |
| `/company [ticker]` | Your company's controls: post or take down a job, applicants, staff, add or raise money, dividends, buyout offers. With a ticker, anyone's company |
| `/market` | Prices, companies raising money, shares for sale, how the economy is doing |
| `/sell [ticker]` | A form to put shares up for sale |
| `/leaderboard` | The richest players |
| `/settings` | Managers: where I post, daily post on or off, tax, events, stats, printing money |
| `/help`, `/invite` | One-screen rules, and the link to add the bot elsewhere. These two also work in DMs |
| `/bug` | Drafts a public GitHub issue, labelled `bug` and `from-discord`; you review and submit it |

Every feature also has a typed command, and both run the same code. `$help` lists them all and `$help <command>` explains one. Typed commands answer in the channel; mentioning the bot works in place of `$`. The ones that can't be undone, such as `$accept` and `$fire`, ask before doing anything.

| Who | Typed commands |
|---|---|
| Anyone | `$play`, `$balance` (`$bal`), `$jobs [page]`, `$apply <id>`, `$clockin`, `$clockout`, `$reminders on/off`, `$quit [ticker]`, `$market [page]` (`$stocks`), `$leaderboard` (`$rich`), `$pool`, `$today`, `$company [ticker]`, `$found <ticker> <name> <industry>`, `$help [command]`, `$invite` |
| Shareholders and investors | `$sell <ticker> <shares> <price>`, `$listings [ticker] [page]`, `$buy <id>`, `$unlist <id>`, `$invest <ticker> <amount>` |
| Owners | `$postjob <ticker>`, `$closejob <ticker>`, `$applicants <ticker>`, `$hire <ticker> <letter or @user>`, `$fire <ticker> @user`, `$promote @user <percent>`, `$deposit <ticker> <amount>`, `$raise <ticker> <amount> <percent>` (`$fundraise`), `$closeround <ticker>`, `$dividend <ticker> <amount>` (`$div`), `$acquire <yours> <target> <amount>`, `$accept <acquirer> [target]`, `$decline <acquirer> [target]` |
| Managers | `$channel [#channel, here, on, off, default]`, `$taxrate <percent>`, `$event <industry or all> <strength> <headline>`, `$print <amount>`, `$stats` (`$macro`, `$dashboard`) |
| Managers, accelerated mode only | `$setday <weekday>`, `$forcetick` |

Amounts accept `5000`, `5,000`, `1.5M` and K/M/B/T. A percent can be `10`, `10%` or `0.5`, and a bare number is always a percent, so a tax of `0.15` is 0.15%, not 15%. Share counts can also be `25%` (of what you hold) or `all`.

Clock-in streaks pay one-time taxed bonuses at 3, 5, 10, 20, and 60 business days, and weekends don't break them. Each day also has one short shift that can tip, or a side gig on weekends. A worker who is clocked in cannot be fired or lose their shift through an acquisition.

## Production on desktop

The checked-in configuration targets `ssh desktop`, running as Jason's **systemd user service**. `deployer` is maintained separately in `~/Code/deployer` on the development Mac. The desktop has a provisioned copy of its release engine under `~/.local/share/tendies/tools/deployer` for local polling deployments. No self-SSH key or inbound deployment API is required.

- Bot service: `deployer-tendies.service`, `Restart=always`, three-second restart delay; user lingering starts it at boot.
- Releases: `/home/jason/.local/share/deployer/tendies/releases/` with a `current` symlink.
- Persistent SQLite: `/home/jason/.local/share/tendies/tendies.db`.
- Readiness: `/home/jason/.local/share/tendies/health.json`.
- Secrets: deployer's protected `.deployer/environment` outside releases.
- Backups: `/home/jason/.local/share/tendies/backups/`.

Create your local production environment file once:

```sh
cp .env.prod.example .env.prod
chmod 600 .env.prod
# Edit DISCORD_TOKEN. Do not put the development database URL in this file.
./scripts/pipeline.sh deploy-dry-run
./scripts/pipeline.sh deploy
./scripts/pipeline.sh status
```

The script tests a clean committed checkout, records the source revision, and invokes `deployer deploy --env .env.prod`. `TENDIES_SECRETS_FILE` can select another local file. This uses deployer's supported credential transfer: SSH to a `0600` environment file, excluded from uploads, available to the running service but not setup/build commands. Values in the file override `[env]`, so keep production paths in `deploy.toml` unless deliberately changing them. A failed release restores the preceding code, environment, and service configuration.

Remote setup uses `uv sync --frozen --no-dev`, then readiness must show a live process, a fresh Discord-ready heartbeat, the expected release, and a readable SQLite database. Local tests alone are not sufficient deployment evidence. Runtime uses one exclusive SQLite lease plus serialized transactions; do not start a second bot against its database.

## PRs, cloud agents, and automatic releases

1. Make a branch and edit code/docs. Run `./scripts/pipeline.sh check`.
2. Open a PR. GitHub Actions runs the same check on a clean Linux checkout using locked dependencies, with no production secrets.
3. Merge a passing PR into `main`.
4. Desktop's `tendies-poll.timer` checks approximately every five minutes (plus up to 45 seconds of jitter), fetches `main`, creates an isolated candidate checkout, runs the checks again, and deploys using the same deployer release engine. No changed revision means no deployment.
5. A failed check keeps the current release. A failed activation triggers deployer's restore behavior. Inspect logs if polling fails.

The poller reuses the protected production environment rather than checking credentials into Git. It does not poll feature branches or execute unmerged PRs. Anyone who can merge code to `main` can change production behavior; keep merge access limited. The repo's required CI check is `test`.

The initial host setup installs uv and Python 3.12, provisions the deployer package, and clones the public repository into `~/.local/share/tendies/source`. Once the first release is healthy, enable the timers on desktop:

```sh
ssh desktop '~/.local/share/deployer/tendies/current/scripts/pipeline.sh install-timers'
```

Poll/backup units live in `scripts/systemd/`; these are specific to this desktop's paths. Porting to another user/server requires updating `deploy.toml`, units, and the adapter's deployer path. The future authenticated deployer MCP service can reuse these commands; this release exposes no deployment port.

## Operations, backups, and rollback

```sh
./scripts/pipeline.sh logs --lines 80
./scripts/pipeline.sh restart
./scripts/pipeline.sh backup
./scripts/pipeline.sh backup-fetch
./scripts/pipeline.sh rollback
```

Backups use SQLite's online backup API, verify the snapshot with `PRAGMA quick_check`, use private permissions, and retain the newest 30. The daily timer and predeployment setup create backups; `backup-fetch` copies snapshots to this checkout's ignored `.backups/` directory for an additional machine copy. Regularly copy snapshots off desktop: same-disk backups cannot survive disk loss. Runtime data is never part of a release upload.

Before deliberately rolling back, pause polling so it does not immediately redeploy the current `main` revision:

```sh
ssh desktop 'systemctl --user stop tendies-poll.timer'
./scripts/pipeline.sh rollback
```

Rollback restores code/environment, **not player data**. Fix or revert the offending commit through a PR, then restart polling when ready. Restore data only deliberately, with the bot stopped:

```sh
ssh desktop
systemctl --user stop tendies-poll.timer
systemctl --user stop deployer-tendies.service
~/.local/share/deployer/tendies/current/scripts/pipeline.sh restore-local /absolute/path/to/backup.sqlite3 --confirm
systemctl --user start deployer-tendies.service
# Check service and heartbeat before restarting the poll timer.
systemctl --user start tendies-poll.timer
```

A restore first preserves the existing database, verifies the selected snapshot, and replaces the stopped database. Tests exercise restoration on disposable copies. Never copy only a live SQLite `.db` file while ignoring its WAL; use the backup command. SQLite files survive service crashes and reboots. Startup recovers missed calendar closes without inventing attendance or paying a date twice.

Useful diagnostics:

```sh
ssh desktop 'systemctl --user status tendies-poll.timer tendies-backup.timer'
ssh desktop 'journalctl --user-unit tendies-poll.service -n 80 --no-pager'
ssh desktop 'cd ~/.local/share/deployer/tendies/current && /usr/bin/python3 src/tendies/ops.py healthcheck'
```

## Source layout and contribution expectations

`services/` implements game rules without Discord. `money.py` owns cash/ledger operations; `tick.py` settlement; `scheduler.py` local calendar recovery; `valuation.py` live and closing quotes; `db.py` transaction serialization; `models.py` schema. `ui/` holds every card, button, menu and form, and `ui/core.py` is the one path they all go through; `cogs/` maps slash and typed commands onto them, with `/bug` in `feedback.py` and the welcome in `server.py`. `tests/ui_harness.py` drives the real bot with raw Discord payloads. `health.py` provides the process lease/heartbeat; `ops.py` provides backup/restore/readiness tooling. `scripts/pipeline.sh` is the operator/cloud entry point.

Add a regression for a reported bug, preserve guild isolation and accounting invariants, and update DESIGN/README when behavior changes. Schema changes need an explicit migration and restore plan: `create_all` does not alter existing columns. Do not check in `.env*`, databases, backups, tokens, or local machine state. Do not run production tokens in cloud tests. The test suite covers core rules and command behavior; Discord connection and real user interactions still need deployment verification.
