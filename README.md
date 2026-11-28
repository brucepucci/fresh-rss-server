# FreshRSS on Podman

`freshrss` is a small CLI for running a personal [FreshRSS](https://github.com/FreshRSS/FreshRSS) server locally. It manages an everyday server (called **production** here) and, optionally, one separate test server in Podman. It also provides commands for refreshing feeds, moving subscriptions via OPML, and backing up the default account on the production server. FreshRSS itself is configured in the browser.

Both servers are designed for local use with SQLite.

## Who configures what?

| Where | Responsibility |
| --- | --- |
| **This project (`freshrss` CLI)** | Creates, starts, stops, and restarts the production and optional test containers. It configures localhost ports, separate persistent volumes, and when the feed refresh job runs inside each container. It provides commands to update the production image and to back up or restore the default production account on demand. |
| **FreshRSS (in your browser)** | You choose SQLite during setup and manage accounts, subscriptions, and feed refresh intervals. The CLI's `--refresh` controls when the job runs; FreshRSS decides which feeds are due. |
| **You and the host machine** | Install and maintain uv and Podman, make ports and disk space available, and decide whether to [start FreshRSS at boot](#how-do-i-start-freshrss-at-boot). For automatic backups, configure a [host timer](#how-do-i-run-daily-database-backups), choose where to store the files and how long to keep them, and check that backups succeed. |

The CLI sets a Podman container restart policy, but it does not install a host service or backup timer, configure public access, or run a separate database. [Container logs](#how-do-i-find-freshrss-logs) go through Podman, and the CLI reports outcomes for the operations it performs. Journal retention and forwarding are host settings.

## Quick start

**Requirements:** [uv](https://docs.astral.sh/uv/), Podman, and an available host port (`8080` by default). uv creates a local `.venv` with Python 3.10 or newer and installs the `freshrss` command. There are no third-party Python runtime dependencies, and you don't need PHP or SQLite on the host.

From the project directory:

```sh
uv sync --locked
uv run freshrss start
uv run freshrss status
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080), choose **SQLite** in the setup wizard, and create your account. The server listens on localhost only. To sync a desktop or mobile reader, see [How do I connect an RSS client to FreshRSS?](#how-do-i-connect-an-rss-client-to-freshrss). On an existing setup, `start` reuses the container and volumes; adopting uv does not require reinstalling FreshRSS or migrating data.

Use `uv run freshrss --help` to list commands and `uv run freshrss <command> --help` for arguments. If you activate the virtual environment (`source .venv/bin/activate`), you can run `freshrss` directly.

## Commands

Run each command with `uv run freshrss <command>`.

| Command | What it does |
| --- | --- |
| `init-config` | Creates starter configuration files for production and test without overwriting existing files. |
| `start [--port PORT] [--refresh MINUTES]` | Creates or starts the production container, optionally setting the feed refresh schedule. It does not upgrade the image. |
| `stop [--port PORT]` | Stops the production container without removing it or its volumes. |
| `restart [--port PORT]` | Restarts the production container, or starts it if stopped. Use `start` to create it the first time. |
| `test start [--port PORT] [--refresh MINUTES]` | Creates or starts the separate test server with its own feed refresh schedule. |
| `test stop/restart [--port PORT]` | Stops or restarts the existing test server. |
| `test destroy` | After confirmation, removes the test container and permanently deletes its test data and extensions. |
| `cleanup` | Removes leftover FreshRSS update containers once the main container is running. It leaves images, volumes, and other containers alone. |
| `update` | Pulls the latest FreshRSS image and, if it changed, asks before replacing the container while keeping its volumes. |
| `status` | Shows the Podman container state and, while running, the default account's most recent successful feed update in UTC. It does not check HTTP health. |
| `fetch` | Runs FreshRSS's scheduled refresh job now. Normal feed refresh intervals still apply. |
| `backup [FILE]` | Saves the default account's SQLite feed database, including subscriptions, stored articles, and read state. |
| `restore FILE` | Replaces the default account's feed database with a SQLite backup, after confirmation. |
| `backup-settings [FILE]` | Saves the default account's settings, including any stored password hashes, as JSON. |
| `restore-settings FILE` | Replaces the default account's settings from a JSON backup for the same username, after confirmation. It can revert login and API credentials. |
| `import FILE` | Adds subscriptions and categories from an OPML file to the default account. |
| `export [FILE]` | Exports the default account's subscriptions and categories as OPML, without article history or read state. |

`fetch`, backup and restore, and OPML commands require a running, configured container. `FILE` is a path on the host. If an output filename is omitted, the CLI creates a timestamped file in the current directory, or in the configured backup directory for `backup` and `backup-settings`. It never overwrites an existing file.

### Per-instance configuration

Run `uv run freshrss init-config` once to create two optional JSON files:

| Instance | File |
| --- | --- |
| Production | `~/.config/freshrss/config.json` |
| Test | `~/.config/freshrss/config-test.json` |

If `XDG_CONFIG_HOME` is set to an absolute path, the files go under `$XDG_CONFIG_HOME/freshrss/` instead. Initialization doesn't start either server or overwrite existing files. Missing files, omitted keys, and `null` values leave the corresponding CLI or Podman defaults in place. Unknown keys and invalid values are reported with the filename.

Example production `config.json`:

```json
{
  "port": 8080,
  "refresh": "00,20,40",
  "logging": {
    "container_driver": "journald",
    "container_file": null,
    "cli_file": null
  },
  "backup_directory": "~/.local/state/freshrss/backups"
}
```

Example `config-test.json` with refreshes disabled and separate log files:

```json
{
  "port": 8081,
  "refresh": "off",
  "logging": {
    "container_file": "~/.local/state/freshrss/test-container.log",
    "cli_file": "~/.local/state/freshrss/test-cli.jsonl"
  }
}
```

| Setting | What it controls |
| --- | --- |
| `port` | Loopback host port for `start`. An explicit `--port` overrides the file for that invocation. With neither set, new containers use `8080` (production) or `8081` (test); existing containers keep their ports. `stop` and `restart` only check the port if you pass `--port` explicitly. |
| `refresh` | Minutes past each hour for automatic feed refresh, or `"off"` to disable it. `start` uses `--refresh` first, then this setting. With neither set, new containers use `00,20,40`; existing containers keep their schedule. This doesn't schedule FreshRSS image upgrades. |
| `logging.container_driver` | `"journald"` or `"k8s-file"`. By default, a new container inherits Podman's log driver. |
| `logging.container_file` | Optional host path for Podman's container logs. It selects the `k8s-file` driver if you haven't set one. This file uses the Podman log format, not JSON Lines. |
| `logging.cli_file` | Optional host path for CLI operation records in JSON Lines format, one object per operation. If omitted, records go to journald or fall back to stderr. |
| `backup_directory` | Production only. Destination for timestamped `backup` and `backup-settings` files when no `FILE` is supplied. An explicit `FILE` wins, and `export` still defaults to the current directory. No backups are scheduled automatically. |

Use absolute paths or `~/` for paths, create the destination directories first, and keep production and test log files separate. For the examples above, run `install -d -m 700 ~/.local/state/freshrss ~/.local/state/freshrss/backups`. Log retention and backup scheduling remain host responsibilities.

**Applying changes:** CLI log and backup paths take effect on the next command. To change feed refresh on a running container, stop it and then run `start` (or `test start`). Port and container logging options cannot change in place; `start` reports a mismatch rather than replacing the container. To apply those changes now on a CLI-managed instance, back up any data you need, stop the instance, and remove **only** its container (`podman rm freshrss` or `podman rm freshrss-test`, without `--volumes`). The next `start` uses the file settings and reattaches the existing volumes. Set any existing custom port and refresh schedule you want to retain before doing this. A production image upgrade preserves the current port and refresh schedule and uses explicit logging settings from the file, or preserves the existing driver and log destination if none are set.

### Custom ports

`start` defaults to `8080` for a new production container; `test start` defaults to `8081` for a new test container. Both bind to `127.0.0.1` only. To choose a different port, use `--port` when you first create the container:

```sh
uv run freshrss start --port 9000       # http://127.0.0.1:9000
uv run freshrss test start --port 9001  # http://127.0.0.1:9001
```

Once a container exists, the CLI reuses its published port, even when it's stopped. On an existing container, `--port` is an optional check: for example, `freshrss test stop --port 9001` stops the test server only if it's configured for `9001`. The same check applies to `start` and `restart`. A mismatch fails without changing the container. If a port is already in use, Podman reports the conflict; the CLI does not pick a different port for you.

Ports do not identify instances: `start --port 9001` still targets production, not the test server. Podman cannot change an existing container's published port in place, and the CLI does not automatically replace a container to change it. To change the test port when you don't need the test data, run `test destroy`, then `test start --port PORT`. Do not delete production volumes to change the production port.

### Scheduling feed refreshes

Use `--refresh` on `start` or `test start`, or set `refresh` in the [instance config](#per-instance-configuration), to choose when FreshRSS runs its refresh job. Pass a comma-separated list of minutes from `0` to `59` or `off`, not a full cron expression. Leading zeroes are fine. For example, `--refresh 04,24,44` runs the job at `:04`, `:24`, and `:44` every hour. FreshRSS still decides which feeds are due based on their configured refresh intervals.

```sh
uv run freshrss start --refresh 04,24,44
uv run freshrss test start --refresh 10,40
```

With no refresh setting or flag, new containers default to `00,20,40` and existing containers keep their schedule. To change a running server's schedule, stop it first, then start it with the new value:

```sh
uv run freshrss stop
uv run freshrss start --refresh 04,24,44
```

Changing an existing container's schedule requires a Podman version that supports `podman update --env`. It does not recreate the container or remove any data. Production `update` also preserves the configured schedule.

### Running a test server alongside production

```sh
uv run freshrss start
uv run freshrss test start
```

| | Production | Test |
| --- | --- | --- |
| Container | `freshrss` | `freshrss-test` |
| Default URL | `http://127.0.0.1:8080` | `http://127.0.0.1:8081` |
| Podman volumes | `freshrss_data`, `freshrss_extensions` | `freshrss_test_data`, `freshrss_test_extensions` |

Open the test URL and configure a separate SQLite account in the setup wizard. Nothing is copied from production. Use a separate browser profile or a private window for testing logins: browsers can share cookies across ports on the same hostname even though the servers have separate data.

- Run `uv run freshrss test restart` to restart the existing test server, or `uv run freshrss test stop` to stop it and keep its data for later.
- Run `uv run freshrss test destroy` when you want a clean slate. It asks for confirmation before removing the test container and its two named volumes, even if the test server is running. It does not remove the image or touch the production container and volumes. Don't run it concurrently with another test lifecycle command.
- Repeated starts use the same fixed test slot. The `test` commands do not affect production; `status`, `update`, `cleanup`, and account commands without `test` target production only.

### Choosing a backup

Use **OPML** to move subscriptions to another reader. Use **SQLite** to roll back feeds, articles, or read state. Use **JSON** to roll back account settings without changing the feed database. To save both database and settings, run both backup commands:

```sh
mkdir -p ~/freshrss-backups
uv run freshrss backup ~/freshrss-backups/feeds.sqlite
uv run freshrss backup-settings ~/freshrss-backups/account-settings.json
```

These are account backups, not full server backups: they don't cover global configuration, other accounts, or installed extensions. Keep backups and exports private and out of version control. OPML can contain private feed URLs or credentials; only import files you trust.

Both restore commands warn before making changes. Only `y` or `Y` proceeds; Enter cancels. There is no automatic pre-restore backup, so make a fresh backup first if you want to preserve the current state. To automate database snapshots, see [How do I run daily database backups?](#how-do-i-run-daily-database-backups).

### Updating FreshRSS

Back up the database and settings first, then run:

```sh
uv run freshrss update
uv run freshrss status
```

`update` upgrades the FreshRSS container image, not Podman, Python, or this checkout. It leaves the container alone if the image is unchanged, and only pulls the image if no container exists yet. If the image has changed, the CLI prepares a replacement with the existing production port, feed refresh schedule, and named volumes. It uses explicit [container logging settings](#per-instance-configuration) if provided, or keeps the existing driver and destination. A running server briefly stops and restarts; a stopped server stays stopped. Other manually customized container options are not carried over.

New FreshRSS versions may migrate data in the shared volumes. If an update is interrupted, check `podman ps -a` and the container logs before retrying; `freshrss-update` or `freshrss-previous` may remain. The previous container is not a backup: don't start it against data that the new image may have migrated.

Once you've verified the main `freshrss` container is working, run `uv run freshrss cleanup` to remove those leftovers. Cleanup does nothing if neither exists and refuses to proceed if the main container is missing or stopped. It does not force-remove running containers or prune Podman resources. Do not run cleanup while an update is in progress.

## Architecture

```text
uv / .venv: host Python environment
  └── freshrss: installed CLI command
        ├── Podman: freshrss container + production volumes
        │     ├── FreshRSS: web UI and in-container cron
        │     ├── refresh.sh: scheduled refresh outcome logging
        │     └── container.php: account operations via podman exec
        └── Podman: optional freshrss-test container + test volumes
```

- **[`pyproject.toml`](pyproject.toml) and [`uv.lock`](uv.lock):** Define and lock the host Python environment. `[project.scripts]` registers `freshrss` as a console command. uv does not manage the FreshRSS image, Podman, or container volumes.
- **[`config.py`](src/freshrss_server/config.py):** Loads and validates separate JSON settings for production and test from the user's config directory.
- **[`cli.py`](src/freshrss_server/cli.py):** Python standard-library CLI. `argparse` defines subcommands. The CLI invokes Podman without a shell, handles paths and restore prompts on the host, and propagates command failures. For outputs it creates a private temporary file beside the destination and uses a hard link to publish it only on success and only if the destination is unused. Use a local filesystem that supports hard links for exports and backups.
- **[`container.php`](src/freshrss_server/container.php):** Packaged with the CLI but runs with the image's PHP as `www-data`. The CLI passes the helper to `php -r` via `podman exec`, so existing containers need no source mount or custom build. Restore/import data streams in via stdin; backup/export data streams out via stdout. The helper resolves the default account through FreshRSS, uses SQLite's backup API and integrity checks for database snapshots, stages settings before replacing them, and delegates OPML to the upstream FreshRSS CLI.
- **[`refresh.sh`](src/freshrss_server/refresh.sh) and [`refresh.crontab`](src/freshrss_server/refresh.crontab):** The CLI copies these files into the container, not the host's cron directories. The official image's entrypoint still installs the schedule from `CRON_MIN`. The wrapper runs the upstream job as `www-data` and sends one outcome to the container log.
- **Runtime:** Both containers use `docker.io/freshrss/freshrss:latest`, publish their loopback host port to container port `80`, and configure FreshRSS cron via `CRON_MIN` (default: `0,20,40`). Each instance has its own Podman volumes for `/var/www/FreshRSS/data` and `/var/www/FreshRSS/extensions`, which persist independently of the container.

## FAQ

### How do I start FreshRSS at boot?

On a Linux host with systemd, use a **user service** under the same account that runs FreshRSS in Podman. First complete [Quick start](#quick-start) and verify that production works. The service runs the usual `start` command and reads the same production config. With no overrides, it reuses the production container, port, schedule, and volumes. It does not start the test server.

Run `mkdir -p ~/.config/systemd/user`, then save this as `~/.config/systemd/user/freshrss-start.service`. Adjust both executable paths if your checkout is not at `~/GitHub/fresh-rss-server`. `%h` means your home directory.

```ini
[Unit]
Description=Start the FreshRSS production container

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart="%h/GitHub/fresh-rss-server/.venv/bin/freshrss" start
ExecStop="%h/GitHub/fresh-rss-server/.venv/bin/freshrss" stop

[Install]
WantedBy=default.target
```

Enable the service and check its first run:

```sh
systemctl --user daemon-reload
systemctl --user enable --now freshrss-start.service
systemctl --user status freshrss-start.service
```

To start at boot **without logging in**, enable lingering for your account with `loginctl enable-linger "$(id -un)"`. If your host requires admin approval, ask your administrator. Without lingering, the service starts when your user manager starts, normally at login.

`active (exited)` is expected: the service launches the container and exits. Check the server with `uv run freshrss status` and open its URL in your browser. Use `journalctl --user -u freshrss-start.service` to troubleshoot startup. To disable this boot service without stopping FreshRSS now, run `systemctl --user disable freshrss-start.service`. Add `--now` to stop the service too; if it is active, that runs `freshrss stop`.

### How do I run daily database backups?

FreshRSS does not need a new container, cron job, or `start` option for backups. The CLI writes the snapshot; the host schedules it. On a Linux host with systemd, set up a **user timer** as the same user who runs the FreshRSS Podman container (no `sudo`). This example backs up the default account's SQLite feed database daily at **03:15 local time**.

After running `uv sync --locked` in your checkout, create the directories:

```sh
mkdir -p ~/.config/systemd/user
install -d -m 700 ~/.local/state/freshrss/backups
```

Save this as `~/.config/systemd/user/freshrss-backup.service`. Adjust the `ExecStart` path if you cloned the project somewhere other than `~/GitHub/fresh-rss-server`. `%h` means your home directory. With no output filename, `backup` writes a timestamped `.sqlite` file to `WorkingDirectory` unless `backup_directory` is set in the production config.

```ini
[Unit]
Description=Back up the FreshRSS feed database
After=freshrss-start.service

[Service]
Type=oneshot
WorkingDirectory=%h/.local/state/freshrss/backups
ExecStart="%h/GitHub/fresh-rss-server/.venv/bin/freshrss" backup
UMask=0077
```

Save this as `~/.config/systemd/user/freshrss-backup.timer`:

```ini
[Unit]
Description=Run the FreshRSS database backup daily

[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true

[Install]
WantedBy=timers.target
```

With FreshRSS running, test the service, check its log, then enable the timer:

```sh
systemctl --user daemon-reload
systemctl --user start freshrss-backup.service
journalctl --user -u freshrss-backup.service -n 20 --no-pager
systemctl --user enable --now freshrss-backup.timer
systemctl --user list-timers freshrss-backup.timer
```

`Persistent=true` catches up on a missed scheduled run when the timer next becomes active. The user timer only runs while your systemd user manager is active; if it needs to run while you're logged out, ask your host administrator about enabling lingering for your account. If you also enable the boot service above, `After=` orders the backup after startup when both are launched together. It does not start FreshRSS on its own. The production container must be running at backup time; otherwise the job reports a failure in the journal and leaves older backups alone.

This example does not back up account settings or prune old files. Choose a retention policy and keep a copy off-host if you need protection from disk or host failure. To stop scheduled backups, run `systemctl --user disable --now freshrss-backup.timer`; existing backup files stay in place.

### How do I find FreshRSS logs?

The CLI respects Podman's configured log driver. Check it with `podman info --format '{{.Host.LogDriver}}'`. With `journald`, filter by the container name to see production or test output alongside other services without mixing them together:

```sh
journalctl CONTAINER_NAME=freshrss --since '2 hours ago'
journalctl CONTAINER_NAME=freshrss-test --since today
```

If you use another Podman log driver that supports reading logs, use `podman logs --since 2h --tail 100 freshrss`. To see container lifecycle events (rather than application output), use `podman events --filter container=freshrss --since 2h --stream=false`.

The CLI prints results and errors to the terminal and emits one diagnostic record for each operation it performs, including lifecycle changes, updates, backups, restores, transfers, and manual refreshes. Routine `status` and help calls don't emit a record. Each record names the operation and outcome, instance, duration in milliseconds, and exit code, for example `event=backup.completed source=cli instance=production duration_ms=842 exit_code=0`. By default records go to journald via `systemd-cat` when available, or to stderr otherwise. Set `logging.cli_file` in the instance config to write JSON Lines to a host file instead. If that file can't be written, the CLI reports the error and falls back to its default logging without failing the operation. Records are never written to backup or export files.

```sh
journalctl -t freshrss-cli --since today
journalctl -t freshrss-cli --since today --grep='^event=backup\.failed '
```

If you've configured the optional startup or backup services above, systemd also captures their command output. View it with `journalctl --user -u freshrss-start.service -u freshrss-backup.service --since today`.

To isolate **scheduled** feed refreshes from the container log, use:

```sh
journalctl CONTAINER_NAME=freshrss --since today --grep='^event=refresh\.'
```

Each scheduled run emits `refresh.completed` or `refresh.failed` with its duration and exit code. A zero exit code means the refresh command completed, not that every feed was due or fetched successfully. Verbose refresh stdout stays in `/var/log/freshrss-refresh.log` **inside the container** and is overwritten on each run; FreshRSS stderr still goes to the container log. Existing containers get the summary on their next CLI-managed start from a stopped state or on `freshrss restart` (use `freshrss test restart` for test). The schedule and data are unchanged.

The outcome records contain no feed URLs, credentials, or file paths. Upstream application output can still contain sensitive details, so review it before sharing or forwarding. The host owns how long journal entries are kept and how much disk space they use; `journalctl --disk-usage` shows current usage.

### Will stopping, restarting, or updating FreshRSS delete my data?

`stop` and `restart` keep the container and its volumes. `update` replaces the production container but reuses the volumes. A new FreshRSS version can still migrate their contents, so [back up your data](#choosing-a-backup) before updating. `test destroy` is different: it deliberately deletes the test volumes after confirmation, without touching production. Persistent volumes are not backups.

### How do I connect an RSS client to FreshRSS?

Add FreshRSS as a **sync account** in a compatible reader, not as an individual RSS feed URL. This lets the reader sync your subscriptions, articles, and read state with the server.

1. In the FreshRSS web UI, sign in as an administrator, open **Authentication**, and enable **Allow API access (required for mobile apps)**.
2. Sign in as the user you want to sync. In **Profile**, set and save a separate **API password (e.g., for mobile apps)**. Use this password in the reader, not your normal FreshRSS login password.
3. In your reader, choose **FreshRSS** or **Google Reader API**. If it asks for an API endpoint, use `http://127.0.0.1:8080/api/greader.php`. If your reader only supports **Fever**, choose Fever and use `http://127.0.0.1:8080/api/fever.php` instead. If the reader asks for a *server URL* rather than an API endpoint, enter the base URL, `http://127.0.0.1:8080`. Use your configured port if it differs.
4. Enter your FreshRSS username and the API password, then start a sync. If setup fails, open the API link next to the password field in **Profile** to check the advertised endpoint and run FreshRSS’s configuration check. See the [upstream API setup guide](https://freshrss.github.io/FreshRSS/en/users/06_Mobile_access.html) for more help.

These localhost URLs work only for readers running on the Podman host. For a reader on another device, use the HTTPS address of a separately configured, reachable FreshRSS endpoint. See [Why can't I open FreshRSS from another device?](#why-cant-i-open-freshrss-from-another-device).

### Why can't I open FreshRSS from another device?

Both servers bind to `127.0.0.1`, so their URLs only work on the machine running Podman. On another device, `127.0.0.1` points to that device instead. `--port` changes the port, not the bind address. Setting up remote access and securing it are outside the scope of this CLI.

## Development checks

```sh
uv run --locked python -B -m unittest discover -s tests -v
```

[`tests/test_cli.py`](tests/test_cli.py) substitutes a fake Podman executable. It checks per-instance config and flag precedence, custom ports and refresh schedules, isolation and cleanup of the test slot, production updates, file streaming, restore confirmation, and safe backup output without touching the live server. A fake `systemd-cat` verifies CLI outcome records and the stderr fallback without writing to the host journal. The Podman integration tests are skipped by default.

### Real Podman integration tests

Make sure the FreshRSS image is present locally, then opt in:

```sh
podman image exists docker.io/freshrss/freshrss:latest || podman pull docker.io/freshrss/freshrss:latest
FRESHRSS_INTEGRATION=1 uv run --locked python -B -m unittest discover -s tests -p test_integration.py -v
```

[`tests/test_integration.py`](tests/test_integration.py) runs the installed CLI against a disposable FreshRSS container and separate named volumes. It doesn't use the browser-test slot. It publishes no ports, disables container networking, and cleans up its container and volumes when done. It tests a SQLite backup/restore and OPML round trip, checks that corrupt and unrelated databases are rejected without losing subscriptions, and verifies settings restore and rejection of a backup for another account. A separate disposable container checks that the official entrypoint installs the requested cron schedule and that successful and failed refreshes emit summaries.

Run these tests when changing the container helper or after pulling a new FreshRSS image. They do not exercise a live image upgrade or request real feeds. To lint the PHP helper using a running container:

```sh
podman exec -i freshrss php -l < src/freshrss_server/container.php
```
