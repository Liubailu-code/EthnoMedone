from pathlib import Path
from urllib.parse import urlsplit
from app.settings import env_text

ROOT = Path(__file__).resolve().parents[1]


def database_path() -> Path:
    return Path(env_text("ETHNOMED_DB", str(ROOT / "data/ethnomedone.sqlite"))).resolve()


def runtime_path() -> Path:
    path = Path(env_text("ETHNOMED_RUNTIME", str(ROOT / "runtime"))).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def llm_configured() -> bool:
    return valid_provider_base_url(env_text("LLM_BASE_URL", "").strip()) and all(
        env_text(key, "").strip() for key in ("LLM_MODEL", "LLM_API_KEY")
    )


def valid_provider_base_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(url.hostname and url.username is None and url.password is None and not url.query
                    and not url.fragment and url.port != 0 and (url.scheme == "https" or
                        (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"})))
    except ValueError:
        return False
