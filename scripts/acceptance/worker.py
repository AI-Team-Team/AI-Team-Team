"""Internal subprocess entry point for discovery or one unittest partition."""

from contextlib import ExitStack
import faulthandler
from functools import partial
import importlib
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
import unittest

from .branch_coverage import measurement
from .capture import capture_output
from .console import AcceptanceConsole, runner_error
from .diagnostics import observe_worker_diagnostics
from .evidence import write_report
from .results import EvidenceResult
from .sharding import SUITES, discover, load_partition


def execute(job, output, log, stream, destination):
    root = Path(job["root"])
    os.chdir(root)
    sys.path[:0] = [str(root / "src"), str(root), str(root / "test")]
    # Test subprocesses use the same source and inherit the worker's diagnostic scope.
    os.environ["PYTHONPATH"] = os.pathsep.join([str(root / "src"), str(root)])
    started = time.perf_counter()
    observe_worker_diagnostics(output)
    with capture_output(stream):
        console = AcceptanceConsole(stream, log, destination, verbose=job["console_mode"] == "verbose")
        faulthandler.dump_traceback_later(180, repeat=True, file=stream)
        coverage_run = None
        try:
            if job["coverage"]:
                coverage_run = measurement(root, output / ".coverage")
                coverage_run.start()
            package = importlib.import_module("ai_team_team")
            if not Path(package.__file__).resolve().is_relative_to(root / "src"):
                raise RuntimeError("Acceptance imported a different source origin.")
            directory, pattern = SUITES[job["suite"]]
            if job["units"] is None:
                report = {"units": discover(root, directory, pattern)}
            else:
                suite = load_partition(root, job["units"], pattern)
                result = unittest.TextTestRunner(
                    stream=stream, verbosity=2, warnings=None if sys.warnoptions else "default",
                    resultclass=partial(EvidenceResult, diagnostic_stream=stream, console=console),
                ).run(suite)
                report = {"tests": result.testsRun, "cases": result.cases,
                          "successful": result.wasSuccessful(), "skips": len(result.skipped)}
        finally:
            faulthandler.cancel_dump_traceback_later()
            if coverage_run is not None:
                coverage_run.stop()
                coverage_run.save()
    return {**report, "status": "completed", "elapsed_seconds": round(time.perf_counter() - started, 6)}


def watch_supervisor(handle):
    if os.name == "nt":
        from .windows_job import wait_for_assignment

        wait_for_assignment(handle)
        return

    group = os.getpgrp()
    if group != os.getpid():
        raise RuntimeError("The acceptance worker does not own a process group.")
    os.set_inheritable(handle, False)

    def stop_on_owner_exit():
        try:
            os.read(handle, 1)
        finally:
            os.killpg(group, signal.SIGKILL)

    # A terminated supervisor closes the lease in the kernel, including nested runs.
    threading.Thread(target=stop_on_owner_exit, name="att-acceptance-owner", daemon=True).start()


def main():
    watch_supervisor(int(sys.argv[2]))
    path = Path(sys.argv[1]).resolve()
    job = json.loads(path.read_text(encoding="utf-8"))
    output = path.parent
    log = output / "unittest.log"
    with ExitStack() as stack:
        # Reuse the inherited file offset so shutdown output follows the test log.
        stream = stack.enter_context(os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n"))
        destination = None
        if job["console_mode"] in {"failures", "verbose"}:
            destination = stack.enter_context((output / "console.log").open(
                "a", encoding="utf-8", buffering=1, newline="\n"))
        try:
            report = execute(job, output, log, stream, destination)
            code = 0 if report.get("successful", True) else 1
        except (Exception, KeyboardInterrupt) as error:
            interrupted = isinstance(error, KeyboardInterrupt)
            report = {"status": "interrupted" if interrupted else "runner_error",
                      "runner_error_type": type(error).__name__}
            runner_error(error, log, destination, log_stream=stream)
            code = 130 if interrupted else 2
    write_report(output / "result.json", report)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
