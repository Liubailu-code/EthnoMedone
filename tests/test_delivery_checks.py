import sqlite3
from pathlib import Path

import pytest


def test_sqlite_guard_allows_only_the_new_audit_file(tmp_path, monkeypatch):
    from scripts.check_independent import audit_only

    allowed = tmp_path / "audit.sqlite"
    blocked = tmp_path / "source.sqlite"
    with audit_only(allowed):
        with sqlite3.connect(allowed) as db:
            assert db.execute("SELECT 1").fetchone() == (1,)
        with pytest.raises(AssertionError):
            sqlite3.connect(blocked)
    with audit_only(None), pytest.raises(AssertionError):
        sqlite3.connect(allowed)
    assert not blocked.exists()


@pytest.mark.parametrize("uri", ["bolt://localhost:7687", "bolt://127.0.0.1:17687",
                                 "bolt://192.0.2.1:22222", "neo4j://127.0.0.1:21888"])
def test_independent_checks_reject_shared_and_routed_targets(uri):
    from scripts.check_independent import run

    with pytest.raises(ValueError):
        run(uri, "fixture")


def test_recovery_rejects_existing_home_without_touching_files(tmp_path):
    from scripts.check_recovery import prepare

    home = tmp_path / "existing"
    home.mkdir()
    sentinel = home / "neo4j.conf"
    sentinel.write_text("existing")
    with pytest.raises(FileExistsError):
        prepare(home, Path("unused"))
    assert sentinel.read_text() == "existing"


def test_release_package_only_includes_reviewed_paths(tmp_path):
    from zipfile import ZipFile
    from scripts.package_release import REQUIRED, package

    project = tmp_path / "project"
    tracked = {*REQUIRED, "app/main.py", "web/assets/logo.png", "scripts/build_course_report.py",
               "docs/personal.md", "docs/面试主线学习手册.md", "docs/architecture.md", ".env",
               "tests/raw.sqlite", "app/private/note.py", "reports/validation.md"}
    for name in tracked | {"app/untracked.py"}:
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    output = tmp_path / "release.zip"
    report = package(project, output, tracked)
    assert report["course"]["status"] == "source_missing"
    assert not report["course"]["rebuilt"]
    with ZipFile(output) as archive:
        assert archive.testzip() is None
        names = {path.removeprefix("EthnoMedOne/") for path in archive.namelist()}
        assert {"compose.dev.yaml", "uv.lock", "app/main.py", "web/assets/logo.png", "docs/architecture.md"} <= names
        assert names <= {*REQUIRED, "app/main.py", "web/assets/logo.png", "docs/architecture.md"}
    with pytest.raises(FileExistsError):
        package(project, output, tracked)
    (project / "uv.lock").unlink()
    with pytest.raises(FileNotFoundError):
        package(project, tmp_path / "missing.zip", tracked)
