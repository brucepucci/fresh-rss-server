# FreshRSS on Podman

`freshrss` is a small CLI for running a personal [FreshRSS](https://github.com/FreshRSS/FreshRSS) server locally. It manages one Podman container and provides commands for refreshing feeds, moving subscriptions via OPML, and backing up the default FreshRSS account. FreshRSS itself is configured in the browser.

The CLI is designed for one local instance with SQLite. It does not configure public access, run a separate database, or manage a system service.

## Quick start

**Requirements:** [uv](https://docs.astral.sh/uv/), Podman, and an available host port `8080`. uv creates a local `.venv` with Python 3.10 or newer and installs the `freshrss` command. There are no third-party Python runtime dependencies, and you don't need PHP or SQLite on the host.

From the project directory:

```sh
uv sync --locked
uv run freshrss start
uv run freshrss status
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080), choose **SQLite** in the setup wizard, and create your account. The server listens on localhost only. On an existing setup, `start` reuses the container and volumes; adopting uv does not require reinstalling FreshRSS or migrating data.

Use `uv run freshrss --help` to list commands and `uv run freshrss <command> --help` for arguments. If you activate the virtual environment (`source .venv/bin/activate`), you can run `freshrss` directly.

## Commands

Run each command with `uv run freshrss <command>`.

| Command | What it does |
| --- | --- |
| `start` | Creates the container if needed, or starts the existing one. It does not upgrade the image. |
| `stop` | Stops the container without removing it or its volumes. |
| `update` | Pulls the latest FreshRSS image and, if it changed, asks before replacing the container while keeping its volumes. |
| `status` | Shows the Podman container state and, while running, the default account's most recent successful feed update in UTC. It does not check HTTP health. |
| `fetch` | Runs FreshRSS's scheduled refresh job now. Normal feed refresh intervals still apply. |
| `backup [FILE]` | Saves the default account's SQLite feed database, including subscriptions, stored articles, and read state. |
| `restore FILE` | Replaces the default account's feed database with a SQLite backup, after confirmation. |
| `backup-settings [FILE]` | Saves the default account's settings, including any stored password hashes, as JSON. |
| `restore-settings FILE` | Replaces the default account's settings from a JSON backup for the same username, after confirmation. It can revert login and API credentials. |
| `import FILE` | Adds subscriptions and categories from an OPML file to the default account. |
| `export [FILE]` | Exports the default account's subscriptions and categories as OPML, without article history or read state. |

`fetch`, backup and restore, and OPML commands require a running, configured container. `FILE` is a path on the host. If an output filename is omitted, the CLI creates a timestamped file in the current directory. It never overwrites an existing output file.

### Choosing a backup

Use **OPML** to move subscriptions to another reader. Use **SQLite** to roll back feeds, articles, or read state. Use **JSON** to roll back account settings without changing the feed database. To save both database and settings, run both backup commands:

```sh
mkdir -p ~/freshrss-backups
uv run freshrss backup ~/freshrss-backups/feeds.sqlite
uv run freshrss backup-settings ~/freshrss-backups/account-settings.json
```

These are account backups, not full server backups: they don't cover global configuration, other accounts, or installed extensions. Keep backups and exports private and out of version control. OPML can contain private feed URLs or credentials; only import files you trust.

Both restore commands warn before making changes. Only `y` or `Y` proceeds; Enter cancels. There is no automatic pre-restore backup, so make a fresh backup first if you want to preserve the current state.

### Updating FreshRSS

Back up the database and settings first, then run:

```sh
uv run freshrss update
uv run freshrss status
```

`update` upgrades the FreshRSS container image, not Podman, Python, or this checkout. It leaves the container alone if the image is unchanged, and only pulls the image if no container exists yet. If the image has changed, the CLI prepares a replacement with the same standard port and named volumes as `start`. A running server briefly stops and restarts; a stopped server stays stopped. Manually customized container options are not carried over.

New FreshRSS versions may migrate data in the shared volumes. If an update is interrupted, check `podman ps -a` and the container logs before retrying; `freshrss-update` or `freshrss-previous` may remain. The previous container is not a backup: don't start it against data that the new image may have migrated.

## Architecture

```text
uv / .venv: host Python environment
  └── freshrss: installed CLI command
        └── Podman: freshrss container + persistent volumes
              ├── FreshRSS: web UI and scheduled refresh
              └── container.php: account operations via podman exec
```

- **[`pyproject.toml`](pyproject.toml) and [`uv.lock`](uv.lock):** Define and lock the host Python environment. `[project.scripts]` registers `freshrss` as a console command. uv does not manage the FreshRSS image, Podman, or container volumes.
- **[`cli.py`](src/freshrss_server/cli.py):** Python standard-library CLI. `argparse` defines subcommands. The CLI invokes Podman without a shell, handles paths and restore prompts on the host, and propagates command failures. For outputs it creates a private temporary file beside the destination and uses a hard link to publish it only on success and only if the destination is unused. Use a local filesystem that supports hard links for exports and backups.
- **[`container.php`](src/freshrss_server/container.php):** Packaged with the CLI but runs with the image's PHP as `www-data`. The CLI passes the helper to `php -r` via `podman exec`, so existing containers need no source mount or custom build. Restore/import data streams in via stdin; backup/export data streams out via stdout. The helper resolves the default account through FreshRSS, uses SQLite's backup API and integrity checks for database snapshots, stages settings before replacing them, and delegates OPML to the upstream FreshRSS CLI.
- **Runtime:** `start` uses `docker.io/freshrss/freshrss:latest`, publishes `127.0.0.1:8080` to container port `80`, and configures FreshRSS cron to run at minutes `13` and `43` every hour. Podman volumes `freshrss_data` and `freshrss_extensions` persist `/var/www/FreshRSS/data` and `/var/www/FreshRSS/extensions` independently of the container. Normal operation does not remove either volume.

## Development checks

```sh
uv run --locked python -B -m unittest discover -s tests -v
```

[`tests/test_cli.py`](tests/test_cli.py) substitutes a fake Podman executable. It checks argument handling, lifecycle and update behavior, file streaming, restore confirmation, and safe backup output without touching the live server. The Podman integration tests are skipped by default.

### Real Podman integration tests

Make sure the FreshRSS image is present locally, then opt in:

```sh
podman image exists docker.io/freshrss/freshrss:latest || podman pull docker.io/freshrss/freshrss:latest
FRESHRSS_INTEGRATION=1 uv run --locked python -B -m unittest discover -s tests -p test_integration.py -v
```

[`tests/test_integration.py`](tests/test_integration.py) runs the installed CLI against a disposable FreshRSS container and separate named volumes. It publishes no ports, disables container networking, and cleans up its container and volumes when done. It tests a SQLite backup/restore and OPML round trip, checks that corrupt and unrelated databases are rejected without losing subscriptions, and verifies settings restore and rejection of a backup for another account.

Run these tests when changing the container helper or after pulling a new FreshRSS image. They do not exercise a live image upgrade or request real feeds. To lint the PHP helper using a running container:

```sh
podman exec -i freshrss php -l < src/freshrss_server/container.php
```
