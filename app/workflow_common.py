import hashlib
import json
from typing import Any


class WorkflowError(RuntimeError):
    pass


class WorkflowConflict(WorkflowError):
    pass


def _operation_state(stored: dict[str, Any], workflow: str) -> dict[str, Any]:
    if stored["workflow"] != workflow:
        raise WorkflowError("operation key belongs to a different workflow")
    return stored["state"]


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
