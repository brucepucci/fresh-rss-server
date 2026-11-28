"""Operate the local FreshRSS container with Podman."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import tempfile


CONTAINER = "freshrss"
UPDATE_CONTAINER = "freshrss-update"
PREVIOUS_CONTAINER = "freshrss-previous"
IMAGE = "docker.io/freshrss/freshrss:latest"
APP_DIR = "/var/www/FreshRSS"
URL = "http://127.0.0.1:8080"
HELPER = Path(__file__).resolve().with_name("container.php")

OUTPUTS = {
    "backup": ("freshrss", "sqlite"),
    "backup-settings": ("freshrss-settings", "json"),
    "export": ("freshrss", "opml"),
}
RESTORE_WARNINGS = {
    "restore": "replace the default account's feed database. Changes since the backup will be lost",
    "restore-settings": "replace the default account's settings, including login and API credentials",
}


class CliError(Exception):
    """An error to show without a traceback."""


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
    # stdin stays available for restore/import and stdout for backup/export.
    source = HELPER.read_text(encoding="utf-8").removeprefix("<?php")
    app_exec("php", "-d", "display_errors=stderr", "-r", source, command, stdin=stdin, stdout=stdout)


def container_options(name):
    return (
        "--name", name, "--restart", "unless-stopped",
        "--publish", "127.0.0.1:8080:80", "--env", "CRON_MIN=13,43",
        "--volume", f"freshrss_data:{APP_DIR}/data",
        "--volume", f"freshrss_extensions:{APP_DIR}/extensions",
    )


def start():
    if container_exists():
        podman("start", CONTAINER)
    else:
        podman("run", "--detach", *container_options(CONTAINER), IMAGE)
    print(f"FreshRSS: {URL}")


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
    if state not in ("running", "configured", "created", "exited", "stopped"):
        raise CliError(f"Cannot update FreshRSS while its container is {state!r}.")
    confirm("The update replaces the FreshRSS container and may migrate data in its existing volumes. "
            "Back up your data first.", "Update cancelled.")

    try:
        # Prepare the replacement before taking the existing server offline.
        podman("create", "--pull=never", *container_options(UPDATE_CONTAINER), latest)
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
        print(f"FreshRSS updated: {URL}")
    else:
        print("FreshRSS updated and left stopped.")


def status():
    state = inspect("container", ".State.Status", CONTAINER) if container_exists() else "not created"
    print(f"FreshRSS: {state}", flush=True)
    if state == "running":
        run_helper("status")
    else:
        print("Last feed update: unavailable (container is not running)")


def write_output(command, path):
    if path is None:
        prefix, extension = OUTPUTS[command]
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = Path(f"{prefix}-{timestamp}.{extension}")

    # Stage privately in the destination directory; link publishes without clobbering.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".freshrss-", mode="wb") as temp:
        run_helper(command, stdout=temp)
        if os.fstat(temp.fileno()).st_size == 0:
            raise CliError(f"{command} produced no output; no file saved.")
        try:
            os.link(temp.name, path)
        except FileExistsError as error:
            raise CliError(f"File already exists: {path}") from error
    print(f"Saved {path}")


def confirm(warning, cancelled):
    print(f"WARNING: {warning}\nContinue? [y/N] ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline() not in ("y\n", "Y\n"):
        raise CliError(cancelled)


def read_input(command, path):
    if not path.is_file():
        raise CliError(f"Input file not found: {path}")
    with path.open("rb") as source:
        if command in RESTORE_WARNINGS:
            confirm(f"Restoring {path} will {RESTORE_WARNINGS[command]}.", "Restore cancelled.")
        run_helper(command, stdin=source)


def build_parser():
    parser = argparse.ArgumentParser(prog="freshrss", description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True, title="commands", metavar="COMMAND")
    descriptions = {
        "start": "Create or start the container.",
        "stop": "Stop the container without removing its data.",
        "update": "Pull the latest FreshRSS image and update the container after confirmation.",
        "status": "Show the container state and last successful feed update.",
        "fetch": "Run the FreshRSS feed refresh job now.",
        "backup": "Save the default account's feed database as SQLite.",
        "restore": "Replace the default account's feed database after confirmation.",
        "backup-settings": "Save the default account's settings as JSON.",
        "restore-settings": "Replace the default account's settings after confirmation.",
        "import": "Import OPML subscriptions into the default account.",
        "export": "Export the default account's subscriptions as OPML.",
    }
    for command, description in descriptions.items():
        subcommand = subcommands.add_parser(command, help=description, description=description)
        if command in OUTPUTS:
            subcommand.add_argument("file", type=Path, nargs="?", metavar="FILE",
                                    help="output file (default: a timestamped file in the current directory)")
        elif command in RESTORE_WARNINGS or command == "import":
            subcommand.add_argument("file", type=Path, metavar="FILE", help="input file on the host")
    return parser


def main():
    args = build_parser().parse_args()
    command = args.command
    try:
        if command in OUTPUTS:
            write_output(command, args.file)
        elif command in RESTORE_WARNINGS or command == "import":
            read_input(command, args.file)
        elif command == "start":
            start()
        elif command == "stop":
            podman("stop", "--ignore", CONTAINER)
        elif command == "update":
            update()
        elif command == "status":
            status()
        elif command == "fetch":
            app_exec("php", "app/actualize_script.php")
    except (CliError, OSError) as error:
        print(f"freshrss: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        # Podman or FreshRSS already reported the error. Do not dump the PHP argv.
        return error.returncode if error.returncode > 0 else 128 - error.returncode
    except KeyboardInterrupt:
        print("\nfreshrss: Interrupted.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
