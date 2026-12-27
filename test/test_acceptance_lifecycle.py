"""Exercise log and process ownership across real acceptance subprocess exits."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from test.acceptance_fixtures import AcceptanceFixture, CHECKOUT, fixture_sources


_LOCK_HOLDER = """from pathlib import Path
import os, signal, sqlite3, sys, time
if os.name != 'nt':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
shared = Path(sys.argv[1])
db = sqlite3.connect(shared / 'child.sqlite')
db.execute('CREATE TABLE IF NOT EXISTS held (value INTEGER)')
db.execute('BEGIN EXCLUSIVE')
(shared / 'ready').touch()
deadline = time.monotonic() + 20
while not (shared / 'release').exists() and time.monotonic() < deadline:
    time.sleep(0.02)
db.close()
"""


def _child_fixture(*, wait=False):
    body = f"""import os, pathlib, subprocess, sys, time, unittest
children = []
shared = pathlib.Path(os.environ['ATT_ACCEPTANCE_CHILD_FIXTURE'])
class Fixture(unittest.TestCase):
    def test_body(self):
        child = subprocess.Popen([sys.executable, '-c', {_LOCK_HOLDER!r}, str(shared)])
        children.append(child)
        deadline = time.monotonic() + 10
        while not (shared / 'ready').exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((shared / 'ready').exists(), 'The subprocess did not acquire the database lock.')
"""
    if wait:
        body += "        child.wait(timeout=20)\n"
    return body


@contextmanager
def child_workspace():
    with tempfile.TemporaryDirectory(prefix="att-child-lease-") as name:
        shared = Path(name)
        try:
            yield shared
        finally:
            (shared / "release").touch()
            with closing(sqlite3.connect(shared / "child.sqlite", timeout=5)) as connection:
                connection.execute("BEGIN EXCLUSIVE")


def _wait_for_file(path, timeout=10):
    deadline = time.monotonic() + timeout
    while not path.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    return path.is_file()


class AcceptanceLifecycleTests(AcceptanceFixture, unittest.TestCase):
    def test_worker_shutdown_appends_output_and_counts_resource_warnings(self):
        code, report = self.run_fixture("""import atexit, unittest, warnings
def shutdown():
    print('SHUTDOWN_OUTPUT_' + 'x' * 300, flush=True)
    warnings.warn('Shutdown resource warning', ResourceWarning)
class Fixture(unittest.TestCase):
    def test_body(self):
        print('TEST_BODY_OUTPUT', flush=True)
        atexit.register(shutdown)
""", "--quiet")
        self.assertEqual(code, 1, self.fixture_diagnostics(report))
        self.assertTrue(report["successful"])
        self.assertEqual(report["leaks"]["ResourceWarning:"], 1)
        self.assertLess(self.last_log.index("TEST_BODY_OUTPUT"), self.last_log.index("SHUTDOWN_OUTPUT_"))
        self.assertIn("ResourceWarning: Shutdown resource warning", self.last_log)

    def test_successful_case_cannot_leave_a_subprocess_holding_a_database_lock(self):
        with child_workspace() as shared:
            code, report = self.run_fixture(_child_fixture(), "--quiet",
                                            environment={"ATT_ACCEPTANCE_CHILD_FIXTURE": str(shared)})
            self.assertEqual(code, 2, self.fixture_diagnostics(report))
            self.assertTrue(report["successful"])
            self.assertTrue(report["processes"][-1]["descendants_terminated"], self.fixture_diagnostics(report))
            self.assertIn("left subprocesses running", report["runner_issues"][0])
            with closing(sqlite3.connect(shared / "child.sqlite", timeout=0)) as connection:
                connection.execute("BEGIN EXCLUSIVE")

    def test_interrupting_supervisor_releases_descendant_database_lock(self):
        if os.name != "nt":
            self._interrupted_run(force=False)
        self._interrupted_run(force=True)

    def test_interrupting_outer_supervisor_releases_a_nested_acceptance_run(self):
        self._interrupted_run(force=os.name == "nt", nested=True)

    def _interrupted_run(self, *, force, nested=False):
        with child_workspace() as shared, tempfile.TemporaryDirectory(prefix="att-interrupt-") as name:
            directory = Path(name)
            root, output = directory / "source", directory / "evidence"
            body = _child_fixture(wait=True)
            if nested:
                inner_root, inner_output = directory / "inner", directory / "inner-evidence"
                fixture_sources(inner_root, body)
                body = f"""import subprocess, sys, unittest
class Fixture(unittest.TestCase):
    def test_body(self):
        subprocess.run([sys.executable, '-m', 'scripts.acceptance', '--quiet',
                        '--root', {str(inner_root)!r}, '--output', {str(inner_output)!r}],
                       cwd={str(CHECKOUT)!r}, check=True)
"""
            fixture_sources(root, body)
            supervisor = subprocess.Popen(
                [sys.executable, "-m", "scripts.acceptance", "--root", str(root), "--output", str(output), "--quiet"],
                cwd=CHECKOUT, env={**os.environ, "ATT_ACCEPTANCE_CHILD_FIXTURE": str(shared)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                self.assertTrue(_wait_for_file(shared / "ready"))
                if force:
                    # Close the process ownership handles at the OS boundary.
                    supervisor.kill()
                else:
                    supervisor.send_signal(signal.SIGINT)
                stdout, stderr = supervisor.communicate(timeout=15)
                self.assertNotEqual(supervisor.returncode, 0, (stdout, stderr))
                if not force:
                    self.assertEqual(supervisor.returncode, 130, (stdout, stderr))
                    report = json.loads((output / "result.json").read_text(encoding="utf-8"))
                    self.assertEqual(report["status"], "interrupted")
                # A dying job can release its handles just after the supervisor exits.
                with closing(sqlite3.connect(shared / "child.sqlite", timeout=2)) as connection:
                    connection.execute("BEGIN EXCLUSIVE")
            finally:
                if supervisor.poll() is None:
                    (shared / "release").touch()
                    supervisor.kill()
                    supervisor.communicate(timeout=5)

    def test_concurrent_claim_of_one_output_preserves_the_winners_report(self):
        delayed_claim = """import sys, time
from pathlib import Path
from scripts.acceptance.__main__ import main

control = Path(sys.argv.pop(1))
previous = Path.iterdir
def delayed(path):
    entries = list(previous(path))
    if path == (control / 'evidence').resolve():
        (control / 'checked').touch()
        deadline = time.monotonic() + 12
        while not (control / 'proceed').exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (control / 'proceed').exists()
    return iter(entries)
Path.iterdir = delayed
main()
"""
        with tempfile.TemporaryDirectory(prefix="att-output-claim-") as name:
            directory = Path(name).resolve()
            root, output = directory / "source", directory / "evidence"
            fixture_sources(root, "import unittest\nclass Fixture(unittest.TestCase):\n    def test_body(self): pass\n")
            arguments = ["--root", str(root), "--output", str(output), "--quiet"]
            contender = subprocess.Popen([sys.executable, "-c", delayed_claim, str(directory), *arguments],
                                          cwd=CHECKOUT, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertTrue(_wait_for_file(directory / "checked"))
                owner = subprocess.run([sys.executable, "-m", "scripts.acceptance", *arguments], cwd=CHECKOUT,
                                       capture_output=True, timeout=10)
                self.assertEqual(owner.returncode, 0, owner.stderr)
                result, log = output / "result.json", output / "unittest.log"
                before = result.read_bytes(), log.read_bytes()
                (directory / "proceed").touch()
                _, stderr = contender.communicate(timeout=5)
                self.assertEqual(contender.returncode, 2, stderr)
                self.assertIn(b"Use a fresh output directory", stderr)
                self.assertEqual((result.read_bytes(), log.read_bytes()), before)
            finally:
                if contender.poll() is None:
                    contender.kill()
                    contender.communicate(timeout=5)
