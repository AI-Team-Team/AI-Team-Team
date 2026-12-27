"""Supervise unittest discovery and execution against one source origin."""

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time

from .branch_coverage import merge as merge_coverage
from .capture import capture_output, preserved_stderr
from .console import mirror_log, rejected, runner_error
from .diagnostics import observe_diagnostics
from .evidence import environment, source_digest, write_report
from .matrix import load_checks, project
from .processes import assemble_log, collect_diagnostics, run_batch
from .report_validation import has_case_evidence, number
from .sharding import partition, planned_selectors


def execute(options, check_interrupt):
    with preserved_stderr() as stream:
        return _execute(options, None if options.quiet else stream, check_interrupt)


def completed_discovery(record):
    units = record.get("units")
    if not isinstance(units, list):
        return False
    for unit in units:
        if (not isinstance(unit, dict) or not all(isinstance(unit.get(key), str) and unit[key]
                for key in ("module", "origin")) or type(unit.get("custom_suite")) is not bool):
            return False
        for key in ("selectors", "fixture_modules"):
            if not isinstance(unit.get(key), list) or not all(isinstance(name, str) and name for name in unit[key]):
                return False
    selectors = planned_selectors(units)
    return len(selectors) == len(set(selectors))


def completed_worker(record):
    cases = record.get("cases")
    return (
        type(record.get("successful")) is bool
        and all(type(record.get(key)) is int and record[key] >= 0 for key in ("tests", "skips"))
        and isinstance(cases, list) and all(has_case_evidence(case) for case in cases)
    )


def collect_result(report, output, part, outcome, *, discovery=False):
    name = part.relative_to(output).as_posix()
    code = outcome.code
    process = {"part": name, "exit_code": code, "status": "incomplete",
               "descendants_terminated": outcome.descendants_terminated}
    report["processes"].append(process)
    if outcome.descendants_terminated:
        report.setdefault("runner_error_type", "RuntimeError")
        report["runner_issues"].append(f"{name} left subprocesses running after exit. They were terminated.")
    try:
        record = json.loads((part / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = None
    if isinstance(record, dict):
        status = record.get("status")
        if status == "completed" and number(record.get("elapsed_seconds")) and (part / "diagnostics").is_dir():
            valid = completed_discovery(record) if discovery else completed_worker(record)
            expected_exit = 0 if discovery or record.get("successful") is True else 1
            if valid and code == expected_exit:
                process.update(status=status, elapsed_seconds=record["elapsed_seconds"])
                return record, process
        if status in ("runner_error", "interrupted"):
            process["status"] = status
            if isinstance(record.get("runner_error_type"), str):
                process["runner_error_type"] = record["runner_error_type"]
    report.setdefault("runner_error_type", process.get("runner_error_type", "RuntimeError"))
    report["runner_issues"].append(f"{name} exited with code {code} without complete run evidence.")
    return None, process


def record_outcomes(report, output, jobs, exits):
    for part, units in jobs.items():
        record, process = collect_result(report, output, part, exits[part])
        expected = Counter(planned_selectors(units))
        process["planned_tests"] = expected.total()
        cases = record["cases"] if record is not None else []
        observed = Counter(case["selector"] for case in cases)
        process["missing_selectors"] = sorted((expected - observed).elements())
        process["unexpected_selectors"] = sorted((observed - expected).elements())
        report["cases"].extend(cases)
        if record is None:
            report["successful"] = False
            report["selectors_match"] = False
            continue
        report["tests"] += record["tests"]
        report["skips"] += record["skips"]
        report["successful"] &= record["successful"]
        report["selectors_match"] &= observed == expected and record["tests"] == len(cases)


def record_coverage(root, output, parts, report, destination, *, all_output):
    inputs = [part / ".coverage" for part in parts]
    supervisor = output / "supervisor"
    supervisor.mkdir()
    parts.append(supervisor)
    log = supervisor / "unittest.log"
    with (
        log.open("w", encoding="utf-8", buffering=1, newline="\n") as stream,
        mirror_log(stream, log, destination if all_output else None),
        capture_output(stream),
        observe_diagnostics(supervisor),
    ):
        try:
            report.update(merge_coverage(root, output, supervisor, inputs, stream))
        except Exception as error:
            report["runner_error_type"] = type(error).__name__
            report["runner_issues"].append("Complete branch coverage evidence could not be assembled.")
            runner_error(error, log, None if all_output else destination, log_stream=stream)


def _execute(options, destination, check_interrupt):
    root, output = options.root.resolve(), options.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    mode = "all" if options.all_output else "quiet" if options.quiet else "verbose" if options.verbose else "failures"
    started = time.perf_counter()
    report = {
        "suite": options.suite, "coverage": options.coverage, "console_mode": mode,
        "passed": False, "status": "running", "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": environment(root, options.revision),
        "stress_seeds": options.seeds, "stress_operations": options.operations,
        "workers": options.workers, "workers_used": 0, "processes": [], "runner_issues": [],
        "tests": 0, "cases": [], "skips": 0, "successful": False,
        "expected_selectors": [], "selectors_match": False,
    }
    write_report(output / "result.json", report)
    checks = load_checks(root)
    discovery = output / "discovery"
    log, parts = output / "unittest.log", [discovery]
    completed = False
    try:
        with tempfile.TemporaryDirectory(prefix="att-a-") as directory:
            scratch = Path(directory)
            exits = run_batch(options, root, {discovery: None}, scratch, mode, destination, check_interrupt)
            record, process = collect_result(report, output, discovery, exits[discovery], discovery=True)
            if record is not None and not report["runner_issues"]:
                units = record["units"]
                expected = planned_selectors(units)
                process["planned_tests"] = len(expected)
                jobs = {output / "workers" / str(index): group for index, group in enumerate(
                    partition(units, options.workers), 1)}
                parts.extend(jobs)
                report.update(expected_selectors=expected, workers_used=len(jobs),
                              successful=True, selectors_match=True)
                exits = run_batch(options, root, jobs, scratch, mode, destination, check_interrupt)
                record_outcomes(report, output, jobs, exits)
                indices = {selector: index for index, selector in enumerate(expected)}
                report["cases"].sort(key=lambda case: indices.get(case["selector"], len(expected)))
                report["selectors_match"] &= Counter(case["selector"] for case in report["cases"]) == Counter(expected)
        check_interrupt()
        if options.coverage and not report["runner_issues"]:
            record_coverage(root, output, parts, report, destination, all_output=options.all_output)
        check_interrupt()
        completed = True
    finally:
        assemble_log(parts, log)
        report["leaks"] = collect_diagnostics(parts, output)
        if not completed:
            write_report(output / "result.json", report)
    report.update(
        elapsed_seconds=round(time.perf_counter() - started, 6),
        status="runner_error" if report["runner_issues"] else "completed",
        verification=project(checks, [report]),
        source_unchanged=source_digest(root) == report["environment"]["source_digest"],
        root_doclib_exists=(root / ".att_doc_libs").exists(),
    )
    report["passed"] = bool(
        report["successful"] and report["tests"] and report["selectors_match"] and not report["skips"]
        and all(case["status"] == "passed" for case in report["cases"])
        and report["source_unchanged"] and not report["root_doclib_exists"]
        and not any(report["leaks"].values()) and not report["runner_issues"]
        and report.get("coverage_percent", 100) >= report.get("coverage_threshold", 0)
    )
    write_report(output / "result.json", report)
    if not report["passed"]:
        rejected(report, log, destination)
    print(json.dumps({key: value for key, value in report.items()
                      if key not in {"cases", "environment", "expected_selectors", "processes"}}, sort_keys=True))
    return 2 if report["runner_issues"] else 0 if report["passed"] else 1
