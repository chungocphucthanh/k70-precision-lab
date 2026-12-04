#!/system/bin/sh
# Action & CLI controller for k70p_runtime

MODDIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATA_DIR="$MODDIR/data"
PROFILES_FILE="$DATA_DIR/profiles.json"
STATE_FILE="$DATA_DIR/runtime_state.json"
PID_FILE="$DATA_DIR/guard.pid"
RELOAD_FLAG="$DATA_DIR/.reload"
GUARD_SCRIPT="$MODDIR/bin/runtime_guard.sh"

read_active_mode() {
    if [ ! -f "$PROFILES_FILE" ]; then
        printf 'auto\n'
        return 0
    fi
    awk '
    function trim(s) {
        gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", s)
        return s
    }
    function unquote(s) {
        s = trim(s)
        sub(/^"/, "", s)
        sub(/"$/, "", s)
        return s
    }
    BEGIN { depth = 0; found = "" }
    {
        line = trim($0)
        if (line == "" || line == "{" || line == "}") {
            if (line == "}" && depth > 0) depth--
            next
        }
        if (line == "},") {
            if (depth > 0) depth--
            next
        }
        colon = index(line, ":")
        if (colon == 0) next
        key = unquote(substr(line, 1, colon - 1))
        val = trim(substr(line, colon + 1))
        if (val == "{") {
            depth++
            next
        }
        sub(/,$/, "", val)
        val = unquote(val)
        if (depth == 0 && key == "active_mode") {
            found = val
            exit
        }
    }
    END {
        if (found == "") found = "auto"
        printf "%s\n", found
    }' "$PROFILES_FILE"
}

signal_reload() {
    mkdir -p "$DATA_DIR"
    : > "$RELOAD_FLAG"
    chmod 644 "$RELOAD_FLAG" 2>/dev/null || true
    if [ -f "$PID_FILE" ]; then
        pid=$(cat "$PID_FILE" 2>/dev/null)
        case "$pid" in
            ''|*[!0-9]*)
                ;;
            *)
                if kill -0 "$pid" 2>/dev/null; then
                    kill -HUP "$pid" 2>/dev/null || true
                fi
                ;;
        esac
    fi
}

update_active_mode() {
    new_mode="$1"
    if [ ! -f "$PROFILES_FILE" ]; then
        printf 'profiles.json missing: %s\n' "$PROFILES_FILE" >&2
        return 1
    fi
    tmp_file="$PROFILES_FILE.tmp.$$"
    awk -v mode="$new_mode" '
    function trim(s) {
        gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", s)
        return s
    }
    function unquote(s) {
        s = trim(s)
        sub(/^"/, "", s)
        sub(/"$/, "", s)
        return s
    }
    BEGIN { depth = 0; replaced = 0 }
    {
        raw = $0
        sub(/\r$/, "", raw)
        line = trim(raw)
        if (line == "}") {
            if (depth > 0) depth--
            print raw
            next
        }
        if (line == "},") {
            if (depth > 0) depth--
            print raw
            next
        }
        colon = index(line, ":")
        if (colon > 0) {
            key = unquote(substr(line, 1, colon - 1))
            val = trim(substr(line, colon + 1))
            if (val == "{") {
                depth++
                print raw
                next
            }
            if (depth == 0 && key == "active_mode" && replaced == 0) {
                comma = (substr(line, length(line), 1) == ",") ? "," : ""
                printf "  \"active_mode\": \"%s\"%s\n", mode, comma
                replaced = 1
                next
            }
        }
        print raw
    }' "$PROFILES_FILE" > "$tmp_file"
    if [ ! -s "$tmp_file" ]; then
        rm -f "$tmp_file"
        return 1
    fi
    chmod 644 "$tmp_file" 2>/dev/null || true
    mv -f "$tmp_file" "$PROFILES_FILE"
}

validate_mode() {
    case "$1" in
        auto|tec_cooler|cool|stock)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

validate_pkg() {
    case "$1" in
        ''|*[!A-Za-z0-9_.]*)
            return 1
            ;;
        *.*)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

update_game_packages() {
    op="$1"
    pkg="$2"
    if [ ! -f "$PROFILES_FILE" ]; then
        printf 'profiles.json missing: %s\n' "$PROFILES_FILE" >&2
        return 1
    fi
    tmp_file="$PROFILES_FILE.tmp.$$"
    awk -v op="$op" -v target="$pkg" '
    function trim(s) {
        gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", s)
        return s
    }
    function unquote(s) {
        s = trim(s)
        sub(/^"/, "", s)
        sub(/"$/, "", s)
        return s
    }
    BEGIN {
        depth = 0
        in_arr = 0
        arr_comma = ""
        count = 0
    }
    {
        raw = $0
        sub(/\r$/, "", raw)
        line = trim(raw)

        if (in_arr == 1) {
            if (line == "]" || line == "],") {
                arr_comma = (line == "],") ? "," : ""
                if (op == "add") {
                    exists = 0
                    for (i = 1; i <= count; i++) {
                        if (items[i] == target) exists = 1
                    }
                    if (!exists) {
                        count++
                        items[count] = target
                    }
                }
                if (count == 0) {
                    printf "  \"game_packages\": []%s\n", arr_comma
                } else {
                    printf "  \"game_packages\": [\n"
                    for (i = 1; i <= count; i++) {
                        c = (i < count) ? "," : ""
                        printf "    \"%s\"%s\n", items[i], c
                    }
                    printf "  ]%s\n", arr_comma
                }
                in_arr = 0
                next
            }
            sub(/,$/, "", line)
            val = unquote(line)
            if (val != "") {
                if (op == "remove" && val == target) {
                    next
                }
                count++
                items[count] = val
            }
            next
        }

        if (line == "}" || line == "},") {
            if (depth > 0) depth--
            print raw
            next
        }

        colon = index(line, ":")
        if (colon > 0) {
            key = unquote(substr(line, 1, colon - 1))
            val = trim(substr(line, colon + 1))
            if (val == "{") {
                depth++
                print raw
                next
            }
            if (depth == 0 && key == "game_packages") {
                if (val == "[]" || val == "[],") {
                    arr_comma = (val == "[],") ? "," : ""
                    if (op == "add") {
                        printf "  \"game_packages\": [\n"
                        printf "    \"%s\"\n", target
                        printf "  ]%s\n", arr_comma
                    } else {
                        printf "  \"game_packages\": []%s\n", arr_comma
                    }
                    next
                }
                if (val == "[") {
                    in_arr = 1
                    count = 0
                    next
                }
            }
        }
        print raw
    }' "$PROFILES_FILE" > "$tmp_file"
    if [ ! -s "$tmp_file" ]; then
        rm -f "$tmp_file"
        return 1
    fi
    chmod 644 "$tmp_file" 2>/dev/null || true
    mv -f "$tmp_file" "$PROFILES_FILE"
}

print_state() {
    if [ -f "$STATE_FILE" ]; then
        cat "$STATE_FILE"
    else
        printf '{"schema_version":"1.0.0","active_mode":"%s","status":"no_state_file"}\n' "$(read_active_mode)"
    fi
}

cmd="${1:-}"

case "$cmd" in
    "")
        cur_mode=$(read_active_mode)
        case "$cur_mode" in
            auto) next_mode="tec_cooler" ;;
            tec_cooler) next_mode="cool" ;;
            cool) next_mode="stock" ;;
            *) next_mode="auto" ;;
        esac
        update_active_mode "$next_mode" || exit 1
        signal_reload
        if [ "$next_mode" = "stock" ] && [ -f "$GUARD_SCRIPT" ]; then
            sh "$GUARD_SCRIPT" --reset-stock >/dev/null 2>&1 || true
        fi
        printf 'Mode switched: %s -> %s\n' "$cur_mode" "$next_mode"
        print_state
        ;;
    status)
        print_state
        ;;
    set-mode)
        mode="${2:-}"
        if ! validate_mode "$mode"; then
            printf 'Invalid mode: %s (expected: auto, tec_cooler, cool, stock)\n' "$mode" >&2
            exit 1
        fi
        update_active_mode "$mode" || exit 1
        signal_reload
        if [ "$mode" = "stock" ] && [ -f "$GUARD_SCRIPT" ]; then
            sh "$GUARD_SCRIPT" --reset-stock >/dev/null 2>&1 || true
        fi
        printf 'active_mode=%s\n' "$mode"
        ;;
    reset-stock)
        update_active_mode "stock" || exit 1
        signal_reload
        if [ -f "$GUARD_SCRIPT" ]; then
            sh "$GUARD_SCRIPT" --reset-stock || exit 1
        fi
        printf 'active_mode=stock\n'
        ;;
    add-game)
        pkg="${2:-}"
        if ! validate_pkg "$pkg"; then
            printf 'Invalid package name: %s\n' "$pkg" >&2
            exit 1
        fi
        update_game_packages "add" "$pkg" || exit 1
        signal_reload
        printf 'added_game=%s\n' "$pkg"
        ;;
    remove-game)
        pkg="${2:-}"
        if ! validate_pkg "$pkg"; then
            printf 'Invalid package name: %s\n' "$pkg" >&2
            exit 1
        fi
        update_game_packages "remove" "$pkg" || exit 1
        signal_reload
        printf 'removed_game=%s\n' "$pkg"
        ;;
    *)
        printf 'Usage: %s [status | set-mode <mode> | reset-stock | add-game <pkg> | remove-game <pkg>]\n' "$0" >&2
        exit 1
        ;;
esac

exit 0
