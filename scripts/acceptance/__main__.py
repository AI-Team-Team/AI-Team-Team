"""Run with python -m scripts.acceptance from the repository root."""

import argparse
from contextlib import contextmanager
import json
import signal
import sys
from pathlib import Path

from .runner import execute
from .sharding import SUITES
from .evidence import write_report
from .console import runner_error


def positive(value):
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("The workload must be a positive integer.")
    return result


def claim_output(output):
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise FileExistsError(output)
    # Only the process that creates this file may publish artifacts here.
    with (output / "result.json").open("x", encoding="utf-8") as stream:
        stream.write('{"passed": false, "status": "running"}\n')


class RunInterrupted(KeyboardInterrupt):
    def __init__(self, signum):
        super().__init__(signal.Signals(signum).name)
        self.exit_code = 128 + signum


@contextmanager
def handle_interrupts():
    pending_signal = None

    def request_stop(signum, _frame):
        nonlocal pending_signal
        if pending_signal is None:
            pending_signal = signum

    def check_interrupt():
        if pending_signal is not None:
            raise RunInterrupted(pending_signal)

    handlers = {signum: signal.signal(signum, request_stop) for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield check_interrupt
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output", type=Path, required=True, help="Evidence directory outside the source tree.")
    parser.add_argument("--suite", choices=SUITES, default="full")
    parser.add_argument("--workers", type=positive, default=1, help="Maximum full-suite worker processes (default: 1).")
    parser.add_argument("--coverage", action="store_true")
    parser.add_argument("--revision", help="Pinned revision for an exported source archive without Git metadata.")
    parser.add_argument("--seeds", type=positive, default=8)
    parser.add_argument("--operations", type=positive, default=96)
    console = parser.add_mutually_exclusive_group()
    console.add_argument("-v", "--verbose", action="store_true", help="Show each test's progress on stderr; successful test output stays in the log.")
    console.add_argument("-q", "--quiet", action="store_true", help="Emit only the JSON summary; keep raw diagnostics in the external log.")
    console.add_argument("--all-output", action="store_true", help="Stream the complete test log to stderr, including successful output and full tracebacks.")
    options = parser.parse_args()
    if options.coverage and options.suite != "full":
        parser.error("The project coverage threshold applies to the full suite.")
    if options.workers != 1 and options.suite != "full":
        parser.error("Multiple workers are supported for the full suite.")
    options.output, options.root = options.output.resolve(), options.root.resolve()
    if options.output.is_relative_to(options.root):
        parser.error("Keep generated acceptance evidence outside the source tree.")
    try:
        claim_output(options.output)
    except FileExistsError:
        parser.error("Use a fresh output directory to retain previous run evidence.")
    except OSError as error:
        parser.error(f"Cannot claim the output directory: {error}")
    with handle_interrupts() as check_interrupt:
        try:
            code = execute(options, check_interrupt)
        except (Exception, KeyboardInterrupt) as error:
            path = options.output / "result.json"
            report = json.loads(path.read_text(encoding="utf-8"))
            interrupted = isinstance(error, KeyboardInterrupt)
            report.update(passed=False, status="interrupted" if interrupted else "runner_error",
                          runner_error_type=type(error).__name__)
            write_report(path, report)
            runner_error(error, path.parent / "unittest.log", None if options.quiet else sys.stderr)
            print(json.dumps({"passed": False, "runner_error_type": type(error).__name__}))
            code = getattr(error, "exit_code", 130) if interrupted else 2
    raise SystemExit(code)


if __name__ == "__main__":
    main()
