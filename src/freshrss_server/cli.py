"""Operate the local FreshRSS container with Podman."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic_ns


CONTAINER = "freshrss"
UPDATE_CONTAINER = "freshrss-update"
PREVIOUS_CONTAINER = "freshrss-previous"
IMAGE = "docker.io/freshrss/freshrss:latest"
APP_DIR = "/var/www/FreshRSS"
HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_REFRESH = "0,20,40"
STOPPED_STATES = ("configured", "created", "exited", "stopped")
PACKAGE_DIR = Path(__file__).resolve().parent
HELPER = PACKAGE_DIR / "container.php"
REFRESH_FILES = (
    ("refresh.sh", "/usr/local/bin/freshrss-refresh"),
    ("refresh.crontab", "/etc/crontab.freshrss.default"),
)


class CliError(Exception):
    """An error to show without a traceback."""


class Cancelled(CliError):
    """A change the user declined at a confirmation prompt."""


def report_outcome(command, outcome, exit_code, started):
    operation = "refresh" if command == "fetch" else command
    duration = (monotonic_ns() - started) // 1_000_000
    message = f"event={operation}.{outcome} service=freshrss source=cli duration_ms={duration} exit_code={exit_code}"
    priority = {"completed": "info", "cancelled": "notice", "interrupted": "notice", "failed": "err"}[outcome]
    try:
        subprocess.run(["systemd-cat", "--identifier=freshrss-cli", f"--priority={priority}"],
                       input=message + "\n", text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        # Logging must not change the result of the operation or require systemd.
        print(message, file=sys.stderr)


def podman(*args, stdin=subprocess.DEVNULL, stdout=None, check=True):
    try:
        return subprocess.run(["podman", *args], stdin=stdin, stdout=stdout, check=check)
    except FileNotFoundError as error:
        raise CliError("Podman is not installed or is not on PATH.") from error


def container_exists(name=CONTAINER):
    result = podman("container", "exists", name, check=False)
    if result.returncode not in (0, 1):
        raise CliError(f"Podman could not check whether {name} exists.")
    return result.returncode == 0


def inspect(kind, field, name):
    result = podman(kind, "inspect", "--format", "{{" + field + "}}", name, stdout=subprocess.PIPE)
    return result.stdout.decode().strip()


def app_exec(*args, stdin=None, stdout=None):
    options = ["--interactive"] if stdin is not None else []
    return podman(
        "exec", *options, "--user", "www-data", "--workdir", APP_DIR, CONTAINER,
        *args, stdin=stdin if stdin is not None else subprocess.DEVNULL, stdout=stdout,
    )


def run_helper(command, *, stdin=None, stdout=None):
    # Run checked-in PHP in the existing container without mounting or copying it.
    # stdin stays available for restore and stdout for backup.
    source = HELPER.read_text(encoding="utf-8").removeprefix("<?php")
    app_exec("php", "-d", "display_errors=stderr", "-r", source, command, stdin=stdin, stdout=stdout)


def configured_port():
    output = inspect("container", "json .HostConfig.PortBindings", CONTAINER)
    try:
        binding, = json.loads(output)["80/tcp"]
        port = int(binding["HostPort"])
        if binding["HostIp"] != HOST or not 1 <= port <= 65535:
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise CliError(f"{CONTAINER} does not have a single {HOST} port mapping for 80/tcp. "
                       f"Check 'podman container inspect {CONTAINER}'.") from error
    return port


def url(port):
    return f"http://{HOST}:{port}"


def configured_refresh():
    output = inspect("container", "json .Config.Env", CONTAINER)
    try:
        return next((entry.removeprefix("CRON_MIN=") for entry in json.loads(output)
                     if entry.startswith("CRON_MIN=")), "")
    except (AttributeError, TypeError, ValueError) as error:
        raise CliError(f"Could not read the feed refresh schedule for {CONTAINER}.") from error


def configure_refresh(state, refresh):
    if configured_refresh() == refresh:
        return
    if state not in STOPPED_STATES:
        raise CliError(f"Cannot change feed refresh minutes while {CONTAINER} is {state!r}. "
                       "Stop it first, then rerun start with --refresh.")
    # The FreshRSS entrypoint installs the cron job from CRON_MIN at startup.
    podman("update", "--env", f"CRON_MIN={refresh}", CONTAINER)


def container_options(name, port, refresh):
    return (
        "--name", name, "--restart", "unless-stopped",
        "--publish", f"{HOST}:{port}:80", "--env", f"CRON_MIN={refresh}",
        "--volume", f"freshrss_data:{APP_DIR}/data",
        "--volume", f"freshrss_extensions:{APP_DIR}/extensions",
    )


def install_refresh_job(container):
    # The official entrypoint expands CRON_MIN into this template at each startup.
    for source, target in REFRESH_FILES:
        podman("cp", str(PACKAGE_DIR / source), f"{container}:{target}")


def create_container(*args):
    result = podman("create", *args, stdout=subprocess.PIPE)
    container_id = result.stdout.decode().strip()
    try:
        install_refresh_job(container_id)
    except (subprocess.CalledProcessError, KeyboardInterrupt):
        podman("rm", "--ignore", container_id, check=False)
        raise
    return container_id


def start(requested_port, refresh):
    if container_exists():
        port = configured_port()
        if requested_port is not None and port != requested_port:
            raise CliError(f"{CONTAINER} is configured for port {port}, not {requested_port}. "
                           "Changing the port requires replacing the container; see README.md.")
        state = inspect("container", ".State.Status", CONTAINER)
        if refresh is not None:
            configure_refresh(state, refresh)
        if state in STOPPED_STATES:
            install_refresh_job(CONTAINER)
        podman("start", CONTAINER)
    else:
        port = DEFAULT_PORT if requested_port is None else requested_port
        schedule = DEFAULT_REFRESH if refresh is None else refresh
        container_id = create_container(*container_options(CONTAINER, port, schedule), IMAGE)
        try:
            podman("start", container_id)
        except (subprocess.CalledProcessError, KeyboardInterrupt):
            # A failed first start (e.g. a busy port) must not lock in this port.
            # Remove only the container we just created, never its named volumes.
            podman("rm", "--ignore", container_id, check=False)
            raise
    print(f"FreshRSS: {url(port)}")


def cleanup():
    leftovers = [name for name in (UPDATE_CONTAINER, PREVIOUS_CONTAINER) if container_exists(name)]
    if not leftovers:
        print("No leftover FreshRSS update containers found.")
        return

    # A partial update can leave the only recoverable container under a temporary name.
    if not container_exists() or inspect("container", ".State.Status", CONTAINER) != "running":
        raise CliError("Cannot clean up update leftovers while the main FreshRSS container is not running. "
                       "Inspect the containers with 'podman ps -a' before retrying.")

    # Do not force removal of a running leftover or remove any attached volumes.
    podman("rm", "--ignore", *leftovers)


def update():
    for name in (UPDATE_CONTAINER, PREVIOUS_CONTAINER):
        if container_exists(name):
            raise CliError(f"Found {name} from an unfinished update. Inspect the containers before retrying.")

    podman("pull", IMAGE)
    if not container_exists():
        print("FreshRSS image is ready. Run 'uv run freshrss start' to create the container.")
        return

    latest = inspect("image", ".Id", IMAGE).removeprefix("sha256:")
    current = inspect("container", ".Image", CONTAINER).removeprefix("sha256:")
    if current == latest:
        print("FreshRSS is already up to date.")
        return

    state = inspect("container", ".State.Status", CONTAINER)
    if state != "running" and state not in STOPPED_STATES:
        raise CliError(f"Cannot update FreshRSS while its container is {state!r}.")
    port = configured_port()
    refresh = configured_refresh()
    confirm("The update replaces the FreshRSS container and may migrate data in its existing volumes. "
            "Back up both volumes first.", "Update cancelled.")

    try:
        # Prepare the replacement before taking the existing server offline.
        options = container_options(UPDATE_CONTAINER, port, refresh)
        create_container("--pull=never", *options, latest)
        if state == "running":
            podman("stop", CONTAINER)
        podman("rename", CONTAINER, PREVIOUS_CONTAINER)
        podman("rename", UPDATE_CONTAINER, CONTAINER)
        if state == "running":
            podman("start", CONTAINER)
        podman("rm", PREVIOUS_CONTAINER)
    except (subprocess.CalledProcessError, KeyboardInterrupt):
        print("Update did not finish. Inspect the FreshRSS containers with 'podman ps -a' before retrying. "
              "Do not start the previous container against possibly migrated data.", file=sys.stderr)
        raise

    if state == "running":
        print(f"FreshRSS updated: {url(port)}")
    else:
        print("FreshRSS updated and left stopped.")


def status():
    if not container_exists():
        print("FreshRSS: not created")
        return
    state = inspect("container", ".State.Status", CONTAINER)
    print(f"FreshRSS: {state}", flush=True)
    print(f"Local URL: {url(configured_port())}")
    print(f"Refresh minutes: {configured_refresh() or 'off'}", flush=True)
    if state == "running":
        run_helper("status")
    else:
        print("Latest feed update: unavailable (container is not running)")


def backup(path):
    if path is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = Path(f"freshrss-{timestamp}.sqlite")

    # Stage privately in the destination directory; link publishes without clobbering.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".freshrss-", mode="wb") as temp:
        run_helper("backup", stdout=temp)
        if os.fstat(temp.fileno()).st_size == 0:
            raise CliError("Backup produced no output; no file saved.")
        try:
            os.link(temp.name, path)
        except FileExistsError as error:
            raise CliError(f"File already exists: {path}") from error
    print(f"Saved {path}")


def confirm(warning, cancelled):
    print(f"WARNING: {warning}\nContinue? [y/N] ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline() not in ("y\n", "Y\n"):
        raise Cancelled(cancelled)


def restore(path):
    if not path.is_file():
        raise CliError(f"Input file not found: {path}")
    with path.open("rb") as source:
        confirm(f"Restoring {path} will replace the default account's feed database. "
                "Changes since the backup will be lost.", "Restore cancelled.")
        run_helper("restore", stdin=source)


def port_number(value):
    try:
        port = int(value)
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535")


def refresh_minutes(value):
    if value == "off":
        return ""
    minutes = value.split(",")
    if any(re.fullmatch(r"[0-9]{1,2}", minute) is None or int(minute) > 59 for minute in minutes):
        raise argparse.ArgumentTypeError("refresh must be a comma-separated list of minutes from 0 to 59, or 'off'")
    return ",".join(str(minute) for minute in sorted({int(minute) for minute in minutes}))


def build_parser():
    parser = argparse.ArgumentParser(prog="freshrss", description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True, title="commands", metavar="COMMAND")
    descriptions = {
        "start": "Create or start the container.",
        "stop": "Stop the container without removing its data.",
        "restart": "Restart the existing container without replacing it.",
        "status": "Show the container state, local URL, and refresh schedule.",
        "fetch": "Run the FreshRSS feed refresh job now.",
        "backup": "Save the default account's feed database as SQLite.",
        "restore": "Replace the default account's feed database after confirmation.",
        "update": "Pull the latest FreshRSS image and update the container after confirmation.",
        "cleanup": "Remove leftover update containers once the main container is running.",
    }
    for command, description in descriptions.items():
        subcommand = subcommands.add_parser(command, help=description, description=description)
        if command == "start":
            subcommand.add_argument("--port", metavar="PORT", type=port_number,
                                    help=f"loopback port for a new container (default: {DEFAULT_PORT})")
            subcommand.add_argument("--refresh", metavar="MINUTES", type=refresh_minutes,
                                    help=f"minutes past each hour, or 'off' (new container default: {DEFAULT_REFRESH})")
        elif command == "backup":
            subcommand.add_argument("file", type=Path, nargs="?", metavar="FILE",
                                    help="output file (default: a timestamped file in the current directory)")
        elif command == "restore":
            subcommand.add_argument("file", type=Path, metavar="FILE", help="input file on the host")
    return parser


def main():
    args = build_parser().parse_args()
    command = args.command
    started = monotonic_ns()
    outcome, exit_code = "completed", 0
    try:
        if command == "start":
            start(args.port, args.refresh)
        elif command == "stop":
            podman("stop", "--ignore", CONTAINER)
        elif command == "restart":
            port = configured_port()
            install_refresh_job(CONTAINER)
            podman("restart", CONTAINER)
            print(f"FreshRSS: {url(port)}")
        elif command == "status":
            status()
        elif command == "fetch":
            app_exec("php", "app/actualize_script.php")
        elif command == "backup":
            backup(args.file)
        elif command == "restore":
            restore(args.file)
        elif command == "update":
            update()
        elif command == "cleanup":
            cleanup()
    except (CliError, OSError) as error:
        print(f"freshrss: {error}", file=sys.stderr)
        outcome, exit_code = ("cancelled" if isinstance(error, Cancelled) else "failed"), 1
    except subprocess.CalledProcessError as error:
        # Podman or FreshRSS already reported the error. Do not dump the PHP argv.
        outcome = "failed"
        exit_code = error.returncode if error.returncode > 0 else 128 - error.returncode
    except KeyboardInterrupt:
        print("\nfreshrss: Interrupted.", file=sys.stderr)
        outcome, exit_code = "interrupted", 130
    if command != "status":
        report_outcome(command, outcome, exit_code, started)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
