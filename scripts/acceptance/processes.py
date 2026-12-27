"""Launch, observe, and reap independent acceptance subprocesses."""

from contextlib import ExitStack, suppress
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from threading import Lock
import time

from .console import mirror_log
from .diagnostics import BOOTSTRAP_ENV, DIRECTORY_ENV, counts
from .evidence import interpreter_options, write_report


_POLL_SECONDS = 0.025
_EXIT_GRACE_SECONDS = 0.5
_OWNER_EXIT_SECONDS = 1
_REAP_SECONDS = 5
_PR_SET_CHILD_SUBREAPER = 36
_WORKER_ENTRY = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('scripts.acceptance.worker', run_name='__main__', alter_sys=True)"
)


@dataclass(frozen=True)
class ProcessExit:
    code: int
    descendants_terminated: bool


class WorkerScope:
    def __init__(self, process, *, job=None, lease=None):
        self.process = process
        self.job = job
        self.lease = lease

    def active(self):
        code = self.process.poll()
        if self.job is not None:
            return self.job.active()
        if not self.owns_posix_group():
            return False
        if code is not None and sys.platform == "linux":
            # Reap adopted descendants in this worker's group after the leader.
            with suppress(ChildProcessError):
                while os.waitpid(-self.process.pid, os.WNOHANG)[0]:
                    pass
        try:
            os.killpg(self.process.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # EPERM does not establish that a terminating group has disappeared.
            return True
        return True

    def owns_posix_group(self):
        if self.process.returncode is None:
            return True
        try:
            os.getpgid(self.process.pid)
        except ProcessLookupError:
            return True
        # The reaped leader's PID has already been reused.
        return False

    def terminate(self, *, force=False):
        if self.job is not None:
            self.job.terminate()
        else:
            self.lease.close()
            if (force or self.process.poll() is not None) and self.owns_posix_group():
                with suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGKILL)


def start_scope(stack, arguments, options):
    if os.name == "nt":
        from .windows_job import WindowsJob

        job = stack.enter_context(WindowsJob())
        return WorkerScope(job.launch(arguments, **options), job=job)

    reader, writer = os.pipe()
    lease = stack.enter_context(os.fdopen(writer, "wb"))
    try:
        process = subprocess.Popen([*arguments, str(reader)], start_new_session=True, pass_fds=(reader,), **options)
    finally:
        os.close(reader)
    return WorkerScope(process, lease=lease)


def wait_until_empty(scopes, delay, check_interrupt):
    deadline = time.monotonic() + delay
    while True:
        check_interrupt()
        scopes = [scope for scope in scopes if scope.active()]
        if not scopes or time.monotonic() >= deadline:
            return scopes
        time.sleep(_POLL_SECONDS)


def terminate_remaining(scopes):
    # Group termination also releases resources held by a worker's descendants.
    scopes = [scope for scope in scopes if scope.active()]
    for scope in scopes:
        scope.terminate()
    scopes = wait_until_empty(scopes, _OWNER_EXIT_SECONDS, lambda: None)
    for scope in scopes:
        scope.terminate(force=True)
    if wait_until_empty(scopes, _REAP_SECONDS, lambda: None):
        raise RuntimeError("Could not confirm termination of the acceptance process scope.")


def worker_environment(options, root, scratch):
    environment = dict(os.environ)
    inherited_bootstrap = environment.pop(BOOTSTRAP_ENV, None)
    environment.pop(DIRECTORY_ENV, None)
    paths = [part for part in environment.get("PYTHONPATH", "").split(os.pathsep)
             if part and part != inherited_bootstrap]
    environment.update(
        PYTHONPATH=os.pathsep.join([str(root / "src"), str(root), *paths]),
        PYTHONIOENCODING="utf-8",
        ATT_ACCEPTANCE_ROOT=str(root),
        ATT_STRESS_SEEDS=str(options.seeds),
        ATT_STRESS_OPERATIONS=str(options.operations),
        TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch),
    )
    return environment


def run_batch(options, root, jobs, scratch, mode, destination, check_interrupt):
    if sys.platform == "linux":
        # Adopt orphaned members of our groups, including in containers whose init may not reap them.
        unused = ctypes.c_ulong(0)
        ctypes.CDLL(None).prctl(_PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(1), unused, unused, unused)
    launcher_root = Path(__file__).resolve().parents[2]
    command = [sys.executable, *interpreter_options(), "-u", "-c", _WORKER_ENTRY, str(launcher_root)]
    pending, exits = {}, {}
    console_lock = Lock()
    with ExitStack() as stack:
        try:
            for output, units in jobs.items():
                check_interrupt()
                output.mkdir(parents=True)
                job = output / "job.json"
                write_report(job, {"root": str(root), "suite": options.suite, "coverage": options.coverage,
                                   "console_mode": mode, "units": units})
                temporary = scratch / output.name
                temporary.mkdir()
                log_path = output / "unittest.log"
                log = stack.enter_context(log_path.open("ab"))
                if mode == "all":
                    stack.enter_context(mirror_log(log, log_path, destination, lock=console_lock))
                elif destination is not None:
                    console_path = output / "console.log"
                    console = stack.enter_context(console_path.open("wb"))
                    stack.enter_context(mirror_log(console, console_path, destination, lock=console_lock))
                arguments = [*command, str(job)]
                launch = {"cwd": launcher_root, "env": worker_environment(options, root, temporary),
                          "stdout": log, "stderr": subprocess.STDOUT}
                pending[output] = start_scope(stack, arguments, launch)
            while pending:
                check_interrupt()
                for output, scope in list(pending.items()):
                    code = scope.process.poll()
                    if code is None:
                        continue
                    residual = wait_until_empty([scope], _EXIT_GRACE_SECONDS, check_interrupt)
                    if residual:
                        terminate_remaining(residual)
                    exits[output] = ProcessExit(code, bool(residual))
                    del pending[output]
                if pending:
                    time.sleep(_POLL_SECONDS)
            return exits
        finally:
            terminate_remaining(pending.values())


def assemble_log(parts, log):
    with log.open("wb") as destination:
        for part in parts:
            source = part / "unittest.log"
            if source.is_file():
                with source.open("rb") as stream:
                    shutil.copyfileobj(stream, destination)


def collect_diagnostics(parts, output):
    directory = output / "diagnostics"
    directory.mkdir()
    for part in parts:
        for evidence in (part / "diagnostics").glob("*.jsonl"):
            shutil.copyfile(evidence, directory / f"{part.name}-{evidence.name}")
    return counts(directory)
