"""Exercise the supervised CLI with independent unittest processes."""

from importlib.util import find_spec
import json
import unittest

from test.acceptance_fixtures import AcceptanceFixture


PASSING_TEST = """import unittest
class Fixture(unittest.TestCase):
    def test_body(self):
        pass
"""


class AcceptanceParallelTests(AcceptanceFixture, unittest.TestCase):
    def test_parallel_workers_keep_module_fixtures_and_working_directories_independent(self):
        fixture = """import os, pathlib, tempfile, time, unittest
from contextlib import chdir

events = []
owner = pathlib.Path(__file__).stem
shared = pathlib.Path(__file__).resolve().parents[2]

def setUpModule():
    events.append('module')

def tearDownModule():
    assert events == ['module', 'class', 'first', 'second']

class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        events.append('class')

    def test_a_first(self):
        events.append('first')
        with tempfile.TemporaryDirectory() as temporary, chdir(temporary):
            pathlib.Path('local.txt').write_text(owner, encoding='utf-8')
            if os.getenv('ATT_ACCEPTANCE_FIXTURE_BARRIER'):
                marker = shared / owner
                staged = marker.with_suffix('.tmp')
                staged.write_text(temporary, encoding='utf-8')
                staged.replace(marker)
                peer = shared / ('test_fixture' if owner == 'test_peer' else 'test_peer')
                deadline = time.monotonic() + 10
                while not peer.is_file() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(peer.is_file(), 'The other module did not execute concurrently.')
                peer_directory = pathlib.Path(peer.read_text(encoding='utf-8'))
                self.assertNotEqual(pathlib.Path(temporary).parent, peer_directory.parent)
            self.assertEqual(pathlib.Path('local.txt').read_text(encoding='utf-8'), owner)
            print('Ran ' + owner)

    def test_b_second(self):
        events.append('second')
        self.assertFalse(pathlib.Path('local.txt').exists())
"""
        files = {"test/test_peer.py": fixture}
        code, serial = self.run_fixture(fixture, "--workers", "1", files=files)
        self.assert_fixture_succeeded(code, serial)
        code, parallel = self.run_fixture(fixture, "--workers", "3", "--all-output", files=files,
                                          environment={"ATT_ACCEPTANCE_FIXTURE_BARRIER": "1"})
        self.assert_fixture_succeeded(code, parallel)
        self.assertEqual(serial["workers_used"], 1)
        self.assertEqual(parallel["workers_used"], 2)
        self.assertEqual(serial["expected_selectors"], parallel["expected_selectors"])
        self.assertEqual(serial["environment"]["source_digest"], parallel["environment"]["source_digest"])
        self.assertEqual([(case["selector"], case["status"]) for case in serial["cases"]],
                         [(case["selector"], case["status"]) for case in parallel["cases"]])
        self.assertEqual([process["planned_tests"] for process in parallel["processes"]], [4, 2, 2])
        for marker in ("Ran test_fixture", "Ran test_peer"):
            self.assertEqual(self.last_log.count(marker), 1)
            self.assertEqual(self.last_process.stderr.count(marker), 1)

    def test_clean_process_exit_cannot_replace_a_discovery_or_execution_report(self):
        bodies = {
            "discovery": "import os\nos._exit(0)\n",
            "workers/1": """import os, unittest
class Fixture(unittest.TestCase):
    def test_body(self):
        print('CRASH_BOUNDARY', flush=True)
        os._exit(0)
""",
        }
        for part, body in bodies.items():
            with self.subTest(part=part):
                code, report = self.run_fixture(body, "--workers", "1", "--quiet")
                self.assertEqual(code, 2, self.fixture_diagnostics(report))
                self.assertFalse(report["passed"])
                self.assertEqual(report["status"], "runner_error")
                failed = report["processes"][-1]
                self.assertEqual((failed["part"], failed["status"], failed["exit_code"]), (part, "incomplete", 0))
                if part == "workers/1":
                    self.assertIn("CRASH_BOUNDARY", self.last_log)
                    self.assertEqual(failed["missing_selectors"], report["expected_selectors"])
                self.assertFalse(json.loads(self.last_process.stdout)["passed"])

    def test_module_import_error_is_reported_by_discovery(self):
        code, report = self.run_fixture("raise RuntimeError('PRIVATE_CLI_PROBE')\n", "--workers", "3")
        self.assertEqual(code, 2)
        self.assertEqual(report["workers_used"], 0)
        self.assertIn("RuntimeError: PRIVATE_CLI_PROBE", self.last_log)
        self.assertIn("RuntimeError: PRIVATE_CLI_PROBE", self.last_process.stderr)

    def test_interpreter_warning_options_apply_to_discovery_and_execution(self):
        warning = "warnings.warn('Strict import or test warning', DeprecationWarning)"
        for phase, body in (("discovery", f"import warnings\n{warning}\n" + PASSING_TEST),
                            ("workers/1", PASSING_TEST.replace("pass", f"import warnings\n        {warning}"))):
            with self.subTest(phase=phase):
                code, report = self.run_fixture(body, "--workers", "1", "--quiet",
                                                python_options=("-W", "error::DeprecationWarning"))
                self.assertNotEqual(code, 0, self.fixture_diagnostics(report))
                self.assertFalse(report["passed"])
                self.assertEqual(report["processes"][-1]["part"], phase)
                self.assertIn("-Werror::DeprecationWarning", report["environment"]["python_options"])
                self.assertIn("DeprecationWarning: Strict import or test warning", self.last_log)

    def test_case_named_test_case_uses_its_own_outcome(self):
        code, report = self.run_fixture(PASSING_TEST.replace("test_body", "test_case"))
        self.assert_fixture_succeeded(code, report)
        self.assertEqual(report["tests"], 1)
        self.assertEqual(report["cases"][0]["selector"], "test.test_fixture.Fixture.test_case")
        self.assertEqual(report["cases"][0]["status"], "passed")

    def test_a_failed_worker_does_not_discard_a_completed_partition(self):
        crashing = PASSING_TEST.replace("        pass", "        import os\n        os._exit(17)")
        code, report = self.run_fixture(crashing, "--workers", "2", files={"test/test_peer.py": PASSING_TEST})
        self.assertEqual(code, 2)
        self.assertEqual(report["processes"][1]["exit_code"], 17)
        self.assertEqual(report["processes"][2]["status"], "completed")
        self.assertEqual([case["selector"] for case in report["cases"]], ["test.test_peer.Fixture.test_body"])
        self.assertFalse(report["selectors_match"])

    def test_worker_checks_its_loaded_suite_before_running_test_bodies(self):
        body = """import pathlib, unittest
marker = pathlib.Path(__file__).resolve().parents[2] / 'discovered'
class Fixture(unittest.TestCase):
    def test_discovered(self): print('BODY_EXECUTED')
    def test_reloaded(self): print('BODY_EXECUTED')
def load_tests(loader, tests, pattern):
    name = 'test_reloaded' if marker.exists() else 'test_discovered'
    marker.touch()
    return unittest.TestSuite([Fixture(name)])
"""
        code, report = self.run_fixture(body, "--workers", "1")
        self.assertEqual(code, 2)
        self.assertEqual(report["tests"], 0)
        self.assertIn("The assigned suite changed after discovery", self.last_log)
        self.assertNotIn("BODY_EXECUTED", self.last_log)

    def test_package_load_tests_preserves_custom_suite_and_order(self):
        package = """import unittest
class OrderedSuite(unittest.TestSuite):
    def run(self, result, debug=False):
        print('PACKAGE_SUITE_RUN')
        return super().run(result, debug)
def load_tests(loader, standard_tests, pattern):
    return OrderedSuite(reversed(list(loader.discover(__path__[0], pattern=pattern))))
"""
        code, report = self.run_fixture(PASSING_TEST, "--workers", "2", files={
            "test/group/__init__.py": package,
            "test/group/test_first.py": PASSING_TEST,
            "test/group/test_second.py": PASSING_TEST,
        })
        self.assert_fixture_succeeded(code, report)
        selectors = report["expected_selectors"]
        self.assertEqual(selectors[:2], ["test.group.test_second.Fixture.test_body",
                                         "test.group.test_first.Fixture.test_body"])
        self.assertEqual([case["selector"] for case in report["cases"]], selectors)
        self.assertEqual(self.last_log.count("PACKAGE_SUITE_RUN"), 1)
        self.assertEqual(report["workers_used"], 2)

    def test_same_count_with_a_substituted_test_fails_identity_reconciliation(self):
        code, report = self.run_fixture("""import unittest
class Fixture(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): pass
class Substitution(unittest.TestSuite):
    def run(self, result, debug=False):
        return unittest.TestSuite([Fixture('test_a'), Fixture('test_a')]).run(result, debug)
def load_tests(loader, tests, pattern):
    return Substitution(tests)
""", "--workers", "2", files={"test/test_peer.py": PASSING_TEST})
        self.assertEqual(code, 1, self.fixture_diagnostics(report))
        self.assertTrue(report["successful"])
        self.assertEqual(report["tests"], len(report["expected_selectors"]))
        self.assertFalse(report["selectors_match"])
        self.assertFalse(report["passed"])
        self.assertEqual(report["processes"][1]["missing_selectors"], ["test.test_fixture.Fixture.test_b"])
        self.assertEqual(report["processes"][1]["unexpected_selectors"], ["test.test_fixture.Fixture.test_a"])

    def test_loading_modules_share_one_process_for_a_common_fixture_owner(self):
        shared = """import unittest
events = []
def setUpModule(): events.append('start')
def tearDownModule(): assert events == ['start', 'a', 'b']
class Fixture(unittest.TestCase):
    def test_a(self): events.append('a')
    def test_b(self): events.append('b')
"""
        hook = """import unittest
from test import _shared
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([_shared.Fixture('test_a')])
"""
        code, report = self.run_fixture(hook, "--workers", "3", files={
            "test/_shared.py": shared,
            "test/test_second.py": hook.replace("'test_a'", "'test_b'"),
            "test/test_third.py": PASSING_TEST,
        })
        self.assert_fixture_succeeded(code, report)
        self.assertEqual(report["workers_used"], 2)
        self.assertEqual([part["planned_tests"] for part in report["processes"]], [3, 2, 1])

    def test_diagnostics_from_discovery_workers_and_nested_children_are_aggregated(self):
        body = """import pathlib, subprocess, sys, unittest, warnings
marker = pathlib.Path(__file__).resolve().parents[2] / 'discovered'
if not marker.exists():
    marker.touch()
    with warnings.catch_warnings():
        warnings.simplefilter('default', ResourceWarning)
        warnings.warn('Discovery resource warning', ResourceWarning)
class Fixture(unittest.TestCase):
    def test_body(self):
        subprocess.run([sys.executable, '-c', "import warnings; warnings.warn('Nested resource warning', ResourceWarning)"], check=True)
"""
        peer = """import gc, unittest
class Fixture(unittest.TestCase):
    def test_body(self):
        async def operation(): pass
        unused = operation()
        del unused
        gc.collect()
"""
        code, report = self.run_fixture(body, "--workers", "2", "--quiet", files={"test/test_peer.py": peer})
        self.assertEqual(code, 1, self.fixture_diagnostics(report))
        self.assertTrue(report["successful"])
        self.assertTrue(report["selectors_match"])
        self.assertEqual(report["leaks"]["ResourceWarning:"], 2)
        self.assertEqual(report["leaks"]["was never awaited"], 1)
        self.assertEqual(self.last_process.stderr, "")

    def test_branch_coverage_combines_every_part(self):
        first = """import unittest
from ai_team_team import choose
class Fixture(unittest.TestCase):
    def test_body(self):
        self.assertEqual(choose(True), 'left')
"""
        files = {
            "src/ai_team_team/__init__.py": "def choose(flag):\n    if flag:\n        return 'left'\n    return 'right'\n",
            "test/test_peer.py": first.replace("choose(True), 'left'", "choose(False), 'right'"),
            "pyproject.toml": "[tool.coverage.report]\nfail_under = 100\n",
        }
        code, serial = self.run_fixture(first, "--coverage", "--workers", "1", "--all-output", files=files)
        if find_spec("coverage") is None:
            self.assertEqual(code, 2)
            self.assertEqual(serial["runner_error_type"], "ModuleNotFoundError")
            return
        self.assert_fixture_succeeded(code, serial)
        self.assertEqual(self.last_process.stderr, self.last_log)
        baseline = self.last_coverage
        code, parallel = self.run_fixture(first, "--coverage", "--workers", "2", files=files)
        self.assert_fixture_succeeded(code, parallel)
        self.assertEqual(self.last_coverage["files"], baseline["files"])
        self.assertEqual(self.last_coverage["totals"], baseline["totals"])
        self.assertEqual(parallel["coverage_percent"], 100)
        self.assertTrue(self.last_coverage["meta"]["branch_coverage"])
        self.assertTrue(self.last_coverage_data)
        for intervention in ("unlink()", "write_bytes(b'invalid coverage database')"):
            with self.subTest(intervention=intervention):
                broken = "from pathlib import Path\n" + first + (
                    f"        (Path(__file__).resolve().parents[2] / 'evidence/discovery/.coverage').{intervention}\n")
                code, report = self.run_fixture(broken, "--coverage", "--workers", "2", files=files)
                self.assertEqual(code, 2, self.fixture_diagnostics(report))
                self.assertTrue(report["successful"])
                self.assertFalse(report["passed"])
                self.assertIsNone(self.last_coverage)
                self.assertFalse(self.last_coverage_data)
                self.assertFalse(any(report["leaks"].values()), self.fixture_diagnostics(report))
