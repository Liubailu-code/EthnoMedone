"""Run offline dump/load checks on two newly created, authenticated local Neo4j homes.

Only bin/ and lib/ are copied from --distribution. No existing database, configuration,
server process or active URI is used. Requires Java 17 or 21 and Neo4j Community 5.26.
Optionally pass --postgres with ETHNOMED_TEST_POSTGRES_URL for a second isolated audit check.
"""
import argparse
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import graph, service
from app.evidence_import import import_bundle as verify_evidence
from app.graph_bundle import load_manifest
from app.graph_import import audit as verify_core
from app.identity_bundle import import_bundle as verify_identity
from app.publication import switch
from scripts.check_independent import run as independent
from scripts.synthetic_demo import generate, install

DEFAULT_DIST = ROOT / "runtime/neo4j-server/neo4j-community-5.26.34"
EXT = ".bat" if os.name == "nt" else ""


def prepare(home: Path, distribution: Path) -> int:
    home.mkdir()
    for folder in ("bin", "lib"):
        shutil.copytree(distribution / folder, home / folder)
    for folder in ("conf", "plugins", "import", "logs", "run", "data"):
        (home / folder).mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    if port in (7687, 17687):
        raise RuntimeError("Refusing a standard Neo4j port")
    config = {"server.default_listen_address": "127.0.0.1", "server.bolt.listen_address": f"127.0.0.1:{port}",
              "server.bolt.advertised_address": f"127.0.0.1:{port}", "server.http.enabled": "false",
              "server.https.enabled": "false", "dbms.security.auth_enabled": "true", "dbms.usage_report.enabled": "false",
              "server.memory.heap.initial_size": "128m", "server.memory.heap.max_size": "384m",
              "server.memory.pagecache.size": "96m"}
    (home / "conf/neo4j.conf").write_text("".join(f"{key}={value}\n" for key, value in config.items()))
    return port


def environment(home):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("NEO4J_", "JAVA_OPTS"))}
    env.update(NEO4J_HOME=str(home), NEO4J_CONF=str(home / "conf"))
    if sys.platform == "darwin" and not env.get("JAVA_HOME"):
        for prefix in ("/opt/homebrew", "/usr/local"):
            for version in (17, 21):
                java = Path(prefix) / f"opt/openjdk@{version}/libexec/openjdk.jdk/Contents/Home"
                if (java / "bin/java").is_file():
                    env["JAVA_HOME"] = str(java)
                    return env
    return env


def admin(home, *args):
    result = subprocess.run([str(home / "bin" / ("neo4j-admin" + EXT)), *args], env=environment(home),
                            cwd=home, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError("neo4j-admin failed: " + result.stderr[-1200:])


@contextmanager
def console(home):
    env = environment(home)
    if os.name == "nt":
        command = [sys.executable, str(ROOT / "scripts/local_neo4j_control.py")]
        options = ["--server-home", str(home), "--control-dir", str(home), "--java-home", env["JAVA_HOME"]]
        subprocess.run([*command, "start", *options], env=env, check=True)
        try:
            yield
        finally:
            subprocess.run([*command, "stop", *options], env=env, check=True)
        return
    with (home / "console.log").open("wb") as out:
        process = subprocess.Popen([str(home / "bin/neo4j"), "console"], env=env, cwd=home,
                                   stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            yield
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=60)


@contextmanager
def instance(home, port):
    password = secrets.token_urlsafe(28)
    admin(home, "dbms", "set-initial-password", password)
    settings = {"NEO4J_URI": f"bolt://127.0.0.1:{port}", "NEO4J_PASSWORD": password, "NEO4J_USER": "neo4j",
                "NEO4J_DATABASE": "neo4j", "ETHNOMED_BACKEND": "neo4j"}
    with console(home), patch.dict(os.environ, settings):
        try:
            deadline = time.monotonic() + 75
            log = home / "console.log"
            while time.monotonic() < deadline:
                output = log.read_text(errors="replace") if log.exists() else ""
                if "Started." in output and any(f"Bolt enabled on {host}:{port}." in output
                                                for host in ("localhost", "127.0.0.1")):
                    with graph.session() as handle:
                        handle.run("RETURN 1").consume()
                    yield settings["NEO4J_URI"], password
                    return
                time.sleep(0.5)
            raise TimeoutError("Isolated Neo4j startup failed: " + output[-800:])
        finally:
            graph.close()


def validate(distribution=DEFAULT_DIST, *, postgres_url=None):
    if not (distribution / "bin" / ("neo4j-admin" + EXT)).is_file():
        raise ValueError("Provide --distribution with the extracted Neo4j Community 5.26 binary distribution")
    runtime = ROOT / "runtime"
    runtime.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="recovery-", dir=runtime) as folder:
        work = Path(folder)
        source, target, fixtures, backup = (work / name for name in ("original", "restored", "fixtures", "dump"))
        versions = generate(fixtures)
        port = prepare(source, distribution)
        with instance(source, port):
            install(fixtures, activate=True)
            with service.request_scope(versions[0]):
                citations = service.graph_tool("compare", dict(first_id="H0000001", second_id="H0000002"), 2)["citations"]
            switch(versions[1], reason="synthetic release switch")
            if not citations or not all(service.get_evidence(c["id"])["text"] == c["text"] for c in citations):
                raise RuntimeError("Historical citation mismatch")
            switch(versions[0], reason="synthetic rollback before backup")
        backup.mkdir()
        admin(source, "database", "dump", "neo4j", "--to-path=" + str(backup))
        restored_port = prepare(target, distribution)
        admin(target, "database", "load", "neo4j", "--from-path=" + str(backup))
        with instance(target, restored_port) as (uri, password):
            status = graph.status()
            if not status["ready"] or status["read_context"] != versions[0]:
                raise RuntimeError("Restored publication tuple differs from backup")
            for version in (1, 2):
                bundle = fixtures / f"v{version}"
                core = verify_core(load_manifest(bundle / "core"))
                evidence = verify_evidence(bundle / "evidence", audit_only=True)
                identity = verify_identity(bundle / "identity")
                if not (core["passed"] and evidence["passed"] and identity["passed"] and identity["already_imported"]):
                    raise RuntimeError("Restored release failed validation")
            checks = [independent(uri, password)]
            if postgres_url:
                checks.append(independent(uri, password, postgres_url=postgres_url))
        return {"passed": True, "scope": "isolated synthetic dump/load", "releases_checked": 2,
                "backup_bytes": (backup / "neo4j.dump").stat().st_size, "independent": checks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distribution", type=Path, default=DEFAULT_DIST)
    parser.add_argument("--postgres", action="store_true")
    args = parser.parse_args()
    database = os.environ["ETHNOMED_TEST_POSTGRES_URL"] if args.postgres else None
    print(json.dumps(validate(args.distribution.resolve(), postgres_url=database), indent=2))
