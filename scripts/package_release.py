"""Export the public source build from a Git checkout. Historical course artifacts stay local.

Run python scripts/package_release.py --output deliverables/source.zip with a fresh filename.
The JSON summary lists missing local sources/tools and never claims to rebuild the course files.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {
    "README.md", "pyproject.toml", "requirements-lock.txt", "uv.lock",
    "Dockerfile", ".dockerignore", ".env.example", ".gitignore", "compose.yaml", "compose.dev.yaml",
    "app/main.py", "web/index.html", "scripts/container_entrypoint.py",
}
PUBLIC_DOCS = {
    "docs/architecture.md", "docs/mcp-stdio.md", "docs/observability.md", "docs/pdf-relation-review.md",
    "docs/pdf-staging.md", "docs/public-text-validation.md", "docs/report-worker-recovery.md",
    "docs/synthetic-pdf-relation-release.md", "docs/synthetic-scale-benchmark.md", "docs/text-release.md",
    "docs/前端设计规范.md", "docs/图模型与字段字典.md",
}
CODE = {
    "app": {".py"}, "app/routers": {".py"}, "tests": {".py"}, "tests/fixtures": {".py"},
    "scripts": {".py", ".ps1", ".sh", ".sql"},
    "web": {".js", ".css", ".html"}, "web/_fragments": {".html"},
    "web/assets/metrics": {".svg"},
    "web/assets": {".png", ".webp", ".woff2", ".svg"},
}
EXACT = REQUIRED | PUBLIC_DOCS | {"AGENTS.md", ".github/workflows/check.yml", "web/assets/FONT-LICENSE.txt"}


def allowed(name):
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or path.as_posix() != name:
        return False
    if name in EXACT:
        return True
    return (not path.name.startswith(".") and "course" not in path.name.lower()
            and path.name not in {"package_portfolio.py", "validate_recovery.py", "validate_independent.py"}
            and path.suffix in CODE.get(path.parent.as_posix(), set()))


def course_status(root):
    sources = ["docs/课程设计报告_20261129.md", "docs/课程答辩内容.json"]
    missing = [name for name in sources if not (root / name).is_file()]
    tools = ["scripts/build_course_report.py", "scripts/build_course_slides.mjs", "scripts/verify_course_references.py"]
    prerequisites = [name for name in tools if not (root / name).is_file()]
    if importlib.util.find_spec("docx") is None:
        prerequisites.append("python-docx")
    if not os.environ.get("RUNTIME_NODE_MODULES"):
        prerequisites.append("RUNTIME_NODE_MODULES")
    return {"status": "source_missing" if missing else "not_rebuilt", "rebuilt": False, "included": False,
            "missing_sources": missing, "missing_prerequisites": prerequisites, "local_archive": "deliverables/course",
            "historical_files": sum(1 for p in (root / "deliverables/course").glob("*")
                                    if p.is_file() and p.suffix in {".pptx", ".docx"})}


def package(root, output, tracked):
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    names = sorted(filter(allowed, set(tracked)))
    missing = REQUIRED.difference(names)
    if missing:
        raise ValueError("Missing tracked build inputs: " + ", ".join(sorted(missing)))
    for name in names:
        path = root / name
        if path.resolve(strict=True) != root.resolve() / name or not path.is_file():
            raise ValueError(f"Refusing linked or non-file input: {name}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete_on_close=False) as temp:
        temp.close()
        with ZipFile(temp.name, "w", ZIP_DEFLATED) as archive:
            for name in names:
                archive.write(root / name, "EthnoMedOne/" + name)
        with ZipFile(temp.name) as archive:
            if archive.testzip() is not None:
                raise ValueError("Source ZIP failed CRC verification")
        os.link(temp.name, output)
    return {"source_archive": output.name, "files": len(names), "crc_passed": True,
            "sha256": hashlib.sha256(output.read_bytes()).hexdigest(), "course": course_status(root)}


def tracked_files(root):
    data = subprocess.check_output(["git", "-C", str(root), "ls-files", "--cached", "-z"])
    return [name for name in data.decode("utf-8").split("\0") if name]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(package(ROOT, args.output, tracked_files(ROOT)), ensure_ascii=False, indent=2))
