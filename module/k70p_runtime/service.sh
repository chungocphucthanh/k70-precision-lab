#!/system/bin/sh
# Boot service launcher for k70p_runtime

MODDIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATA_DIR="$MODDIR/data"
PID_FILE="$DATA_DIR/guard.pid"
GUARD_SCRIPT="$MODDIR/bin/runtime_guard.sh"

while [ "$(getprop sys.boot_completed 2>/dev/null)" != "1" ]; do
    sleep 2
done

mkdir -p "$DATA_DIR"

if [ -f "$PID_FILE" ]; then
    old_pid=$(cat "$PID_FILE" 2>/dev/null)
    case "$old_pid" in
        ''|*[!0-9]*)
            rm -f "$PID_FILE"
            ;;
        *)
            if kill -0 "$old_pid" 2>/dev/null; then
                exit 0
            fi
            rm -f "$PID_FILE"
            ;;
    esac
fi

if [ -f "$GUARD_SCRIPT" ]; then
    nohup sh "$GUARD_SCRIPT" >/dev/null 2>&1 &
fi

exit 0
