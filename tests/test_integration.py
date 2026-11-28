"""Opt-in end-to-end tests against an isolated FreshRSS Podman container."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4
from xml.etree import ElementTree

from freshrss_server.cli import IMAGE


ACCOUNT = "integrationtest"
CLI = Path(sys.executable).with_name("freshrss")


def run(*args, stdin=None, env=None, check=True):
    result = subprocess.run(args, input=stdin, env=env, capture_output=True, text=True, timeout=45)
    if check and result.returncode != 0:
        command = f"{Path(args[0]).name} {args[1]}"
        raise AssertionError(f"{command} exited with {result.returncode}:\n{result.stdout}{result.stderr}")
    return result


@unittest.skipUnless(os.environ.get("FRESHRSS_INTEGRATION") == "1", "set FRESHRSS_INTEGRATION=1 to run Podman tests")
class FreshRssIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.podman = shutil.which("podman")
        if cls.podman is None:
            raise RuntimeError("Podman is required for FreshRSS integration tests.")
        if run(cls.podman, "image", "exists", IMAGE, check=False).returncode != 0:
            raise RuntimeError(f"Pull the test image first: podman pull {IMAGE}")

        directory = tempfile.TemporaryDirectory(prefix="freshrss-integration-")
        cls.addClassCleanup(directory.cleanup)
        cls.directory = Path(directory.name)
        cls.container = f"freshrss-test-{uuid4().hex[:12]}"
        data = f"{cls.container}-data"
        extensions = f"{cls.container}-extensions"
        for volume in (data, extensions):
            run(cls.podman, "volume", "create", volume)
            cls.addClassCleanup(run, cls.podman, "volume", "rm", volume)
        cls.addClassCleanup(run, cls.podman, "rm", "--force", "--ignore", cls.container)
        run(
            cls.podman, "run", "--detach", "--pull=never", "--network=none", "--name", cls.container,
            "--volume", f"{data}:/var/www/FreshRSS/data",
            "--volume", f"{extensions}:/var/www/FreshRSS/extensions",
            "--env", f"FRESHRSS_INSTALL=--default-user {ACCOUNT} --db-type sqlite --base-url http://localhost",
            "--env", f"FRESHRSS_USER=--user {ACCOUNT} --password TestOnlyPassword --language en",
            IMAGE,
        )

        # Apache starts after the image's setup commands finish. Check it from
        # inside the container so no host port or external network is needed.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            ready = run(cls.podman, "exec", cls.container, "php", "-r",
                        'exit(@fsockopen("127.0.0.1", 80, timeout: 1) === false ? 1 : 0);', check=False)
            if ready.returncode == 0:
                break
            time.sleep(0.2)
        else:
            logs = run(cls.podman, "logs", "--tail", "30", cls.container, check=False)
            raise AssertionError(f"Disposable FreshRSS did not start:\n{logs.stdout}{logs.stderr}")

        # Keep the real installed CLI, but route its Podman exec calls only to
        # the disposable container. Reject every other Podman call in this PATH.
        shim = cls.directory / "podman"
        shim.write_text(f"""#!{sys.executable}
import os
import sys

args = sys.argv[1:]
interactive = ['--interactive'] if args[1:2] == ['--interactive'] else []
prefix = ['exec', *interactive, '--user', 'www-data', '--workdir', '/var/www/FreshRSS']
if args[:len(prefix) + 1] != [*prefix, 'freshrss']:
    sys.exit('Integration shim refused a Podman command outside the test container.')
args[len(prefix)] = {cls.container!r}
os.execv({cls.podman!r}, [{cls.podman!r}, *args])
""")
        shim.chmod(0o700)
        cls.env = {**os.environ, "PATH": f"{cls.directory}{os.pathsep}{os.environ['PATH']}"}

    def cli(self, *args, stdin=None, check=True):
        return run(CLI, *args, stdin=stdin, env=self.env, check=check)

    def import_feed(self, name):
        url = f"https://example.invalid/{name}.xml"
        path = self.directory / f"{name}.opml"
        path.write_text(f"""<?xml version="1.0"?>
<opml version="2.0"><head><title>Integration fixtures</title></head><body>
<outline text="Test feeds"><outline text="{name}" type="rss" xmlUrl="{url}" /></outline>
</body></opml>
""")
        self.cli("import", path)
        return url

    def snapshot_urls(self, path):
        self.cli("backup", path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as snapshot:
            self.assertEqual(snapshot.execute("PRAGMA quick_check").fetchone(), ("ok",))
            return {url for (url,) in snapshot.execute("SELECT url FROM feed")}

    def test_database_restore_and_opml_round_trip(self):
        original_feed = self.import_feed("before")
        before = self.directory / "feed backup.sqlite"
        original_urls = self.snapshot_urls(before)
        self.assertIn(original_feed, original_urls)

        added_feed = self.import_feed("after")
        changed_urls = self.snapshot_urls(self.directory / "changed.sqlite")
        self.assertEqual(changed_urls, original_urls | {added_feed})

        corrupt = self.directory / "corrupt.sqlite"
        corrupt.write_bytes(b"not a SQLite database")
        unrelated = self.directory / "unrelated.sqlite"
        with closing(sqlite3.connect(unrelated)) as database:
            database.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        for invalid in (corrupt, unrelated):
            with self.subTest(backup=invalid.name):
                result = self.cli("restore", invalid, stdin="y\n", check=False)
                self.assertNotEqual(result.returncode, 0)
                rejected_urls = self.snapshot_urls(self.directory / f"after-{invalid.name}")
                self.assertEqual(rejected_urls, changed_urls)

        self.cli("restore", before, stdin="y\n")
        self.assertEqual(self.snapshot_urls(self.directory / "restored.sqlite"), original_urls)
        exported = self.directory / "restored.opml"
        self.cli("export", exported)
        document = ElementTree.parse(exported)
        category = document.find("./body/outline[@text='Test feeds']")
        self.assertIsNotNone(category)
        self.assertEqual({feed.get("xmlUrl") for feed in category.findall("outline")}, {original_feed})

    def snapshot_settings(self, path):
        self.cli("backup-settings", path)
        return json.loads(path.read_text())

    def test_settings_restore_checks_account_and_round_trips(self):
        before = self.directory / "account settings.json"
        original = self.snapshot_settings(before)
        self.assertEqual(original["user"], ACCOUNT)
        self.assertEqual(original["settings"]["language"], "en")
        run(self.podman, "exec", "--user", "www-data", self.container,
            "php", "cli/update-user.php", "--user", ACCOUNT, "--language", "fr")
        changed = self.snapshot_settings(self.directory / "changed-settings.json")
        self.assertEqual(changed["settings"]["language"], "fr")

        wrong_account = self.directory / "wrong-account.json"
        wrong_account.write_text(json.dumps({**original, "user": "anotheraccount"}))
        result = self.cli("restore-settings", wrong_account, stdin="y\n", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Not a settings backup for account", result.stderr)
        self.assertEqual(self.snapshot_settings(self.directory / "after-rejection.json"), changed)

        self.cli("restore-settings", before, stdin="y\n")
        self.assertEqual(self.snapshot_settings(self.directory / "restored-settings.json"), original)
