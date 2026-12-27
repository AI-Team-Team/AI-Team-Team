"""Run the public acceptance CLI against isolated synthetic sources."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


CHECKOUT = Path(__file__).resolve().parents[1]


def fixture_sources(root, body, files=None):
    sources = {
        "src/ai_team_team/__init__.py": "# Source-origin sentinel for the acceptance fixture.\n",
        "test/__init__.py": "", "test/test_fixture.py": body,
        **(files or {}),
    }
    for name, source in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


class AcceptanceFixture:
    def fixture_diagnostics(self, report=None):
        return (f"Fixture report: {json.dumps(report, sort_keys=True)}\n"
                f"Child stdout:\n{self.last_process.stdout}\n"
                f"Child stderr:\n{self.last_process.stderr}\n"
                f"Captured log:\n{self.last_log}")

    def assert_fixture_succeeded(self, code, report):
        if code != 0:
            self.fail(f"Fixture exited with code {code}.\n{self.fixture_diagnostics(report)}")

    def run_fixture(self, body, *arguments, files=None, environment=None, python_options=()):
        with tempfile.TemporaryDirectory(prefix="att-acceptance-cli-") as directory:
            root = Path(directory) / "source"
            fixture_sources(root, body, files)
            output = Path(directory) / "evidence"
            process = subprocess.run([sys.executable, *python_options, "-m", "scripts.acceptance", "--root", str(root),
                "--output", str(output), *arguments], cwd=CHECKOUT, text=True, encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8", **(environment or {})},
                capture_output=True, timeout=30)
            self.last_process = process
            log = output / "unittest.log"
            self.last_log_bytes = log.read_bytes() if log.exists() else b""
            # Match subprocess text decoding while retaining untouched bytes.
            self.last_log = log.read_text(encoding="utf-8", errors="backslashreplace") if log.exists() else ""
            artifact = output / "coverage.json"
            self.last_coverage = json.loads(artifact.read_text(encoding="utf-8")) if artifact.is_file() else None
            self.last_coverage_data = (output / ".coverage").is_file()
            try:
                report = json.loads((output / "result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                self.fail(f"Fixture report could not be read: {type(error).__name__}.\n"
                          f"{self.fixture_diagnostics()}")
            self.assertNotIn("PRIVATE_CLI_PROBE", json.dumps(report))
            self.assertNotIn("PRIVATE_CLI_PROBE", process.stdout)
            return process.returncode, report
