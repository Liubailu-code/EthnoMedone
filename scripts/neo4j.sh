#!/usr/bin/env bash
set -euo pipefail

ACTION="${1:-start}"
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$PROJECT_ROOT/runtime/neo4j-server"
SERVER_DIR="$RUNTIME_DIR/neo4j-community-5.26.34"
AUTH_PATH="$RUNTIME_DIR/local-auth.json"
PROJECT_PYTHON="$PROJECT_ROOT/.venv/bin/python"

if [[ ! -x "$PROJECT_PYTHON" ]]; then
  echo "Missing .venv/bin/python. Run: uv sync --locked --python 3.12 --extra dev" >&2
  exit 1
fi

resolve_java_home() {
  if [[ -n "${JAVA_HOME:-}" && -x "$JAVA_HOME/bin/java" ]]; then
    printf '%s\n' "$JAVA_HOME"
    return 0
  fi
  local candidate
  for candidate in \
    /opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home \
    /opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home \
    /usr/local/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home \
    /usr/local/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home; do
    if [[ -x "$candidate/bin/java" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  if [[ -x /usr/libexec/java_home ]]; then
    local discovered
    if discovered="$(/usr/libexec/java_home -v 17 2>/dev/null || /usr/libexec/java_home -v 21 2>/dev/null)"; then
      if [[ -x "$discovered/bin/java" ]]; then
        printf '%s\n' "$discovered"
        return 0
      fi
    fi
  fi
  echo "Java 17 or 21 is required. Install with: brew install openjdk@17" >&2
  return 1
}

ensure_auth() {
  if [[ ! -f "$AUTH_PATH" ]]; then
    if [[ "$ACTION" == "stop" || "$ACTION" == "status" || "$ACTION" == "env" ]]; then
      echo "Start the local Neo4j instance first (missing $AUTH_PATH)." >&2
      exit 1
    fi
    mkdir -p "$RUNTIME_DIR"
    "$PROJECT_PYTHON" -c "import json,secrets,sys; from pathlib import Path; Path(sys.argv[1]).write_text(json.dumps({'password':secrets.token_urlsafe(32)}),encoding='utf-8')" "$AUTH_PATH"
    chmod 600 "$AUTH_PATH"
  fi
}

read_password() {
  "$PROJECT_PYTHON" -c "import json,sys; print(json.loads(open(sys.argv[1], encoding='utf-8').read())['password'])" "$AUTH_PATH"
}

case "$ACTION" in
  env)
    ensure_auth
    PASSWORD="$(read_password)"
    printf "export NEO4J_URI='bolt://127.0.0.1:17687'\n"
    printf "export NEO4J_USER='neo4j'\n"
    printf "export NEO4J_DATABASE='neo4j'\n"
    printf "export NEO4J_PASSWORD=%q\n" "$PASSWORD"
    exit 0
    ;;
  start|stop|status|console)
    ;;
  *)
    echo "Usage: $0 [start|stop|status|console|env]" >&2
    exit 2
    ;;
esac

if [[ ! -x "$SERVER_DIR/bin/neo4j" ]]; then
  echo "Unix/macOS Neo4j distribution not found at $SERVER_DIR/bin/neo4j" >&2
  exit 1
fi

export JAVA_HOME="$(resolve_java_home)"
export PATH="$JAVA_HOME/bin:$PATH"
export NEO4J_HOME="$SERVER_DIR"

case "$ACTION" in
  start)
    ensure_auth
    "$SERVER_DIR/bin/neo4j" start
    echo "Local Neo4j is starting at bolt://127.0.0.1:17687 (Browser http://127.0.0.1:17474)."
    echo "Load shell credentials via: eval \"\$(./scripts/neo4j.sh env)\""
    ;;
  console)
    ensure_auth
    exec "$SERVER_DIR/bin/neo4j" console
    ;;
  stop)
    "$SERVER_DIR/bin/neo4j" stop
    ;;
  status)
    "$SERVER_DIR/bin/neo4j" status
    ;;
esac
