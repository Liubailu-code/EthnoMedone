import os
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]


def database_path() -> Path:
    return Path(os.getenv("ETHNOMED_DB", str(ROOT / "data/ethnomedone.sqlite"))).resolve()


def runtime_path() -> Path:
    path = Path(os.getenv("ETHNOMED_RUNTIME", str(ROOT / "runtime"))).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def llm_configured() -> bool:
    return all(os.getenv(key) for key in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"))


def valid_provider_base_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(url.hostname and url.username is None and url.password is None and not url.query
                    and not url.fragment and url.port != 0 and (url.scheme == "https" or
                        (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"})))
    except ValueError:
        return False
