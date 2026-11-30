# FreshRSS on Podman

Run one personal [FreshRSS](https://github.com/FreshRSS/FreshRSS) server with SQLite. The CLI uses one rootless Podman container and binds it to localhost. There are no project config files or instance names to choose.

| Who | What they own |
| --- | --- |
| **This project** | The FreshRSS container, its two named volumes, its refresh schedule, and on-demand SQLite backups. |
| **FreshRSS** | Browser setup, accounts, subscriptions, OPML import/export, and reader API access. |
| **You and the host** | Install and maintain uv and Podman. Configure tailnet access, boot and backup schedules, log retention, and off-host backups. |

## Quick start

On a Mac, see [Run FreshRSS on macOS](docs/macos.md) for Podman setup and optional start at login.

On a Linux host with [uv](https://docs.astral.sh/uv/) and Podman, run these commands from the checkout as your regular user, **without `sudo`**. Use the same account for subsequent CLI commands and host timers.

```sh
uv sync --locked
uv run freshrss start
uv run freshrss status
```

Open the local URL shown by `start` (normally [http://127.0.0.1:8080](http://127.0.0.1:8080)). Choose **SQLite** in the wizard and create your account. No host PHP or SQLite installation is needed.

**Moving from Feedbin?** Export your subscriptions as OPML from Feedbin, then import the file under **Subscription management → Import / Export** in FreshRSS. OPML moves subscriptions, not article history or read state. Keep OPML files private: they may contain private feed URLs.

**Connecting another device?** The URL above works only on the Podman host. For a personal tailnet, configure [Tailscale Serve](https://tailscale.com/kb/1312/serve) on the host, not Funnel. Check existing Serve mappings before adding one. Keep FreshRSS login enabled and use the resulting HTTPS URL in your reader. For the reader setup and API password, see [Remote access and RSS clients](docs/operations.md#remote-access-and-rss-clients). Verify a real feed refresh and browser-to-phone read-state sync before cancelling Feedbin.

## Commands

Run `uv run freshrss --help` or `uv run freshrss <command> --help` for details.

| Command | What it does |
| --- | --- |
| `start [--port PORT] [--refresh MINUTES]` | Create or start FreshRSS, without upgrading it. |
| `stop` | Stop FreshRSS without removing its container or data. |
| `restart` | Restart the existing container. Use `start` to create it the first time. |
| `status` | Show the container state, local URL, configured schedule, and latest update of any feed in the default account, when available. This is not an HTTP health check. |
| `fetch` | Run FreshRSS's refresh job now. FreshRSS still decides which feeds are due. |
| `backup [FILE]` | Save the default account's feed database as a private SQLite file without overwriting anything. |
| `restore FILE` | Replace the default account's feed database after confirmation. Changes since the backup will be lost. |
| `update` | Pull the latest FreshRSS image and, if changed, ask before replacing the container. |
| `cleanup` | Remove stopped update leftovers after you verify FreshRSS works. Does not remove volumes. |

### Port and refresh schedule

A new container defaults to port `8080` on `127.0.0.1` and runs the refresh job at minutes `0,20,40` of each hour. To choose different settings on first start:

```sh
uv run freshrss start --port 9000 --refresh 4,24,44
```

Podman stores the settings on the container. `start` without flags, `restart`, and `update` reuse them. `status` shows what's configured. `--refresh` takes a comma-separated list of minutes from `0` to `59`, or `off`. To change it, stop FreshRSS first, then run `start --refresh MINUTES` (requires Podman with `update --env` support).

**Changing the port** requires replacing the container; passing a different `--port` does not do that for you. Note the current refresh setting in `status` and [back up both volumes](docs/operations.md#full-backup-and-recovery). Stop FreshRSS, remove **only** the CLI-managed container with `podman rm freshrss` (no `--volumes`), and run `start --port PORT`, passing the previous `--refresh` if it wasn't the default. The new container reuses the existing volumes. Update any host proxy that points at the old port.

### Back up and update

Use `backup` and `restore` while the SQLite server is running. Pass a host path such as `uv run freshrss backup ~/backups/feeds.sqlite` (create the directory first). Without `FILE`, `backup` writes a timestamped file in the current directory. The snapshot contains subscriptions, stored articles, and read state for the default account, **not** settings or extensions. Keep the files private, and take a fresh backup before restoring if you want to preserve the current feed state.

Before `update`, follow the [full-volume backup procedure](docs/operations.md#full-backup-and-recovery). New FreshRSS versions can migrate the data. The updater keeps the port, refresh schedule, and volumes; a stopped server stays stopped. A replacement uses Podman's default logging settings. After updating a running server, check `status` and verify the web UI opens. For leftovers or a startup failure, see [Updates and troubleshooting](docs/operations.md#updates-and-troubleshooting).

### Logs

```sh
podman logs --since 2h --tail 100 freshrss
journalctl -t freshrss-cli --since today
```

Podman handles container output. CLI operations emit a single tagged outcome to the journal, or to stderr if the journal is unavailable. `status` and help don't emit outcome records. Scheduled refreshes report their duration and exit code in the container log; exit zero does **not** mean every feed was fetched. See [Logs](docs/operations.md#logs) for filters and where to find refresh details.

## Moving from the older CLI

The existing `freshrss` container and its volumes are unchanged. The CLI no longer reads `config.json` or `config-test.json`; if you create a new container, pass any old port or schedule overrides to `start`. For scheduled backups, pass a destination or set the timer's working directory. New containers use Podman's log defaults, not old CLI logging overrides.

The CLI does not touch a former `freshrss-test` container or its volumes. If it's still running, stop it separately with `podman stop freshrss-test`. Keep or remove that old data yourself. OPML transfer is available in FreshRSS's browser UI; use full-volume backups to save settings.

## Development checks

```sh
uv run --locked python -B -m unittest discover -s tests -v
```

The default tests fake Podman and journald. Run the opt-in checks below against a local FreshRSS image when changing SQLite backup/restore, refresh scheduling, or the image:

```sh
podman image exists docker.io/freshrss/freshrss:latest || podman pull docker.io/freshrss/freshrss:latest
FRESHRSS_INTEGRATION=1 uv run --locked python -B -m unittest discover -s tests -p test_integration.py -v
```

The integration tests use disposable containers without published ports or external networking. They check SQLite backup/restore, rejection of invalid backups, and scheduled refresh outcomes. They don't touch the everyday server or test a live image upgrade.
