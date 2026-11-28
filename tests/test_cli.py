"""Exercise the host CLI without access to a real container."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


CLI = Path(sys.executable).with_name("freshrss")
FAKE_PODMAN = f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with Path('podman.log').open('a') as log:
    print(json.dumps(args), file=log)
if args[0] == os.environ.get('FAKE_FAILURE'):
    sys.exit(125)
if args[:2] == ['container', 'exists']:
    if args[-1] == 'freshrss':
        sys.exit(int(os.environ.get('FAKE_EXISTS', '0')))
    if args[-1] == 'freshrss-test':
        sys.exit(int(os.environ.get('FAKE_TEST_EXISTS', '1')))
    sys.exit(0 if args[-1] in os.environ.get('FAKE_PENDING_UPDATE', '').split(',') else 1)
if args[:2] == ['volume', 'exists']:
    sys.exit(0 if args[-1] in os.environ.get('FAKE_VOLUMES', '').split(',') else 1)
if args[:2] == ['image', 'inspect']:
    print('new-image')
if args[:2] == ['container', 'inspect']:
    if args[3] == '{{{{.Image}}}}':
        print(os.environ.get('FAKE_IMAGE', 'new-image'))
    elif args[3] == '{{{{json .HostConfig.PortBindings}}}}':
        port = os.environ.get('FAKE_TEST_PORT', '8081') if args[-1] == 'freshrss-test' else os.environ.get('FAKE_PORT', '8080')
        binding = dict(HostIp='127.0.0.1', HostPort=port)
        print(json.dumps({{'80/tcp': [binding]}}))
    elif args[3] == '{{{{json .Config.Env}}}}':
        print(json.dumps(['CRON_MIN=' + os.environ.get('FAKE_REFRESH', '0,20,40')]))
    elif args[3] == '{{{{json .HostConfig.LogConfig}}}}':
        print(json.dumps(dict(Type=os.environ.get('FAKE_LOG_DRIVER', 'journald'),
                              Path=os.environ.get('FAKE_LOG_PATH', ''))))
    elif args[3] == '{{{{.StaticDir}}}}':
        print('/podman/userdata')
    else:
        print(os.environ.get('FAKE_STATE', 'running'))
if args[0] == 'create':
    print('new-container-id')
if args[-1] in ('import', 'restore', 'restore-settings'):
    assert '--interactive' in args
    sys.stdout.buffer.write(sys.stdin.buffer.read())
elif args[-1] == 'status':
    print('Last feed update (test): 2026-01-01 12:00:00 UTC')
elif args[-1] in ('backup', 'backup-settings', 'export'):
    mode = os.environ.get('FAKE_BACKUP', 'success')
    if mode != 'empty':
        print('snapshot')
    if mode == 'failure':
        sys.exit(1)
"""


FAKE_SYSTEMD_CAT = f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys

message = sys.stdin.read()
if os.environ.get('FAKE_JOURNAL_FAILURE'):
    sys.exit(1)
with Path('journal.log').open('a') as log:
    print(json.dumps([sys.argv[1:], message.strip()]), file=log)
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        for name, source in (("podman", FAKE_PODMAN), ("systemd-cat", FAKE_SYSTEMD_CAT)):
            fake = self.directory / name
            fake.write_text(source)
            fake.chmod(0o700)
        self.env = {**os.environ, "PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}",
                    "HOME": str(self.directory), "XDG_CONFIG_HOME": str(self.directory / "config")}
        self.config_dir = self.directory / "config" / "freshrss"
        self.log = self.directory / "podman.log"
        self.journal = self.directory / "journal.log"

    def cli(self, *args, answer="", **env):
        return subprocess.run([CLI, *args], cwd=self.directory,
                              env={**self.env, **env}, input=answer, capture_output=True, text=True)

    def write_config(self, settings, *, test=False):
        self.config_dir.mkdir(parents=True, exist_ok=True)
        path = self.config_dir / ("config-test.json" if test else "config.json")
        path.write_text(json.dumps(settings))
        return path

    def podman_calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def podman_actions(self):
        return [args[-1] if args[0] == "exec" else args[0] for args in self.podman_calls()]

    def test_help_and_invalid_arguments_do_not_need_podman(self):
        help_text = self.cli("--help").stdout
        for command in ("backup-settings", "restart", "cleanup", "test"):
            self.assertIn(command, help_text)
        self.assertIn("FILE", self.cli("restore", "--help").stdout)
        self.assertIn("--port PORT", self.cli("test", "start", "--help").stdout)
        self.assertEqual(self.cli("restore").returncode, 2)
        for args in (("start", "0"), ("test", "stop", "65536"), ("restart", "abc")):
            with self.subTest(args=args):
                *command, port = args
                result = self.cli(*command, "--port", port)
                self.assertEqual(result.returncode, 2)
                self.assertIn("port must be an integer from 1 to 65535", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.journal.exists())

    def test_refresh_rejects_invalid_minutes_without_calling_podman(self):
        for minutes in ("", "4,", "4,60", "*/20", "-1"):
            with self.subTest(minutes=minutes):
                result = self.cli("start", f"--refresh={minutes}")
                self.assertEqual(result.returncode, 2)
                self.assertIn("comma-separated list of minutes from 0 to 59", result.stderr)
        self.assertFalse(self.log.exists())

    def test_init_config_uses_home_and_never_overwrites(self):
        env = {"XDG_CONFIG_HOME": ""}
        result = self.cli("init-config", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        directory = self.directory / ".config" / "freshrss"
        production, test = directory / "config.json", directory / "config-test.json"
        self.assertEqual(stat.S_IMODE(production.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(test.stat().st_mode), 0o600)
        self.assertIsNone(json.loads(production.read_text())["backup_directory"])
        self.assertIsNone(json.loads(test.read_text())["refresh"])
        production.write_text('{"port": 9999}\n')
        result = self.cli("init-config", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Kept {production}", result.stdout)
        self.assertEqual(production.read_text(), '{"port": 9999}\n')
        self.assertFalse(self.log.exists())

    def test_config_controls_each_slot_and_start_flags_override_it(self):
        self.write_config({"port": 9000, "refresh": "04,24,44"})
        self.write_config({"port": 9001, "refresh": "off", "logging": {"container_file": "~/test.log"}}, test=True)
        cases = [
            (("start",), "9000", "4,24,44", False),
            (("start", "--port", "9002", "--refresh", "10,40"), "9002", "10,40", False),
            (("test", "start"), "9001", "", True),
        ]
        for args, port, schedule, is_test in cases:
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                result = self.cli(*args, FAKE_EXISTS="1")
                self.assertEqual(result.returncode, 0, result.stderr)
                create = next(call for call in self.podman_calls() if call[0] == "create")
                self.assertEqual(create[create.index("--publish") + 1], f"127.0.0.1:{port}:80")
                self.assertEqual(create[create.index("--env") + 1], f"CRON_MIN={schedule}")
                if is_test:
                    self.assertEqual(create[create.index("--log-driver") + 1], "k8s-file")
                    self.assertEqual(create[create.index("--log-opt") + 1], f"path={self.directory / 'test.log'}")
                else:
                    self.assertNotIn("--log-driver", create)

    def test_invalid_config_fails_before_touching_podman(self):
        for settings, message in (({"port": True}, "port must be an integer"),
                                  ({"refresh": [0, 20]}, "refresh must be a comma-separated list"),
                                  ({"unknown": 123}, "unknown config keys"),
                                  ({"logging": {"container_driver": "journald", "container_file": "~/app.log"}},
                                   "container_file requires the 'k8s-file' driver")):
            with self.subTest(settings=settings):
                path = self.write_config(settings)
                result = self.cli("start")
                self.assertEqual(result.returncode, 1)
                self.assertIn(str(path), result.stderr)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.log.exists())

    def test_existing_container_is_not_replaced_when_logging_config_changes(self):
        self.write_config({"logging": {"container_file": "~/fresh.log"}})
        result = self.cli("start")
        self.assertEqual(result.returncode, 1)
        self.assertIn("requires replacing the container", result.stderr)
        self.assertEqual(set(self.podman_actions()), {"container"})

    def test_configured_backup_directory_and_cli_jsonl(self):
        backups = self.directory / "backups"
        backups.mkdir()
        self.write_config({"backup_directory": "~/backups", "logging": {"cli_file": "~/operations.jsonl"}})
        for args in (("backup",), ("backup-settings",), ("backup", "override.sqlite"), ("export",)):
            result = self.cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(backups.glob("*.sqlite"))), 1)
        self.assertEqual(len(list(backups.glob("*.json"))), 1)
        self.assertEqual(len(list(backups.iterdir())), 2)
        self.assertTrue((self.directory / "override.sqlite").is_file())
        self.assertEqual(len(list(self.directory.glob("*.opml"))), 1)
        log = self.directory / "operations.jsonl"
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([record["event"] for record in records],
                         ["backup.completed", "backup-settings.completed", "backup.completed", "export.completed"])
        self.assertTrue(all(record["instance"] == "production" and record["exit_code"] == 0 for record in records))
        self.assertFalse(self.journal.exists())

    def test_start_creates_only_when_missing(self):
        for exists, calls in (("0", ["container", "container", "container", "start"]),
                              ("1", ["container", "create", "cp", "cp", "start"]), ("125", ["container"])):
            with self.subTest(exists=exists):
                self.log.unlink(missing_ok=True)
                result = self.cli("start", FAKE_EXISTS=exists)
                self.assertEqual(result.returncode == 0, exists != "125")
                self.assertEqual(self.podman_actions(), calls)

    def test_start_uses_fixed_instance_names_and_separate_volumes_on_default_or_custom_ports(self):
        instances = (((), "freshrss", "freshrss", "8080"),
                     (("test",), "freshrss-test", "freshrss_test", "8081"))
        for prefix, name, volume_prefix, default in instances:
            for requested in (None, "9001"):
                with self.subTest(name=name, requested=requested):
                    self.log.unlink(missing_ok=True)
                    options = ["--port", requested] if requested else []
                    result = self.cli(*prefix, "start", *options, FAKE_EXISTS="1")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    port = requested or default
                    self.assertIn(f"http://127.0.0.1:{port}", result.stdout)
                    exists, create, wrapper, template, start = self.podman_calls()
                    self.assertEqual([exists, create, start], [
                        ["container", "exists", name],
                        ["create", "--name", name, "--restart", "unless-stopped",
                         "--publish", f"127.0.0.1:{port}:80", "--env", "CRON_MIN=0,20,40",
                         "--volume", f"{volume_prefix}_data:/var/www/FreshRSS/data",
                         "--volume", f"{volume_prefix}_extensions:/var/www/FreshRSS/extensions",
                         "docker.io/freshrss/freshrss:latest"],
                        ["start", "new-container-id"],
                    ])
                    self.assertEqual(wrapper[0], "cp")
                    self.assertEqual(Path(wrapper[1]).name, "refresh.sh")
                    self.assertEqual(wrapper[2], "new-container-id:/usr/local/bin/freshrss-refresh")
                    self.assertEqual(template[0], "cp")
                    self.assertEqual(Path(template[1]).name, "refresh.crontab")
                    self.assertEqual(template[2], "new-container-id:/etc/crontab.freshrss.default")

    def test_test_start_creates_with_custom_refresh_minutes(self):
        result = self.cli("test", "start", "--port", "9001", "--refresh", "04,24,44")
        self.assertEqual(result.returncode, 0, result.stderr)
        create = self.podman_calls()[1]
        self.assertEqual(create[create.index("--env") + 1], "CRON_MIN=4,24,44")
        self.assertIn("http://127.0.0.1:9001", result.stdout)

    def test_start_changes_refresh_on_an_existing_stopped_container_without_replacing_it(self):
        result = self.cli("start", "--refresh", "04,24,44", FAKE_STATE="exited")
        self.assertEqual(result.returncode, 0, result.stderr)
        changes = [call for call in self.podman_calls() if call[0] != "container"]
        self.assertEqual([call[0] for call in changes], ["update", "cp", "cp", "start"])
        self.assertEqual(changes[0], ["update", "--env", "CRON_MIN=4,24,44", "freshrss"])
        self.assertEqual(changes[-1], ["start", "freshrss"])

    def test_start_does_not_change_refresh_or_restart_a_running_container(self):
        result = self.cli("start", "--refresh", "04,24,44")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Stop it first", result.stderr)
        self.assertEqual(set(self.podman_actions()), {"container"})

        self.log.unlink()
        result = self.cli("start", "--refresh", "40,00,20")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.podman_actions(), ["container", "container", "container", "container", "start"])

    def test_failed_first_start_removes_only_the_new_container_so_the_port_can_be_retried(self):
        result = self.cli("test", "start", "--port", "9001", FAKE_FAILURE="start")
        self.assertEqual(result.returncode, 125)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.podman_calls()[-2:], [
            ["start", "new-container-id"], ["rm", "--ignore", "new-container-id"],
        ])

    def test_existing_lifecycle_refuses_a_different_port_without_changing_anything(self):
        for prefix in ((), ("test",)):
            for command in ("start", "stop", "restart"):
                with self.subTest(prefix=prefix, command=command):
                    self.log.unlink(missing_ok=True)
                    result = self.cli(*prefix, command, "--port", "9002", FAKE_TEST_EXISTS="0",
                                      FAKE_PORT="9001", FAKE_TEST_PORT="9001")
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("configured for port 9001, not 9002", result.stderr)
                    self.assertEqual(set(self.podman_actions()), {"container"})

    def test_test_lifecycle_reuses_the_existing_test_container_and_port(self):
        for command in ("start", "stop", "restart"):
            with self.subTest(command=command):
                self.log.unlink(missing_ok=True)
                options = ["--port", "9001"] if command == "stop" else []
                result = self.cli("test", command, *options, FAKE_TEST_EXISTS="0", FAKE_TEST_PORT="9001")
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.podman_calls()
                self.assertTrue(all(call[-1].split(":", 1)[0] == "freshrss-test" for call in calls), calls)
                actions = [call[0] for call in calls if call[0] != "container"]
                self.assertEqual(actions, ["cp", "cp", "restart"] if command == "restart" else [command])
                if command != "stop":
                    self.assertIn("http://127.0.0.1:9001", result.stdout)

    def test_test_destroy_requires_confirmation_and_removes_only_test_resources(self):
        result = self.cli("test", "destroy")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Test destroy cancelled", result.stderr)
        self.assertFalse(self.log.exists())

        result = self.cli("test", "destroy", answer="y\n",
                          FAKE_VOLUMES="freshrss_test_data,freshrss_test_extensions,freshrss_data")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.podman_calls(), [
            ["rm", "--force", "--ignore", "freshrss-test"],
            ["volume", "exists", "freshrss_test_data"],
            ["volume", "exists", "freshrss_test_extensions"],
            ["volume", "rm", "freshrss_test_data", "freshrss_test_extensions"],
        ])

    def test_status_only_reads_feed_data_for_running_container(self):
        for exists, state, calls in (("1", "not created", ["container"]),
                                     ("0", "exited", ["container", "container"]),
                                     ("0", "running", ["container", "container", "status"])):
            with self.subTest(state=state):
                self.log.unlink(missing_ok=True)
                result = self.cli("status", FAKE_EXISTS=exists, FAKE_STATE=state)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"FreshRSS: {state}\n", result.stdout)
                if state == "running":
                    self.assertIn("Last feed update (test): 2026-01-01 12:00:00 UTC", result.stdout)
                else:
                    self.assertIn("Last feed update: unavailable", result.stdout)
                self.assertEqual(self.podman_actions(), calls)
        self.assertFalse(self.journal.exists())

    def test_stop_and_fetch_dispatch(self):
        for command, call in (("stop", "stop"), ("fetch", "app/actualize_script.php")):
            with self.subTest(command=command):
                self.log.unlink(missing_ok=True)
                result = self.cli(command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.podman_actions(), [call])

    def test_restart_reuses_the_existing_container(self):
        result = self.cli("restart")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("http://127.0.0.1:8080", result.stdout)
        self.assertEqual(self.podman_actions(), ["container", "cp", "cp", "restart"])
        self.assertEqual(self.podman_calls()[-1], ["restart", "freshrss"])

    def test_restart_propagates_failure_without_recreating_the_container(self):
        result = self.cli("restart", FAKE_FAILURE="restart")
        self.assertEqual(result.returncode, 125)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.podman_actions(), ["container", "cp", "cp", "restart"])

    def test_cleanup_is_a_noop_without_leftovers_even_before_first_start(self):
        result = self.cli("cleanup", FAKE_EXISTS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No leftover FreshRSS update containers", result.stdout)
        self.assertEqual(self.podman_calls(), [
            ["container", "exists", "freshrss-update"],
            ["container", "exists", "freshrss-previous"],
        ])

    def test_cleanup_removes_only_leftover_containers_without_force_or_volumes(self):
        result = self.cli("cleanup", FAKE_PENDING_UPDATE="freshrss-update,freshrss-previous")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.podman_calls(), [
            ["container", "exists", "freshrss-update"],
            ["container", "exists", "freshrss-previous"],
            ["container", "exists", "freshrss"],
            ["container", "inspect", "--format", "{{.State.Status}}", "freshrss"],
            ["rm", "--ignore", "freshrss-update", "freshrss-previous"],
        ])

    def test_cleanup_preserves_leftovers_when_the_main_container_is_absent_or_stopped(self):
        for env in ({"FAKE_EXISTS": "1"}, {"FAKE_STATE": "exited"}):
            with self.subTest(env=env):
                self.log.unlink(missing_ok=True)
                result = self.cli("cleanup", FAKE_PENDING_UPDATE="freshrss-previous", **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("main FreshRSS container is not running", result.stderr)
                self.assertNotIn("rm", self.podman_actions())

    def test_cleanup_propagates_removal_errors(self):
        result = self.cli("cleanup", FAKE_PENDING_UPDATE="freshrss-previous", FAKE_FAILURE="rm")
        self.assertEqual(result.returncode, 125)
        self.assertEqual(self.podman_calls()[-1], ["rm", "--ignore", "freshrss-previous"])

    def update_actions(self):
        checks = {"container", "image"}
        return [call for call in self.podman_actions() if call not in checks]

    def test_update_pulls_without_recreating_when_absent_or_current(self):
        for exists in ("0", "1"):
            with self.subTest(exists=exists):
                self.log.unlink(missing_ok=True)
                result = self.cli("update", FAKE_EXISTS=exists)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.update_actions(), ["pull"])

    def test_update_refuses_to_retry_an_unfinished_update(self):
        for name in ("freshrss-update", "freshrss-previous"):
            with self.subTest(name=name):
                self.log.unlink(missing_ok=True)
                result = self.cli("update", answer="y\n", FAKE_PENDING_UPDATE=name)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"Found {name} from an unfinished update", result.stderr)
                self.assertEqual(self.update_actions(), [])

    def test_update_requires_confirmation(self):
        result = self.cli("update", FAKE_IMAGE="old-image")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Update cancelled", result.stderr)
        self.assertEqual(self.update_actions(), ["pull"])

    def test_update_preserves_state_custom_port_and_refresh_schedule(self):
        for state, calls in (("running", ["create", "cp", "cp", "stop", "rename", "rename", "start", "rm"]),
                             ("exited", ["create", "cp", "cp", "rename", "rename", "rm"])):
            with self.subTest(state=state):
                self.log.unlink(missing_ok=True)
                result = self.cli("update", answer="y\n", FAKE_IMAGE="old-image", FAKE_STATE=state,
                                  FAKE_PORT="9000", FAKE_REFRESH="4,24,44")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.update_actions(), ["pull", *calls])
                create = next(call for call in self.podman_calls() if call[0] == "create")
                self.assertEqual(create[create.index("--publish") + 1], "127.0.0.1:9000:80")
                self.assertEqual(create[create.index("--env") + 1], "CRON_MIN=4,24,44")
                if state == "running":
                    self.assertIn("http://127.0.0.1:9000", result.stdout)

    def test_update_uses_configured_driver_or_preserves_existing_log_settings(self):
        for configured, previous_path, expected in (
            (None, str(self.directory / "old.log"), ["--log-driver", "k8s-file", "--log-opt", f"path={self.directory / 'old.log'}"]),
            (None, "/podman/userdata/ctr.log", ["--log-driver", "k8s-file"]),
            ("journald", str(self.directory / "old.log"), ["--log-driver", "journald"]),
        ):
            with self.subTest(configured=configured, previous_path=previous_path):
                self.log.unlink(missing_ok=True)
                self.write_config({"logging": {"container_driver": configured}})
                result = self.cli("update", answer="y\n", FAKE_IMAGE="old-image",
                                  FAKE_LOG_DRIVER="k8s-file", FAKE_LOG_PATH=previous_path)
                self.assertEqual(result.returncode, 0, result.stderr)
                create = next(call for call in self.podman_calls() if call[0] == "create")
                self.assertEqual(create[create.index("--log-driver"):create.index("--volume")], expected)

    def test_failed_update_keeps_existing_container(self):
        for failure, calls in (("pull", ["pull"]), ("create", ["pull", "create"]),
                               ("cp", ["pull", "create", "cp", "rm"]),
                               ("start", ["pull", "create", "cp", "cp", "stop", "rename", "rename", "start"])):
            with self.subTest(failure=failure):
                self.log.unlink(missing_ok=True)
                result = self.cli("update", answer="y\n", FAKE_IMAGE="old-image", FAKE_FAILURE=failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.update_actions(), calls)

    def test_restore_defaults_to_no(self):
        (self.directory / "file").write_text("test data")
        for command in ("restore", "restore-settings"):
            for answer in ("n\n", "\n", "", "yes\n"):
                with self.subTest(command=command, answer=answer):
                    result = self.cli(command, "file", answer=answer)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Continue? [y/N]", result.stderr)
                    self.assertFalse(self.log.exists())

    def test_confirmed_restore_streams_the_file(self):
        (self.directory / "source with spaces").write_text("test data\n")
        for command in ("restore", "restore-settings"):
            with self.subTest(command=command):
                self.log.unlink(missing_ok=True)
                result = self.cli(command, "source with spaces", answer="Y\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "test data\n")
                self.assertEqual(self.podman_actions(), [command])

    def test_import_requires_a_file_and_streams_it_without_confirmation(self):
        path = self.directory / "subscriptions list.opml"
        result = self.cli("import", path.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Input file not found", result.stderr)
        self.assertFalse(self.log.exists())

        path.write_text("<opml/>\n")
        result = self.cli("import", path.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, path.read_text())
        self.assertEqual(self.podman_actions(), ["import"])

    def test_backups_are_private_and_not_overwritten(self):
        target = self.directory / "data.sqlite"
        result = self.cli("backup", target.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(), "snapshot\n")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        target.write_text("keep this")
        self.assertNotEqual(self.cli("backup", target.name).returncode, 0)
        self.assertEqual(target.read_text(), "keep this")

    def test_journal_gets_one_safe_outcome_per_operation(self):
        target = self.directory / "private path.sqlite"
        backup = self.cli("backup", target.name)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        self.assertEqual(backup.stdout, f"Saved {target.name}\n")
        self.assertEqual(backup.stderr, "")
        self.assertEqual(target.read_text(), "snapshot\n")
        self.assertEqual(self.cli("test", "restart", FAKE_FAILURE="restart").returncode, 125)
        self.assertEqual(self.cli("test", "destroy").returncode, 1)

        records = [json.loads(line) for line in self.journal.read_text().splitlines()]
        expected = [("backup.completed", "production", "info", "0"),
                    ("restart.failed", "test", "err", "125"),
                    ("destroy.cancelled", "test", "notice", "1")]
        self.assertEqual(len(records), len(expected))
        for (args, message), (event, scope, priority, exit_code) in zip(records, expected):
            self.assertEqual(args, ["--identifier=freshrss-cli", f"--priority={priority}"])
            fields = dict(part.split("=", 1) for part in message.split())
            self.assertGreaterEqual(int(fields.pop("duration_ms")), 0)
            self.assertEqual(fields, dict(event=event, source="cli", instance=scope, exit_code=exit_code))

    def test_journal_failure_falls_back_to_stderr_without_failing_the_command(self):
        result = self.cli("fetch", FAKE_JOURNAL_FAILURE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertRegex(result.stderr, r"^event=refresh\.completed source=cli instance=production duration_ms=\d+ exit_code=0\n$")
        self.assertFalse(self.journal.exists())

    def test_failed_or_empty_backup_is_not_published(self):
        for mode in ("empty", "failure"):
            with self.subTest(mode=mode):
                result = self.cli("backup", "new.sqlite", FAKE_BACKUP=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.directory / "new.sqlite").exists())
                self.assertEqual(list(self.directory.glob(".freshrss-*")), [])
