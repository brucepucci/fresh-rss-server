"""Exercise the host CLI without access to a real container."""

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


CLI = Path(sys.executable).with_name("freshrss")
FAKE_PODMAN = f"""#!{sys.executable}
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with Path('podman.log').open('a') as log:
    print(args[-1] if args[0] == 'exec' else args[0], file=log)
if args[0] == os.environ.get('FAKE_FAILURE'):
    sys.exit(125)
if args[:2] == ['container', 'exists']:
    if args[-1] == 'freshrss':
        sys.exit(int(os.environ.get('FAKE_EXISTS', '0')))
    sys.exit(0 if args[-1] == os.environ.get('FAKE_PENDING_UPDATE') else 1)
if args[:2] == ['image', 'inspect']:
    print('new-image')
if args[:2] == ['container', 'inspect']:
    if args[3] == '{{{{.Image}}}}':
        print(os.environ.get('FAKE_IMAGE', 'new-image'))
    else:
        print(os.environ.get('FAKE_STATE', 'running'))
if args[-1] in ('import', 'restore', 'restore-settings'):
    assert '--interactive' in args
    sys.stdout.buffer.write(sys.stdin.buffer.read())
elif args[-1] == 'status':
    print('Last feed update (test): 2026-01-01 12:00:00 UTC')
elif args[-1] == 'backup':
    mode = os.environ.get('FAKE_BACKUP', 'success')
    if mode != 'empty':
        print('snapshot')
    if mode == 'failure':
        sys.exit(1)
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        fake = self.directory / "podman"
        fake.write_text(FAKE_PODMAN)
        fake.chmod(0o700)
        self.env = {**os.environ, "PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}"}
        self.log = self.directory / "podman.log"

    def cli(self, *args, answer="", **env):
        return subprocess.run([CLI, *args], cwd=self.directory,
                              env={**self.env, **env}, input=answer, capture_output=True, text=True)

    def test_help_and_invalid_arguments_do_not_need_podman(self):
        self.assertIn("backup-settings", self.cli("--help").stdout)
        self.assertIn("FILE", self.cli("restore", "--help").stdout)
        self.assertEqual(self.cli("restore").returncode, 2)
        self.assertFalse(self.log.exists())

    def test_start_creates_only_when_missing(self):
        for exists, calls in (("0", "container\nstart\n"), ("1", "container\nrun\n"),
                              ("125", "container\n")):
            with self.subTest(exists=exists):
                self.log.unlink(missing_ok=True)
                result = self.cli("start", FAKE_EXISTS=exists)
                self.assertEqual(result.returncode == 0, exists != "125")
                self.assertEqual(self.log.read_text(), calls)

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
                self.assertEqual(self.log.read_text().splitlines(), calls)

    def test_stop_and_fetch_dispatch(self):
        for command, call in (("stop", "stop"), ("fetch", "app/actualize_script.php")):
            with self.subTest(command=command):
                self.log.unlink(missing_ok=True)
                result = self.cli(command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.log.read_text().splitlines(), [call])

    def update_actions(self):
        checks = {"container", "image"}
        return [call for call in self.log.read_text().splitlines() if call not in checks]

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

    def test_update_preserves_running_or_stopped_state(self):
        for state, calls in (("running", ["create", "stop", "rename", "rename", "start", "rm"]),
                             ("exited", ["create", "rename", "rename", "rm"])):
            with self.subTest(state=state):
                self.log.unlink(missing_ok=True)
                result = self.cli("update", answer="y\n", FAKE_IMAGE="old-image", FAKE_STATE=state)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.update_actions(), ["pull", *calls])

    def test_failed_update_keeps_existing_container(self):
        for failure, calls in (("pull", ["pull"]), ("create", ["pull", "create"]),
                               ("start", ["pull", "create", "stop", "rename", "rename", "start"])):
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
                self.assertEqual(self.log.read_text(), f"{command}\n")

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
        self.assertEqual(self.log.read_text(), "import\n")

    def test_backups_are_private_and_not_overwritten(self):
        target = self.directory / "data.sqlite"
        result = self.cli("backup", target.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(), "snapshot\n")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        target.write_text("keep this")
        self.assertNotEqual(self.cli("backup", target.name).returncode, 0)
        self.assertEqual(target.read_text(), "keep this")

    def test_failed_or_empty_backup_is_not_published(self):
        for mode in ("empty", "failure"):
            with self.subTest(mode=mode):
                result = self.cli("backup", "new.sqlite", FAKE_BACKUP=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.directory / "new.sqlite").exists())
                self.assertEqual(list(self.directory.glob(".freshrss-*")), [])
