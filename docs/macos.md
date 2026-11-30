# Run FreshRSS on macOS

Podman runs Linux containers inside a VM on macOS. This guide uses the rootless `podman-machine-default` VM, which can also run other containers. Run these commands as your normal Mac user, without `sudo`.

## Run locally

```sh
brew install podman uv
podman machine init  # Once only; skip if podman-machine-default already exists.
podman machine start --update-connection podman-machine-default
uv sync --locked    # From this checkout.
uv run --locked freshrss start
uv run --locked freshrss status
```

Open the localhost URL printed by `start`. On a new installation, choose **SQLite** and create your account. If port `8080` is busy, use `uv run --locked freshrss start --port 8081` on first start. The container keeps its port on subsequent starts.

Run `uv run --locked freshrss fetch` from the checkout to refresh feeds on demand; you don't need to enter the VM or container.

## Start at login (optional)

After verifying that FreshRSS works manually, run the following from the checkout to install a per-user LaunchAgent. It starts Podman if needed, then starts the existing FreshRSS container with its saved settings. Keep the checkout and its `.venv` at the same path.

```sh
uv run --locked python - <<'PY'
from pathlib import Path
import plistlib

home = Path.home()
label = "io.freshrss-server.start"
agent = home / "Library/LaunchAgents" / f"{label}.plist"
log = home / "Library/Logs/freshrss-start.log"
agent.parent.mkdir(parents=True, exist_ok=True)
log.parent.mkdir(parents=True, exist_ok=True)
script = '''state=$(podman machine inspect --format '{{.State}}' podman-machine-default)
if [ "$state" != running ]; then
    podman machine start podman-machine-default
fi
export CONTAINER_CONNECTION=podman-machine-default
if ! podman container exists freshrss; then
    echo 'FreshRSS container unavailable; check Podman and run freshrss start manually.' >&2
    exit 1
fi
exec ./.venv/bin/freshrss start'''
with agent.open("xb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": ["/bin/sh", "-ec", script],
        "WorkingDirectory": str(Path.cwd()),
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "RunAtLoad": True,
        "AbandonProcessGroup": True,  # Let the VM's helper processes outlive this job.
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }, f)
PY
```

Load it now from your logged-in Mac session and check the log:

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/io.freshrss-server.start.plist"
tail -n 30 "$HOME/Library/Logs/freshrss-start.log"
```

This runs at login, not before login. To disable it without stopping the running VM or deleting data:

```sh
launchctl bootout "gui/$(id -u)/io.freshrss-server.start"
rm "$HOME/Library/LaunchAgents/io.freshrss-server.start.plist"
```

## Daily local SQLite backups (optional)

From the checkout, install a separate LaunchAgent to save one backup per day at **3:15 a.m.** local time. It uses the project's existing `.venv` without syncing dependencies. It requires a running, configured FreshRSS container and does not start Podman.

```sh
uv run --locked python - <<'PY'
from pathlib import Path
import plistlib
import shutil

home = Path.home()
label = "io.freshrss-server.backup"
agent = home / "Library/LaunchAgents" / f"{label}.plist"
log = home / "Library/Logs/freshrss-backup.log"
backups = home / "FreshRSS-Backups/daily-sqlite"
uv = shutil.which("uv")
if uv is None:
    raise SystemExit("uv is not on PATH")
backups.mkdir(mode=0o700, parents=True, exist_ok=True)
agent.parent.mkdir(parents=True, exist_ok=True)
log.parent.mkdir(parents=True, exist_ok=True)
log.touch(mode=0o600, exist_ok=True)
with agent.open("xb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [uv, "run", "--locked", "--no-sync", "--project", str(Path.cwd()),
                             "freshrss", "backup"],
        "WorkingDirectory": str(backups),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "CONTAINER_CONNECTION": "podman-machine-default",
        },
        "StartCalendarInterval": {"Hour": 3, "Minute": 15},
        "Umask": 0o077,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }, f)
PY
```

Load it and run a test backup now:

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/io.freshrss-server.backup.plist"
launchctl kickstart "gui/$(id -u)/io.freshrss-server.backup"
```

Check `~/Library/Logs/freshrss-backup.log` for `backup.completed` and look for a new `freshrss-*.sqlite` in `~/FreshRSS-Backups/daily-sqlite`. The job runs in your login session. If the Mac sleeps through the scheduled time, launchd runs it on wake; it does not run while the Mac is shut down or you are logged out.

These snapshots contain feeds, articles, and read state for the default account. They do not include account settings or extensions. Manage retention and off-host copies yourself, and use a [full-volume backup](operations.md#full-backup-and-recovery) before upgrading. To disable the schedule, `launchctl bootout "gui/$(id -u)/io.freshrss-server.backup"` and remove `~/Library/LaunchAgents/io.freshrss-server.backup.plist`; keep the backup files.

## Logs and tailnet access

```sh
podman logs --since 24h --tail 100 freshrss
podman inspect --format '{{.HostConfig.LogConfig.Type}}' freshrss
```

Scheduled refresh and web logs are in the container log. Manual CLI outcomes print to stderr on macOS; the login job writes to `~/Library/Logs/freshrss-start.log`. If your Podman log driver is `journald`, retention is set inside the VM and shared with its other services. Use `podman machine ssh podman-machine-default 'journalctl --disk-usage'` to check usage. Configure limits in the VM, not in FreshRSS.

For reader apps on other devices, follow [Remote access and RSS clients](operations.md#remote-access-and-rss-clients). Keep the container port on loopback and run Tailscale Serve on the Mac.
