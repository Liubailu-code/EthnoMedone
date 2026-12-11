#!/usr/bin/env bash
set -euo pipefail

PORT=8000
BASELINE=0
SYNTHETIC=0
RELOAD=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:?missing port}"
      shift 2
      ;;
    --baseline)
      BASELINE=1
      shift
      ;;
    --synthetic)
      SYNTHETIC=1
      shift
      ;;
    --reload)
      RELOAD=1
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--port 8000] [--baseline] [--synthetic] [--reload]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

PROJECT_PYTHON="$PROJECT_ROOT/.venv/bin/python"
if [[ ! -x "$PROJECT_PYTHON" ]]; then
  echo "Create .venv first: uv sync --locked --python 3.12 --extra dev" >&2
  exit 1
fi

if [[ "$BASELINE" -eq 1 ]]; then
  export ETHNOMED_BACKEND="sqlite-baseline"
  export ETHNOMED_DB="${ETHNOMED_DB:-data/ethnomedone.sqlite}"
  if [[ ! -f "$ETHNOMED_DB" ]]; then
    echo "Run $PROJECT_PYTHON scripts/create_demo.py for the SQLite baseline." >&2
    exit 1
  fi
else
  export ETHNOMED_BACKEND="neo4j"
  "$PROJECT_ROOT/scripts/neo4j.sh" start
  eval "$("$PROJECT_ROOT/scripts/neo4j.sh" env)"

  available=0
  for _ in $(seq 1 45); do
    if "$PROJECT_PYTHON" -c "from app import graph; s=graph.driver().session(); s.run('RETURN 1').consume(); s.close(); graph.close()" >/dev/null 2>&1; then
      available=1
      break
    fi
    sleep 1
  done
  if [[ "$available" -ne 1 ]]; then
    echo "Neo4j did not become ready on bolt://127.0.0.1:17687; inspect runtime/neo4j-server/neo4j-community-5.26.34/logs/." >&2
    exit 1
  fi

  if [[ "$SYNTHETIC" -eq 1 ]]; then
    if [[ ! -f "data/synthetic-demo/versions.json" ]]; then
      "$PROJECT_PYTHON" "$PROJECT_ROOT/scripts/synthetic_demo.py" generate data/synthetic-demo
    fi
    "$PROJECT_PYTHON" "$PROJECT_ROOT/scripts/synthetic_demo.py" install data/synthetic-demo --activate
  fi

  "$PROJECT_PYTHON" -c "from app.graph import status, close; s=status(); print(s['status'], s['data_mode']); close(); raise SystemExit(0 if s['ready'] else 1)"
fi

UVICORN_ARGS=(-m uvicorn app.main:app --host 127.0.0.1 --port "$PORT")
if [[ "$RELOAD" -eq 1 ]]; then
  UVICORN_ARGS+=(--reload)
fi
exec "$PROJECT_PYTHON" "${UVICORN_ARGS[@]}"
