"""Prepare an explicitly selected synthetic SQLite demo, then run the service."""

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import database_path
from app.settings import env_flag


def main(command: list[str]) -> None:
    if env_flag("ETHNOMED_CONTAINER_SQLITE_DEMO"):
        path = database_path()
        if not path.exists():
            subprocess.run([sys.executable, "scripts/create_demo.py", "--output", str(path)], check=True)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(sys.argv[1:])
