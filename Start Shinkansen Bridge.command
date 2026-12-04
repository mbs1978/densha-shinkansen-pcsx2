#!/bin/bash
set -u

SCRIPT_PATH="$0"
if command -v readlink >/dev/null 2>&1; then
  RESOLVED="$(readlink -f "$SCRIPT_PATH" 2>/dev/null || true)"
  if [ -n "$RESOLVED" ]; then
    SCRIPT_PATH="$RESOLVED"
  fi
fi
PROJECT_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd -P)"

PYTHON_BIN=""
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 || true)"; do
  if [ -n "$candidate" ] && [ -x "$candidate" ]; then
    if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
      PYTHON_BIN="$candidate"
      break
    fi
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "Error: Python 3.11+ is required (install via: brew install python)."
  read -r -p "Press Enter to close..."
  exit 1
fi

OJD_BIN=""
for candidate in /usr/local/bin/ojd /opt/homebrew/bin/ojd "$(command -v ojd || true)"; do
  if [ -n "$candidate" ] && [ -x "$candidate" ]; then
    OJD_BIN="$candidate"
    break
  fi
done

cd "$PROJECT_DIR" || exit 1

if ! pgrep -x OpenJoystickDriver >/dev/null 2>&1; then
  echo "Starting OpenJoystickDriver..."
  open -a OpenJoystickDriver
  for _ in $(seq 1 20); do
    if [ -n "$OJD_BIN" ] && "$OJD_BIN" --json access status >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
fi

echo "Starting Densha de GO! Shinkansen -> PCSX2 bridge..."
echo "Keep this window open while playing. Press Ctrl+C to stop."
echo ""

PYTHONPATH="$PROJECT_DIR/src" "$PYTHON_BIN" -m densha_shinkansen bridge -v
status=$?

if [ "$status" -ne 0 ]; then
  echo ""
  echo "Bridge exited with status $status."
  read -r -p "Press Enter to close..."
fi
exit "$status"
