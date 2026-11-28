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
    sys.exit(0 if args[-1] in os.environ.get('FAKE_PENDING_UPDATE', '').split(',') else 1)
if args[:2] == ['image', 'inspect']:
    print('new-image')
if args[:2] == ['container', 'inspect']:
    if args[3] == '{{{{.Image}}}}':
        print(os.environ.get('FAKE_IMAGE', 'new-image'))
    elif args[3] == '{{{{json .HostConfig.PortBindings}}}}':
        port = os.environ.get('FAKE_PORT', '8080')
        binding = dict(HostIp='127.0.0.1', HostPort=port)
        print(json.dumps({{'80/tcp': [binding]}}))
    elif args[3] == '{{{{json .Config.Env}}}}':
        print(json.dumps(['CRON_MIN=' + os.environ.get('FAKE_REFRESH', '0,20,40')]))
    else:
        print(os.environ.get('FAKE_STATE', 'running'))
if args[0] == 'create':
    print('new-container-id')
if args[-1] == 'restore':
    assert '--interactive' in args
    sys.stdout.buffer.write(sys.stdin.buffer.read())
elif args[-1] == 'status':
    print('Latest feed update (reader): 2026-01-01 12:00:00 UTC')
elif args[-1] == 'backup':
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
        self.env = {**os.environ, "PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"}
        self.log = self.directory / "podman.log"
        self.journal = self.directory / "journal.log"

    def cli(self, *args, answer="", **env):
        return subprocess.run([CLI, *args], cwd=self.directory,
                              env={**self.env, **env}, input=answer, capture_output=True, text=True)

    def podman_calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def podman_actions(self):
        return [args[-1] if args[0] == "exec" else args[0] for args in self.podman_calls()]

    def test_help_and_invalid_arguments_do_not_need_podman(self):
        help_text = self.cli("--help").stdout
        for command in ("backup", "restart", "cleanup"):
            self.assertIn(command, help_text)
        for removed in ("test", "init-config", "import", "export", "backup-settings", "restore-settings"):
            self.assertEqual(self.cli(removed).returncode, 2)
        self.assertIn("FILE", self.cli("restore", "--help").stdout)
        self.assertIn("--port PORT", self.cli("start", "--help").stdout)
        self.assertEqual(self.cli("restore").returncode, 2)
        for command in ("stop", "restart"):
            self.assertEqual(self.cli(command, "--port", "9000").returncode, 2)
        for port in ("0", "65536", "abc"):
            with self.subTest(port=port):
                result = self.cli("start", "--port", port)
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

    def test_start_creates_only_when_missing(self):
        for exists, calls in (("0", ["container", "container", "container", "start"]),
                              ("1", ["container", "create", "cp", "cp", "start"]), ("125", ["container"])):
            with self.subTest(exists=exists):
                self.log.unlink(missing_ok=True)
                result = self.cli("start", FAKE_EXISTS=exists)
                self.assertEqual(result.returncode == 0, exists != "125")
                self.assertEqual(self.podman_actions(), calls)

    def test_start_creates_one_loopback_container_with_persistent_volumes(self):
        for args, port, schedule in (((), "8080", "0,20,40"),
                                     (("--port", "9001", "--refresh", "off"), "9001", "")):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                result = self.cli("start", *args, FAKE_EXISTS="1")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"http://127.0.0.1:{port}", result.stdout)
                create = next(call for call in self.podman_calls() if call[0] == "create")
                self.assertEqual(create[create.index("--name") + 1], "freshrss")
                self.assertEqual(create[create.index("--publish") + 1], f"127.0.0.1:{port}:80")
                self.assertEqual(create[create.index("--env") + 1], f"CRON_MIN={schedule}")
                self.assertIn("freshrss_data:/var/www/FreshRSS/data", create)
                self.assertIn("freshrss_extensions:/var/www/FreshRSS/extensions", create)
                self.assertNotIn("--log-driver", create)
                self.assertNotIn("--log-opt", create)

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
        result = self.cli("start", "--port", "9001", FAKE_EXISTS="1", FAKE_FAILURE="start")
        self.assertEqual(result.returncode, 125)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.podman_calls()[-2:], [
            ["start", "new-container-id"], ["rm", "--ignore", "new-container-id"],
        ])

    def test_start_reuses_existing_port_and_refuses_a_different_one(self):
        result = self.cli("start", "--port", "9002", FAKE_PORT="9001")
        self.assertEqual(result.returncode, 1)
        self.assertIn("configured for port 9001, not 9002", result.stderr)
        self.assertIn("requires replacing the container", result.stderr)
        self.assertEqual(set(self.podman_actions()), {"container"})

        result = self.cli("start", FAKE_PORT="9001")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("http://127.0.0.1:9001", result.stdout)
        self.assertEqual(self.podman_calls()[-1], ["start", "freshrss"])
        self.assertNotIn("create", self.podman_actions())

    def test_status_shows_existing_settings_and_only_reads_feed_data_while_running(self):
        result = self.cli("status", FAKE_EXISTS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "FreshRSS: not created\n")

        for state, refresh, schedule in (("exited", "", "off"), ("running", "4,24,44", "4,24,44")):
            with self.subTest(state=state):
                self.log.unlink()
                result = self.cli("status", FAKE_STATE=state, FAKE_PORT="9001", FAKE_REFRESH=refresh)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"FreshRSS: {state}\n", result.stdout)
                self.assertIn("Local URL: http://127.0.0.1:9001\n", result.stdout)
                self.assertIn(f"Refresh minutes: {schedule}\n", result.stdout)
                if state == "running":
                    self.assertIn("Latest feed update (reader): 2026-01-01 12:00:00 UTC", result.stdout)
                    self.assertIn("status", self.podman_actions())
                else:
                    self.assertIn("Latest feed update: unavailable", result.stdout)
                    self.assertNotIn("status", self.podman_actions())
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
                self.assertNotIn("--log-driver", create)
                self.assertNotIn("--log-opt", create)
                if state == "running":
                    self.assertIn("http://127.0.0.1:9000", result.stdout)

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
        for answer in ("n\n", "\n", "", "yes\n"):
            with self.subTest(answer=answer):
                result = self.cli("restore", "file", answer=answer)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Continue? [y/N]", result.stderr)
                self.assertFalse(self.log.exists())

    def test_confirmed_restore_streams_the_file(self):
        (self.directory / "source with spaces").write_text("test data\n")
        result = self.cli("restore", "source with spaces", answer="Y\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "test data\n")
        self.assertEqual(self.podman_actions(), ["restore"])

    def test_backup_defaults_to_a_timestamped_file_in_the_current_directory(self):
        result = self.cli("backup")
        self.assertEqual(result.returncode, 0, result.stderr)
        (snapshot,) = self.directory.glob("*.sqlite")
        self.assertRegex(snapshot.name, r"^freshrss-\d{8}T\d{6}Z\.sqlite$")
        self.assertEqual(snapshot.read_text(), "snapshot\n")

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
        self.assertEqual(self.cli("restart", FAKE_FAILURE="restart").returncode, 125)
        self.assertEqual(self.cli("restore", target.name).returncode, 1)

        records = [json.loads(line) for line in self.journal.read_text().splitlines()]
        expected = [("backup.completed", "info", "0"),
                    ("restart.failed", "err", "125"),
                    ("restore.cancelled", "notice", "1")]
        self.assertEqual(len(records), len(expected))
        for (args, message), (event, priority, exit_code) in zip(records, expected):
            self.assertEqual(args, ["--identifier=freshrss-cli", f"--priority={priority}"])
            fields = dict(part.split("=", 1) for part in message.split())
            self.assertGreaterEqual(int(fields.pop("duration_ms")), 0)
            self.assertEqual(fields, dict(event=event, service="freshrss", source="cli", exit_code=exit_code))

    def test_journal_failure_falls_back_to_stderr_without_failing_the_command(self):
        result = self.cli("fetch", FAKE_JOURNAL_FAILURE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertRegex(result.stderr,
                         r"^event=refresh\.completed service=freshrss source=cli duration_ms=\d+ exit_code=0\n$")
        self.assertFalse(self.journal.exists())

    def test_failed_or_empty_backup_is_not_published(self):
        for mode in ("empty", "failure"):
            with self.subTest(mode=mode):
                result = self.cli("backup", "new.sqlite", FAKE_BACKUP=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.directory / "new.sqlite").exists())
                self.assertEqual(list(self.directory.glob(".freshrss-*")), [])
