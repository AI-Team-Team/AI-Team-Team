"""Collect branch coverage separately and require every input at merge time."""

from contextlib import chdir, closing
import hashlib
from pathlib import Path
import sqlite3


def measurement(root, path):
    from coverage import Coverage

    run = Coverage(config_file=str(root / "pyproject.toml"), data_file=str(path),
                   branch=True, source=["ai_team_team"])
    run.set_option("run:relative_files", True)
    return run


def validate_database(path):
    if not path.is_file():
        raise FileNotFoundError(f"Missing branch coverage data: {path}.")
    # Check the SQLite file with an owned connection before the coverage reader opens it.
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as database:
        if database.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError(f"Damaged branch coverage data: {path}.")


def merge(root, output, staging, inputs, stream):
    from coverage import CoverageData

    package = root / "src" / "ai_team_team"
    with chdir(root):
        data_file = staging / ".coverage"
        run = measurement(root, data_file)
        combined = run.get_data()
        for path in inputs:
            validate_database(path)
            data = CoverageData(basename=str(path))
            data.read()
            files = data.measured_files()
            if not data.has_arcs() or not any(data.arcs(file) for file in files):
                raise ValueError(f"Missing branch measurements in {path}.")
            for file in files:
                source = (root / Path(file)).resolve()
                if not source.is_relative_to(package) or not source.is_file():
                    raise ValueError(f"Unexpected source origin in coverage data: {path}.")
            combined.update(data)
        run.save()
        percentage = run.report(file=stream)
        artifact = staging / "coverage.json"
        run.json_report(outfile=str(artifact))
        run.xml_report(outfile=str(staging / "coverage.xml"))
        run.html_report(directory=str(staging / "htmlcov"))
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        for name in ("coverage.json", "coverage.xml", "htmlcov", data_file.name):
            (staging / name).replace(output / name)
    return {
        "coverage_percent": percentage,
        "coverage_threshold": run.get_option("report:fail_under"),
        "coverage_artifact_sha256": digest,
    }
