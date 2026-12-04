#!/system/bin/sh
# Clean uninstaller for k70p_runtime

MODDIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATA_DIR="$MODDIR/data"
PID_FILE="$DATA_DIR/guard.pid"
PROFILES_FILE="$DATA_DIR/profiles.json"
GUARD_SCRIPT="$MODDIR/bin/runtime_guard.sh"

if [ -f "$PID_FILE" ]; then
    pid=$(cat "$PID_FILE" 2>/dev/null)
    case "$pid" in
        ''|*[!0-9]*)
            ;;
        *)
            if kill -0 "$pid" 2>/dev/null; then
                kill -TERM "$pid" 2>/dev/null || true
                tries=0
                while [ "$tries" -lt 3 ]; do
                    if ! kill -0 "$pid" 2>/dev/null; then
                        break
                    fi
                    sleep 1
                    tries=$((tries + 1))
                done
                if kill -0 "$pid" 2>/dev/null; then
                    kill -KILL "$pid" 2>/dev/null || true
                fi
            fi
            ;;
    esac
fi

if [ -f "$PROFILES_FILE" ] && [ -f "$GUARD_SCRIPT" ]; then
    sh "$GUARD_SCRIPT" --uninstall-restore >/dev/null 2>&1 || true
fi

rm -f "$PID_FILE" "$DATA_DIR/runtime_state.json" "$DATA_DIR/.reload" "$DATA_DIR/"*.tmp.* 2>/dev/null || true

exit 0
