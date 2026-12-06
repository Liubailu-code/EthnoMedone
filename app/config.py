import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def database_path() -> Path:
    return Path(os.getenv("ETHNOMED_DB", str(ROOT / "data/ethnomedone.sqlite"))).resolve()


def runtime_path() -> Path:
    path = Path(os.getenv("ETHNOMED_RUNTIME", str(ROOT / "runtime"))).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def llm_configured() -> bool:
    return all(os.getenv(key) for key in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"))
