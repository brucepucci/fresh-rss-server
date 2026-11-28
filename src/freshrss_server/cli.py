"""Operate the local FreshRSS container with Podman."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from time import monotonic_ns

from .config import Config, ConfigError, ContainerLog, init_configs, load_config, parse_refresh, valid_port


CONTAINER = "freshrss"
UPDATE_CONTAINER = "freshrss-update"
PREVIOUS_CONTAINER = "freshrss-previous"
IMAGE = "docker.io/freshrss/freshrss:latest"
APP_DIR = "/var/www/FreshRSS"
HOST = "127.0.0.1"
DEFAULT_REFRESH = "0,20,40"
STOPPED_STATES = ("configured", "created", "exited", "stopped")
PACKAGE_DIR = Path(__file__).resolve().parent
HELPER = PACKAGE_DIR / "container.php"
REFRESH_FILES = (
    ("refresh.sh", "/usr/local/bin/freshrss-refresh"),
    ("refresh.crontab", "/etc/crontab.freshrss.default"),
)


@dataclass(frozen=True)
class Instance:
    name: str
    default_port: int
    data_volume: str
    extensions_volume: str


PRODUCTION = Instance(CONTAINER, 8080, "freshrss_data", "freshrss_extensions")
TEST = Instance("freshrss-test", 8081, "freshrss_test_data", "freshrss_test_extensions")
LIFECYCLE = {
    "start": "Create or start the container.",
    "stop": "Stop the container without removing its data.",
    "restart": "Restart the existing container without replacing it.",
}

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


class Cancelled(CliError):
    """A change the user declined at a confirmation prompt."""


def append_cli_log(path, record):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
            raise OSError("path is not a regular file")
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        log.write(json.dumps({"timestamp": timestamp, **record}) + "\n")


def report_outcome(command, instance, outcome, exit_code, started, path=None):
    operation = "refresh" if command == "fetch" else command
    record = {
        "event": f"{operation}.{outcome}", "source": "cli", "instance": "test" if instance is TEST else "production",
        "duration_ms": (monotonic_ns() - started) // 1_000_000, "exit_code": exit_code,
    }
    if path is not None:
        try:
            append_cli_log(path, record)
            return
        except OSError as error:
            print(f"freshrss: could not write CLI log {path}: {error}", file=sys.stderr)
    message = " ".join(f"{key}={value}" for key, value in record.items())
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


def resource_exists(kind, name):
    result = podman(kind, "exists", name, check=False)
    if result.returncode not in (0, 1):
        raise CliError(f"Podman could not check whether {name} exists.")
    return result.returncode == 0


def container_exists(name=CONTAINER):
    return resource_exists("container", name)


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


def configured_port(name, requested=None):
    output = inspect("container", "json .HostConfig.PortBindings", name)
    try:
        binding, = json.loads(output)["80/tcp"]
        port = int(binding["HostPort"])
        if binding["HostIp"] != HOST or not 1 <= port <= 65535:
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise CliError(f"{name} does not have a single {HOST} port mapping for 80/tcp. "
                       f"Check 'podman container inspect {name}'.") from error
    if requested is not None and port != requested:
        raise CliError(f"{name} is configured for port {port}, not {requested}. "
                       f"Omit --port or use --port {port}.")
    return port


def url(port):
    return f"http://{HOST}:{port}"


def configured_refresh(name):
    output = inspect("container", "json .Config.Env", name)
    try:
        return next((entry.removeprefix("CRON_MIN=") for entry in json.loads(output)
                     if entry.startswith("CRON_MIN=")), None)
    except (AttributeError, TypeError, ValueError) as error:
        raise CliError(f"Could not read the feed refresh schedule for {name}.") from error


def configure_refresh(name, state, refresh):
    if configured_refresh(name) == refresh:
        return
    if state not in STOPPED_STATES:
        raise CliError(f"Cannot change feed refresh minutes while {name} is {state!r}. "
                       "Stop it first, then rerun start with --refresh.")
    # The FreshRSS entrypoint installs the cron job from CRON_MIN at startup.
    podman("update", "--env", f"CRON_MIN={refresh}", name)


def configured_logging(name):
    output = inspect("container", "json .HostConfig.LogConfig", name)
    try:
        settings = json.loads(output)
        driver = settings["Type"]
        file = Path(settings["Path"]) if settings.get("Path") and driver == "k8s-file" else None
    except (KeyError, TypeError, ValueError) as error:
        raise CliError(f"Could not read Podman log settings for {name}.") from error
    if file is not None:
        # Podman's default path is inside this container's own storage. A
        # replacement must get its own default file, not reuse that old path.
        static_dir = inspect("container", ".StaticDir", name)
        if file == Path(static_dir) / "ctr.log":
            file = None
    return ContainerLog(driver, file)


def container_options(instance, port, refresh, logging, *, name=None):
    refresh_env = () if refresh is None else ("--env", f"CRON_MIN={refresh}")
    log_options = () if logging.driver is None else ("--log-driver", logging.driver)
    if logging.file is not None:
        log_options += ("--log-opt", f"path={logging.file}")
    return (
        "--name", name or instance.name, "--restart", "unless-stopped",
        "--publish", f"{HOST}:{port}:80", *refresh_env, *log_options,
        "--volume", f"{instance.data_volume}:{APP_DIR}/data",
        "--volume", f"{instance.extensions_volume}:{APP_DIR}/extensions",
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


def start(instance, requested_port, refresh, logging):
    if container_exists(instance.name):
        port = configured_port(instance.name, requested_port)
        if logging.driver is not None and configured_logging(instance.name) != logging:
            raise CliError(f"{instance.name} already exists with different Podman log settings. "
                           "Changing them requires replacing the container. See the configuration section in README.md.")
        state = inspect("container", ".State.Status", instance.name)
        if refresh is not None:
            configure_refresh(instance.name, state, refresh)
        if state in STOPPED_STATES:
            install_refresh_job(instance.name)
        podman("start", instance.name)
    else:
        port = instance.default_port if requested_port is None else requested_port
        schedule = DEFAULT_REFRESH if refresh is None else refresh
        container_id = create_container(*container_options(instance, port, schedule, logging), IMAGE)
        try:
            podman("start", container_id)
        except (subprocess.CalledProcessError, KeyboardInterrupt):
            # A failed first start (e.g. a busy port) must not lock in this port.
            # Remove only the container we just created, never its named volumes.
            podman("rm", "--ignore", container_id, check=False)
            raise
    print(f"FreshRSS: {url(port)}")


def destroy_test():
    confirm("This permanently deletes the FreshRSS test container and its test data and extensions. "
            "Production is not affected.", "Test destroy cancelled.")
    podman("rm", "--force", "--ignore", TEST.name)
    volumes = [name for name in (TEST.data_volume, TEST.extensions_volume) if resource_exists("volume", name)]
    if volumes:
        podman("volume", "rm", *volumes)
    print("FreshRSS test instance removed.")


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


def update(logging):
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
    port = configured_port(CONTAINER)
    refresh = configured_refresh(CONTAINER)
    if logging.driver is None:
        logging = configured_logging(CONTAINER)
    confirm("The update replaces the FreshRSS container and may migrate data in its existing volumes. "
            "Back up your data first.", "Update cancelled.")

    try:
        # Prepare the replacement before taking the existing server offline.
        options = container_options(PRODUCTION, port, refresh, logging, name=UPDATE_CONTAINER)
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
    state = inspect("container", ".State.Status", CONTAINER) if container_exists() else "not created"
    print(f"FreshRSS: {state}", flush=True)
    if state == "running":
        run_helper("status")
    else:
        print("Last feed update: unavailable (container is not running)")


def write_output(command, path, backup_directory):
    if path is None:
        prefix, extension = OUTPUTS[command]
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        directory = backup_directory if command in ("backup", "backup-settings") else None
        path = (directory or Path(".")) / f"{prefix}-{timestamp}.{extension}"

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
        raise Cancelled(cancelled)


def read_input(command, path):
    if not path.is_file():
        raise CliError(f"Input file not found: {path}")
    with path.open("rb") as source:
        if command in RESTORE_WARNINGS:
            confirm(f"Restoring {path} will {RESTORE_WARNINGS[command]}.", "Restore cancelled.")
        run_helper(command, stdin=source)


def port_number(value):
    try:
        port = int(value)
        if valid_port(port):
            return port
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535")


def refresh_minutes(value):
    try:
        return parse_refresh(value)
    except ConfigError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def add_lifecycle_commands(subcommands, default_port):
    for command, description in LIFECYCLE.items():
        subcommand = subcommands.add_parser(command, help=description, description=description)
        help_text = "require this host port on the existing container"
        if command == "start":
            help_text += f", or use it when creating one (default for new containers: {default_port})"
        subcommand.add_argument("--port", metavar="PORT", type=port_number, help=help_text)
        if command == "start":
            subcommand.add_argument("--refresh", metavar="MINUTES", type=refresh_minutes,
                                    help=f"minutes past each hour, or 'off' (new container default: {DEFAULT_REFRESH})")


def build_parser():
    parser = argparse.ArgumentParser(prog="freshrss", description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True, title="commands", metavar="COMMAND")
    add_lifecycle_commands(subcommands, PRODUCTION.default_port)
    test_parser = subcommands.add_parser("test", help="Manage the separate FreshRSS test server.")
    test_commands = test_parser.add_subparsers(dest="test_command", required=True, title="commands", metavar="COMMAND")
    add_lifecycle_commands(test_commands, TEST.default_port)
    description = "Permanently remove the test container and test volumes after confirmation."
    test_commands.add_parser("destroy", help=description, description=description)

    descriptions = {
        "init-config": "Create starter JSON configs for production and test without overwriting existing files.",
        "cleanup": "Remove leftover update containers once the main container is running.",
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
            directory = "configured backup directory or current directory" if command != "export" else "current directory"
            subcommand.add_argument("file", type=Path, nargs="?", metavar="FILE",
                                    help=f"output file (default: a timestamped file in the {directory})")
        elif command in RESTORE_WARNINGS or command == "import":
            subcommand.add_argument("file", type=Path, metavar="FILE", help="input file on the host")
    return parser


def main():
    args = build_parser().parse_args()
    instance = TEST if args.command == "test" else PRODUCTION
    command = args.test_command if args.command == "test" else args.command
    started = monotonic_ns()
    outcome, exit_code = "completed", 0
    config = Config()
    try:
        if command not in ("init-config", "status"):
            config = load_config(test=instance is TEST)
        if command == "init-config":
            for path, created in init_configs():
                print(f"{'Created' if created else 'Kept'} {path}")
        elif command in OUTPUTS:
            write_output(command, args.file, config.backup_directory)
        elif command in RESTORE_WARNINGS or command == "import":
            read_input(command, args.file)
        elif command == "start":
            port = config.port if args.port is None else args.port
            refresh = config.refresh if args.refresh is None else args.refresh
            start(instance, port, refresh, config.container_log)
        elif command == "stop":
            if args.port is not None:
                configured_port(instance.name, args.port)
            podman("stop", "--ignore", instance.name)
        elif command == "restart":
            port = configured_port(instance.name, args.port)
            install_refresh_job(instance.name)
            podman("restart", instance.name)
            print(f"FreshRSS: {url(port)}")
        elif command == "destroy":
            destroy_test()
        elif command == "cleanup":
            cleanup()
        elif command == "update":
            update(config.container_log)
        elif command == "status":
            status()
        elif command == "fetch":
            app_exec("php", "app/actualize_script.php")
    except (CliError, ConfigError, OSError) as error:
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
        report_outcome(command, instance, outcome, exit_code, started, config.cli_log)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
