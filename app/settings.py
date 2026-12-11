"""Environment settings shared by API, worker and local tooling."""

import math
import os
from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import urlsplit

Number = TypeVar("Number", int, float)


def env_text(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def env_flag(name: str) -> bool:
    return env_text(name) == "1"


def env_number(name: str, default: Number, cast: type[Number]) -> Number:
    try:
        value = cast(env_text(name, str(default)))
        return value if math.isfinite(value) else default
    except (OverflowError, ValueError):
        return default


def bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    return min(maximum, max(minimum, env_number(name, default, int)))


def provider_values(prefix: str) -> dict[str, str]:
    return {
        "base_url": env_text(f"{prefix}_BASE_URL").strip().rstrip("/"),
        "model": env_text(f"{prefix}_MODEL").strip(),
        "api_key": env_text(f"{prefix}_API_KEY").strip(),
    }


@dataclass(frozen=True)
class Settings:
    backend: str
    research_engine: str
    report_engine: str
    neo4j_uri: str
    temporal_address: str
    temporal_namespace: str
    temporal_task_queue: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            backend=env_text("ETHNOMED_BACKEND", "neo4j"),
            research_engine=env_text("ETHNOMED_RESEARCH_ENGINE", "offline"),
            report_engine=env_text("ETHNOMED_REPORT_ENGINE", "deterministic"),
            temporal_address=env_text("ETHNOMED_TEMPORAL_ADDRESS", "127.0.0.1:7233").strip(),
            temporal_namespace=env_text("ETHNOMED_TEMPORAL_NAMESPACE", "default").strip(),
            temporal_task_queue=env_text("ETHNOMED_TEMPORAL_TASK_QUEUE", "ethnomed-reports-v1").strip(),
            neo4j_uri=env_text("NEO4J_URI", "bolt://127.0.0.1:17687"),
        )

    def validate(self) -> None:
        if self.backend not in {"neo4j", "sqlite-baseline"}:
            raise ValueError("Invalid ETHNOMED_BACKEND configuration")
        if self.research_engine not in {"offline", "pydanticai"}:
            raise ValueError("Invalid ETHNOMED_RESEARCH_ENGINE configuration")
        if self.report_engine not in {"deterministic", "temporal"}:
            raise ValueError("Invalid ETHNOMED_REPORT_ENGINE configuration")
        if self.report_engine == "temporal" and not all(
            (self.temporal_address, self.temporal_namespace, self.temporal_task_queue)
        ):
            raise ValueError("Temporal address, namespace, and task queue are required")
        if self.backend == "neo4j":
            try:
                uri = urlsplit(self.neo4j_uri)
                valid = (
                    uri.hostname
                    and uri.port != 0
                    and uri.scheme
                    in {
                        "bolt",
                        "bolt+s",
                        "bolt+ssc",
                        "neo4j",
                        "neo4j+s",
                        "neo4j+ssc",
                    }
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Invalid NEO4J_URI configuration")
