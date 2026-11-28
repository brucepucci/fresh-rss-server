"""Load and validate the two per-user FreshRSS instance configs."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re


class ConfigError(ValueError):
    """An invalid configuration file or value."""


@dataclass(frozen=True)
class ContainerLog:
    driver: str | None = None
    file: Path | None = None


@dataclass(frozen=True)
class Config:
    port: int | None = None
    refresh: str | None = None
    container_log: ContainerLog = ContainerLog()
    cli_log: Path | None = None
    backup_directory: Path | None = None


def config_path(*, test=False):
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    base = xdg if xdg.is_absolute() else Path.home() / ".config"
    return base / "freshrss" / ("config-test.json" if test else "config.json")


def valid_port(port):
    return type(port) is int and 1 <= port <= 65535


def parse_refresh(value):
    if value == "off":
        return ""
    if not isinstance(value, str):
        raise ConfigError("refresh must be a comma-separated list of minutes from 0 to 59, or 'off'")
    minutes = value.split(",")
    if any(re.fullmatch(r"[0-9]{1,2}", minute) is None or int(minute) > 59 for minute in minutes):
        raise ConfigError("refresh must be a comma-separated list of minutes from 0 to 59, or 'off'")
    return ",".join(str(minute) for minute in sorted({int(minute) for minute in minutes}))


def template(*, test):
    settings = {
        "port": None,
        "refresh": None,
        "logging": {"container_driver": None, "container_file": None, "cli_file": None},
    }
    if not test:
        settings["backup_directory"] = None
    return settings


def check_keys(value, allowed, label):
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be a JSON object")
    unknown = value.keys() - allowed.keys()
    if unknown:
        raise ConfigError(f"unknown {label} keys: {', '.join(sorted(unknown))}")


def optional_path(value, label):
    if value is None:
        return None
    if isinstance(value, str) and value and "\0" not in value:
        try:
            path = Path(value).expanduser()
        except RuntimeError:
            pass
        else:
            if path.is_absolute():
                return Path(os.path.abspath(path))
    raise ConfigError(f"{label} must be an absolute path (~/ is supported)")


def load_config(*, test=False):
    path = config_path(test=test)
    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Config()
    except UnicodeError as error:
        raise ConfigError(f"{path}: the file must be UTF-8 JSON") from error

    try:
        settings = json.loads(source)
        allowed = template(test=test)
        check_keys(settings, allowed, "config")
        port = settings.get("port")
        if port is not None and not valid_port(port):
            raise ConfigError("port must be an integer from 1 to 65535")
        refresh = settings.get("refresh")

        logging = settings.get("logging")
        if logging is None:
            logging = {}
        check_keys(logging, allowed["logging"], "logging")
        driver = logging.get("container_driver")
        if driver not in (None, "journald", "k8s-file"):
            raise ConfigError("logging.container_driver must be 'journald' or 'k8s-file'")
        container_file = optional_path(logging.get("container_file"), "logging.container_file")
        cli_file = optional_path(logging.get("cli_file"), "logging.cli_file")
        if container_file is not None:
            if driver == "journald":
                raise ConfigError("logging.container_file requires the 'k8s-file' driver")
            if container_file == cli_file:
                raise ConfigError("logging.container_file and logging.cli_file must be different files")
            driver = "k8s-file"
        return Config(
            port=port,
            refresh=parse_refresh(refresh) if refresh is not None else None,
            container_log=ContainerLog(driver, container_file),
            cli_log=cli_file,
            backup_directory=optional_path(settings.get("backup_directory"), "backup_directory"),
        )
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path}:{error.lineno}: {error.msg}") from error
    except ConfigError as error:
        raise ConfigError(f"{path}: {error}") from error


def init_configs():
    for test in (False, True):
        path = config_path(test=test)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            yield path, False
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(template(test=test), stream, indent=2)
            stream.write("\n")
        yield path, True
