# Operating FreshRSS

Run Podman and the CLI as the same regular Linux user, without `sudo`. The following are host operations; the CLI doesn't install timers, configure remote access, or manage log retention.

## Full backup and recovery

Use a **full-volume backup before an image upgrade** and for recovery from disk or host failure. The `backup` command alone saves only the default account's SQLite feed database. Both volumes are needed for a full restore: `freshrss_data` includes settings and account data, and `freshrss_extensions` holds installed extensions.

From the checkout, note the current port and refresh schedule from `uv run freshrss status` and keep them with the backup. Save the running image by ID so the backup doesn't depend on what `latest` points to later:

```sh
snapshot=$(mktemp -d "$HOME/freshrss-full.XXXXXXXX") &&
image=$(podman container inspect --format '{{.Image}}' freshrss) &&
printf '%s\n' "$image" > "$snapshot/image-id" &&
podman save --output "$snapshot/image.tar" "$image" &&
uv run freshrss stop &&
podman volume export --output "$snapshot/data.tar" freshrss_data &&
podman volume export --output "$snapshot/extensions.tar" freshrss_extensions &&
printf 'Full backup: %s\n' "$snapshot"
```

The server stays stopped. Run `uv run freshrss start` to resume normal use, or leave it stopped for the update. If any backup step fails, don't treat the directory as a recovery point. Keep at least one private copy off-host; the archives contain private data and settings.

**Restore into clean rootless Podman storage** with no `freshrss` container or same-name volumes. For an in-place recovery, first stop FreshRSS and preserve the existing volumes separately; don't import on top of them. Set `snapshot` to the directory holding the saved files, then load the matching image and restore both volumes as the user who will run the server:

```sh
read -r image < "$snapshot/image-id" &&
podman load --input "$snapshot/image.tar" &&
podman tag "$image" docker.io/freshrss/freshrss:latest &&
podman volume create freshrss_data &&
podman volume import freshrss_data "$snapshot/data.tar" &&
podman volume create freshrss_extensions &&
podman volume import freshrss_extensions "$snapshot/extensions.tar"
```

After all commands succeed, run `uv run freshrss start` with the saved port and refresh flags if they differ from the defaults. Verify login, subscriptions, and read state in the browser. Don't run `update` first: that would pull a new image instead of starting with the version you saved.

## Updates and troubleshooting

- `uv run freshrss update` updates the FreshRSS image, not Podman, uv, or the checkout. It asks before replacing an existing container and preserves the two volumes, port, and refresh schedule. If you update a stopped server, start it when you're ready to verify it.
- If an update is interrupted, run `podman ps -a` and inspect the logs before starting or updating again. There may be a `freshrss-update` or `freshrss-previous` container. The previous container is **not** a backup: don't start it against volumes that the new image might have migrated.
- After verifying the main server opens and works, `uv run freshrss cleanup` removes stopped update leftovers. Don't run it during an update.

### Logs

Start with `podman logs --since 2h --tail 100 freshrss`. If the container uses journald, you can filter its output there:

```sh
journalctl CONTAINER_NAME=freshrss --since today
journalctl CONTAINER_NAME=freshrss --since today --grep='^event=refresh\.'
journalctl -t freshrss-cli --since today --grep='^event=backup\.failed '
```

A CLI outcome looks like `event=backup.completed service=freshrss source=cli duration_ms=842 exit_code=0`. Scheduled refresh outcomes also include `service=freshrss`, with `source=cron` instead of `source=cli`. Manual `fetch` is a CLI operation. The summaries omit feed URLs, credentials, and file paths.

FreshRSS's own messages are not reformatted and can contain private details. Check them before sharing or forwarding. Verbose scheduled-refresh stdout is overwritten each run in `/var/log/freshrss-refresh.log` inside the container. FreshRSS stderr goes to the container log.

## Optional host timers

These examples use a systemd **user** service and timer. They are not installed by the CLI. Run `uv sync --locked` from the checkout first. Create `~/.config/systemd/user` and adjust the example `.venv` paths if your checkout isn't at `~/GitHub/fresh-rss-server`. `%h` is your home directory.

### Start at boot

First finish the browser setup and confirm `uv run freshrss status` shows the port and refresh schedule you want. Save `~/.config/systemd/user/freshrss-start.service`:

```ini
[Unit]
Description=Start FreshRSS

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart="%h/GitHub/fresh-rss-server/.venv/bin/freshrss" start
ExecStop="%h/GitHub/fresh-rss-server/.venv/bin/freshrss" stop

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now freshrss-start.service
journalctl --user -u freshrss-start.service -n 20
```

`active (exited)` is normal for this startup unit; use `freshrss status` to check the container. To run at boot without logging in, enable lingering with `loginctl enable-linger "$(id -un)"` (or ask the host administrator). To remove boot startup, use `systemctl --user disable freshrss-start.service`; add `--now` to stop it as well.

### Take daily SQLite backups

Run `install -d -m 700 ~/.local/state/freshrss/backups`. Save `~/.config/systemd/user/freshrss-backup.service`:

```ini
[Unit]
Description=Back up the FreshRSS SQLite feed database
After=freshrss-start.service

[Service]
Type=oneshot
WorkingDirectory=%h/.local/state/freshrss/backups
ExecStart="%h/GitHub/fresh-rss-server/.venv/bin/freshrss" backup
UMask=0077
```

Save `~/.config/systemd/user/freshrss-backup.timer`:

```ini
[Unit]
Description=Run the FreshRSS database backup daily

[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true

[Install]
WantedBy=timers.target
```

With FreshRSS running, test the service before enabling the timer:

```sh
systemctl --user daemon-reload
systemctl --user start freshrss-backup.service
journalctl --user -u freshrss-backup.service -n 20
systemctl --user enable --now freshrss-backup.timer
```

The service writes timestamped SQLite files in `WorkingDirectory`. The timer does not start FreshRSS; a backup requires a running, configured container. `Persistent=true` catches up on a missed run when the timer becomes active. Check for successful backups and manage retention and off-host copies yourself. Disable it with `systemctl --user disable --now freshrss-backup.timer`.

## Remote access and RSS clients

The server binds only to `127.0.0.1`; changing `--port` doesn't make it accessible on the LAN or tailnet. For another tailnet device, use a host-managed [Tailscale Serve](https://tailscale.com/kb/1312/serve) HTTPS endpoint that proxies the loopback URL. Don't use Funnel or disable FreshRSS login. Verify access from a tailnet device before setting up the reader.

1. In the FreshRSS browser UI, enable **Allow API access** under **Authentication**. In **Profile**, set a separate API password for the account you use in your reader.
2. Add a FreshRSS or Google Reader sync account in the reader. Use the reachable HTTPS base URL for a *server URL*, or add `/api/greader.php` for a Google Reader API endpoint. For a Fever-only reader, use `/api/fever.php` instead. `http://127.0.0.1:8080` only works for a reader on the host itself.
3. Use your FreshRSS username and API password. If the reader can't sync, check the advertised API endpoint from **Profile**. See the [FreshRSS mobile access guide](https://freshrss.github.io/FreshRSS/en/users/06_Mobile_access.html).
