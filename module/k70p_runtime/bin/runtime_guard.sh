#!/system/bin/sh
# Lean thermal-aware runtime governor for Redmi K70 Pro (SM8650)

MODDIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DATA_DIR="$MODDIR/data"
PROFILES_FILE="$DATA_DIR/profiles.json"
STATE_FILE="$DATA_DIR/runtime_state.json"
PID_FILE="$DATA_DIR/guard.pid"
RELOAD_FLAG="$DATA_DIR/.reload"

RELOAD=1
RUNNING=1
LAST_MTIME=""
GAME_LIST=""
ACTIVE_MODE="auto"
MODULE_ID="k70p_runtime"
SCHEMA_VERSION="1.0.0"
CURRENT_STAGE="daily"
LAST_APPLIED_KEY=""
LAST_ERROR="null"
LOADED_CFG_VARS=""
SAN_PKG=""

parse_profiles() {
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
    function san(s) {
        gsub(/[^A-Za-z0-9_]/, "_", s)
        return s
    }
    BEGIN { depth = 0; in_games_arr = 0; schema_v = ""; mod_id = ""; act_mode = "" }
    {
        line = trim($0)
        if (line == "" || line == "{" || line == "}") {
            if (line == "}" && depth > 0) depth--
            next
        }
        if (line == "}," || line == "]") {
            if (line == "},") { if (depth > 0) depth-- }
            if (line == "]") in_games_arr = 0
            next
        }
        if (line == "],") { in_games_arr = 0; next }

        if (in_games_arr == 1) {
            sub(/,$/, "", line)
            pkg = unquote(line)
            if (pkg != "") printf "GAME|%s\n", pkg
            next
        }

        colon = index(line, ":")
        if (colon == 0) next
        key = unquote(substr(line, 1, colon - 1))
        val = trim(substr(line, colon + 1))

        if (val == "{") {
            depth++
            stack[depth] = key
            next
        }
        if (val == "{}" || val == "{},") {
            next
        }
        if (val == "[") {
            if (depth == 0 && key == "game_packages") in_games_arr = 1
            next
        }
        if (val == "[]" || val == "[],") {
            next
        }

        sub(/,$/, "", val)
        val = unquote(val)
        if (val == "") val = "none"

        if (depth == 0) {
            if (key == "schema_version") schema_v = val
            else if (key == "module_id") mod_id = val
            else if (key == "active_mode") act_mode = val
        } else if (depth == 1 && stack[1] == "sysfs_paths") {
            printf "PATH|%s|%s\n", san(key), val
        } else if (depth == 1 && stack[1] == "baseline") {
            printf "BASE|%s|%s\n", san(key), val
        } else if (depth == 1 && stack[1] == "daily") {
            printf "DAILY|%s|%s\n", san(key), val
        } else if (depth == 2 && stack[1] == "modes") {
            printf "MODEVAL|%s|%s|%s\n", san(stack[2]), san(key), val
        } else if (depth == 3 && stack[1] == "modes" && stack[3] == "emergency_fallback") {
            printf "MODEFB|%s|%s|%s\n", san(stack[2]), san(key), val
        } else if (depth == 4 && stack[1] == "modes" && stack[3] == "stages") {
            printf "STAGE|%s|%s|%s|%s\n", san(stack[2]), san(stack[4]), san(key), val
        } else if (depth == 2 && stack[1] == "games") {
            printf "GAMEOVR|%s|%s|%s\n", san(stack[2]), san(key), val
        }
    }
    END {
        if (schema_v == "") schema_v = "1.0.0"
        if (mod_id == "") mod_id = "k70p_runtime"
        if (act_mode == "") act_mode = "auto"
        printf "META|%s|%s|%s\n", schema_v, mod_id, act_mode
    }' "$PROFILES_FILE"
}

sanitize_pkg_ident() {
    old_ifs=$IFS
    IFS='.-'
    set -f
    set -- $1
    IFS='_'
    SAN_PKG="$*"
    IFS=$old_ifs
    set +f
}

set_cfg_var() {
    var_name="$1"
    var_val="$2"
    case "$var_name" in
        ''|*[!A-Za-z0-9_]*)
            return 1
            ;;
        *)
            eval "$var_name=\$var_val"
            LOADED_CFG_VARS="$LOADED_CFG_VARS $var_name"
            return 0
            ;;
    esac
}

get_cfg_var() {
    var_name="$1"
    case "$var_name" in
        ''|*[!A-Za-z0-9_]*)
            printf ''
            return 1
            ;;
        *)
            eval "printf '%s' \"\${$var_name:-}\""
            return 0
            ;;
    esac
}

get_file_mtime() {
    if [ ! -f "$1" ]; then
        printf ''
        return 1
    fi
    mt=$(stat -c %Y "$1" 2>/dev/null)
    if [ -n "$mt" ]; then
        printf '%s' "$mt"
        return 0
    fi
    ls -l "$1" 2>/dev/null | awk '{print $6 "_" $7 "_" $8}'
}

load_profiles() {
    if [ ! -f "$PROFILES_FILE" ]; then
        LAST_ERROR="profiles.json missing"
        return 1
    fi

    tmp_parsed="$DATA_DIR/.parsed.$$"
    parse_profiles > "$tmp_parsed" 2>/dev/null
    if [ ! -s "$tmp_parsed" ]; then
        rm -f "$tmp_parsed"
        LAST_ERROR="failed to parse profiles.json"
        return 1
    fi

    for old_var in $LOADED_CFG_VARS; do
        unset "$old_var" 2>/dev/null || true
    done
    LOADED_CFG_VARS=""
    GAME_LIST=" "
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        old_ifs=$IFS
        IFS='|'
        set -f
        set -- $line
        IFS=$old_ifs
        set +f

        rec_type="$1"
        case "$rec_type" in
            META)
                SCHEMA_VERSION="${2:-1.0.0}"
                MODULE_ID="${3:-k70p_runtime}"
                ACTIVE_MODE="${4:-auto}"
                ;;
            GAME)
                [ -n "$2" ] && GAME_LIST="${GAME_LIST}${2} "
                ;;
            PATH)
                set_cfg_var "CFG_PATH_${2}" "$3"
                ;;
            BASE)
                set_cfg_var "CFG_BASE_${2}" "$3"
                ;;
            DAILY)
                set_cfg_var "CFG_DAILY_${2}" "$3"
                ;;
            MODEVAL)
                set_cfg_var "CFG_MODEVAL_${2}_${3}" "$4"
                ;;
            MODEFB)
                set_cfg_var "CFG_MODEFB_${2}_${3}" "$4"
                ;;
            STAGE)
                set_cfg_var "CFG_STAGE_${2}_${3}_${4}" "$5"
                ;;
            GAMEOVR)
                set_cfg_var "CFG_GAMEOVR_${2}_${3}" "$4"
                ;;
        esac
    done < "$tmp_parsed"

    rm -f "$tmp_parsed"
    LAST_MTIME=$(get_file_mtime "$PROFILES_FILE")
    rm -f "$RELOAD_FLAG" 2>/dev/null || true
    RELOAD=0
    LAST_APPLIED_KEY=""
    LAST_ERROR="null"
    return 0
}

write_sysfs() {
    target_path="$1"
    target_val="$2"
    [ -z "$target_path" ] && return 0
    [ "$target_path" = "none" ] && return 0
    [ -z "$target_val" ] && return 0
    [ "$target_val" = "none" ] && return 0
    [ -w "$target_path" ] || return 0
    cur_val=$(cat "$target_path" 2>/dev/null)
    if [ "$cur_val" != "$target_val" ]; then
        printf '%s' "$target_val" > "$target_path" 2>/dev/null || true
    fi
}

ensure_all_cores_online() {
    for cpu_idx in 0 1 2 3 4 5 6 7; do
        write_sysfs "/sys/devices/system/cpu/cpu${cpu_idx}/online" "1"
    done
}

min_int() {
    a="$1"
    b="$2"
    if [ -z "$a" ] || [ "$a" = "none" ]; then
        printf '%s' "$b"
        return 0
    fi
    if [ -z "$b" ] || [ "$b" = "none" ]; then
        printf '%s' "$a"
        return 0
    fi
    if [ "$a" -lt "$b" ] 2>/dev/null; then
        printf '%s' "$a"
    else
        printf '%s' "$b"
    fi
}

max_int() {
    a="$1"
    b="$2"
    if [ -z "$a" ] || [ "$a" = "none" ]; then
        printf '%s' "$b"
        return 0
    fi
    if [ -z "$b" ] || [ "$b" = "none" ]; then
        printf '%s' "$a"
        return 0
    fi
    if [ "$a" -gt "$b" ] 2>/dev/null; then
        printf '%s' "$a"
    else
        printf '%s' "$b"
    fi
}

apply_profile_prefix() {
    prefix="$1"
    game_pkg="${2:-none}"

    for pol in p0 p2 p5 p7; do
        min_v=$(get_cfg_var "${prefix}${pol}_min")
        [ -z "$min_v" ] && min_v=$(get_cfg_var "CFG_DAILY_${pol}_min")
        [ -z "$min_v" ] && min_v=$(get_cfg_var "CFG_BASE_${pol}_min")
        max_v=$(get_cfg_var "${prefix}${pol}_max")
        [ -z "$max_v" ] && max_v=$(get_cfg_var "CFG_DAILY_${pol}_max")
        write_sysfs "$(get_cfg_var "CFG_PATH_${pol}_min")" "$min_v"
        write_sysfs "$(get_cfg_var "CFG_PATH_${pol}_max")" "$max_v"
    done

    gpu_min=$(get_cfg_var "${prefix}gpu_min_pwrlevel")
    [ -z "$gpu_min" ] && gpu_min=$(get_cfg_var "CFG_BASE_gpu_min_pwrlevel")
    gpu_max=$(get_cfg_var "${prefix}gpu_max_pwrlevel")
    [ -z "$gpu_max" ] && gpu_max=$(get_cfg_var "CFG_BASE_gpu_max_pwrlevel")
    gpu_bus=$(get_cfg_var "${prefix}gpu_bus_split")
    [ -z "$gpu_bus" ] && gpu_bus=$(get_cfg_var "CFG_DAILY_gpu_bus_split")
    [ -z "$gpu_bus" ] && gpu_bus=$(get_cfg_var "CFG_BASE_gpu_bus_split")

    uclamp_min=$(get_cfg_var "${prefix}uclamp_top_min")
    uclamp_max=$(get_cfg_var "${prefix}uclamp_top_max")

    if [ "$game_pkg" != "none" ] && [ "$prefix" != "CFG_BASE_" ]; then
        sanitize_pkg_ident "$game_pkg"
        pg="$SAN_PKG"
        ovr_p7=$(get_cfg_var "CFG_GAMEOVR_${pg}_p7_max")
        if [ -n "$ovr_p7" ] && [ "$ovr_p7" != "none" ]; then
            cur_p7=$(get_cfg_var "${prefix}p7_max")
            clamped_p7=$(min_int "$cur_p7" "$ovr_p7")
            write_sysfs "$(get_cfg_var "CFG_PATH_p7_max")" "$clamped_p7"
        fi
        ovr_gpu=$(get_cfg_var "CFG_GAMEOVR_${pg}_gpu_max_pwrlevel")
        if [ -n "$ovr_gpu" ] && [ "$ovr_gpu" != "none" ]; then
            gpu_max=$(max_int "$gpu_max" "$ovr_gpu")
        fi
        ovr_uclamp=$(get_cfg_var "CFG_GAMEOVR_${pg}_uclamp_top_min")
        if [ -n "$ovr_uclamp" ] && [ "$ovr_uclamp" != "none" ]; then
            if [ "$uclamp_min" != "0.00" ] && [ "$uclamp_min" != "0" ]; then
                uclamp_min="$ovr_uclamp"
            fi
        fi
    fi

    write_sysfs "$(get_cfg_var "CFG_PATH_gpu_min_pwrlevel")" "$gpu_min"
    write_sysfs "$(get_cfg_var "CFG_PATH_gpu_max_pwrlevel")" "$gpu_max"
    write_sysfs "$(get_cfg_var "CFG_PATH_gpu_bus_split")" "$gpu_bus"
    write_sysfs "$(get_cfg_var "CFG_PATH_uclamp_top_min")" "$uclamp_min"
    write_sysfs "$(get_cfg_var "CFG_PATH_uclamp_top_max")" "$uclamp_max"

    vm_swap=$(get_cfg_var "${prefix}vm_swappiness")
    vm_vfs=$(get_cfg_var "${prefix}vm_vfs_cache_pressure")
    write_sysfs "$(get_cfg_var "CFG_PATH_vm_swappiness")" "$vm_swap"
    write_sysfs "$(get_cfg_var "CFG_PATH_vm_vfs_cache_pressure")" "$vm_vfs"

    w_up=$(get_cfg_var "${prefix}walt_up_rate_us")
    w_down=$(get_cfg_var "${prefix}walt_down_rate_us")
    w_hispeed=$(get_cfg_var "${prefix}walt_hispeed_load")
    for pol in p0 p2 p5 p7; do
        write_sysfs "$(get_cfg_var "CFG_PATH_walt_${pol}_up")" "$w_up"
        write_sysfs "$(get_cfg_var "CFG_PATH_walt_${pol}_down")" "$w_down"
        write_sysfs "$(get_cfg_var "CFG_PATH_walt_${pol}_hispeed")" "$w_hispeed"
    done
}

apply_stock_baseline() {
    ensure_all_cores_online
    apply_profile_prefix "CFG_BASE_" "none"
}

restore_dfps_baseline() {
    write_sysfs "$(get_cfg_var "CFG_PATH_dfps_enable")" "$(get_cfg_var "CFG_BASE_dfps_enable")"
}

read_temp_c() {
    t_path="$1"
    t_scale="$2"
    if [ -z "$t_path" ] || [ "$t_path" = "none" ] || [ ! -r "$t_path" ]; then
        printf 'null'
        return 0
    fi
    raw_val=$(cat "$t_path" 2>/dev/null)
    if [ -z "$raw_val" ]; then
        printf 'null'
        return 0
    fi
    [ -z "$t_scale" ] || [ "$t_scale" = "none" ] && t_scale="0.001"
    awk -v raw_str="$raw_val" -v scale_str="$t_scale" '
    BEGIN {
        gsub(/^[ \t\r\n]+|[ \t\r\n]+$/, "", raw_str)
        if (raw_str !~ /^-?[0-9]+(\.[0-9]+)?$/) {
            print "null"
            exit
        }
        raw = raw_str + 0
        scale = (scale_str ~ /^[0-9]+(\.[0-9]+)?$/) ? (scale_str + 0) : 0.001
        if (scale <= 0) scale = 0.001
        if (raw <= -999 || raw == 0) {
            print "null"
            exit
        }
        val = raw * scale
        if (val > 200) {
            val = raw / 1000.0
        }
        if (val <= 0 || val >= 120) {
            print "null"
            exit
        }
        printf "%.1f", val
    }'
}

is_screen_on() {
    pwr_out=$(dumpsys power 2>/dev/null)
    if [ -z "$pwr_out" ]; then
        return 0
    fi
    res=$(printf '%s\n' "$pwr_out" | awk '
    BEGIN { state = -1 }
    /mWakefulness=Asleep|mWakefulness=Dozing|Display Power: state=OFF|Display Power: state=DOZE/ {
        state = 0
        exit
    }
    /mWakefulness=Awake|Display Power: state=ON/ {
        state = 1
    }
    END { print state }')
    if [ "$res" = "0" ]; then
        return 1
    fi
    return 0
}

get_foreground_pkg() {
    act_out=$(dumpsys activity activities 2>/dev/null)
    pkg=""
    if [ -n "$act_out" ]; then
        pkg=$(printf '%s\n' "$act_out" | awk '
        BEGIN { top_pkg = ""; resumed_pkg = "" }
        /topResumedActivity=/ {
            if (top_pkg == "" && match($0, /[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+\//)) {
                top_pkg = substr($0, RSTART, RLENGTH - 1)
            }
        }
        /mResumedActivity=|ResumedActivity:/ {
            if (resumed_pkg == "" && match($0, /[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+\//)) {
                resumed_pkg = substr($0, RSTART, RLENGTH - 1)
            }
        }
        END {
            if (top_pkg != "") print top_pkg
            else if (resumed_pkg != "") print resumed_pkg
        }')
    fi
    if [ -z "$pkg" ]; then
        win_out=$(dumpsys window displays 2>/dev/null)
        if [ -n "$win_out" ]; then
            pkg=$(printf '%s\n' "$win_out" | awk '
            BEGIN { cur_pkg = ""; focus_pkg = "" }
            /mCurrentFocus=/ {
                if (cur_pkg == "" && match($0, /[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+\//)) {
                    cur_pkg = substr($0, RSTART, RLENGTH - 1)
                }
            }
            /mFocusedApp=/ {
                if (focus_pkg == "" && match($0, /[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+\//)) {
                    focus_pkg = substr($0, RSTART, RLENGTH - 1)
                }
            }
            END {
                if (cur_pkg != "") print cur_pkg
                else if (focus_pkg != "") print focus_pkg
            }')
        fi
    fi
    if [ -z "$pkg" ]; then
        printf 'none'
    else
        printf '%s' "$pkg"
    fi
}

is_game_package() {
    case "$GAME_LIST" in
        *" $1 "*) return 0 ;;
        *) return 1 ;;
    esac
}

eval_auto_stage() {
    cur="$1"
    t_batt="$2"

    s1_enter="${CFG_STAGE_auto_stage_1_sweetspot_enter_temp_c:-41.0}"
    s1_rec="${CFG_STAGE_auto_stage_1_sweetspot_recover_temp_c:-39.8}"
    s2_enter="${CFG_STAGE_auto_stage_2_sustained_enter_temp_c:-43.2}"
    s2_rec="${CFG_STAGE_auto_stage_2_sustained_recover_temp_c:-42.0}"
    s3_enter="${CFG_STAGE_auto_stage_3_safety_enter_temp_c:-45.2}"
    s3_rec="${CFG_STAGE_auto_stage_3_safety_recover_temp_c:-43.5}"

    awk -v cur="$cur" -v tb="$t_batt" \
        -v s1e="$s1_enter" -v s1r="$s1_rec" \
        -v s2e="$s2_enter" -v s2r="$s2_rec" \
        -v s3e="$s3_enter" -v s3r="$s3_rec" '
    BEGIN {
        if (tb == "null" || tb == "") {
            if (cur == "stage_0_burst" || cur == "stage_1_sweetspot" || cur == "stage_2_sustained" || cur == "stage_3_safety") {
                print cur
            } else {
                print "stage_0_burst"
            }
            exit
        }
        t = tb + 0
        if (cur == "stage_3_safety") {
            if (t < (s3r + 0)) {
                if (t < (s1r + 0)) print "stage_0_burst"
                else if (t < (s2r + 0)) print "stage_1_sweetspot"
                else print "stage_2_sustained"
            } else {
                print "stage_3_safety"
            }
        } else if (cur == "stage_2_sustained") {
            if (t >= (s3e + 0)) print "stage_3_safety"
            else if (t < (s2r + 0)) {
                if (t < (s1r + 0)) print "stage_0_burst"
                else print "stage_1_sweetspot"
            } else print "stage_2_sustained"
        } else if (cur == "stage_1_sweetspot") {
            if (t >= (s3e + 0)) print "stage_3_safety"
            else if (t >= (s2e + 0)) print "stage_2_sustained"
            else if (t < (s1r + 0)) print "stage_0_burst"
            else print "stage_1_sweetspot"
        } else {
            if (t >= (s3e + 0)) print "stage_3_safety"
            else if (t >= (s2e + 0)) print "stage_2_sustained"
            else if (t >= (s1e + 0)) print "stage_1_sweetspot"
            else print "stage_0_burst"
        }
    }'
}

eval_tec_stage() {
    cur="$1"
    t_batt="$2"
    t_soc="$3"

    eb="${CFG_MODEVAL_tec_cooler_emergency_batt_c:-46.5}"
    rb="${CFG_MODEVAL_tec_cooler_recover_batt_c:-44.0}"
    es="${CFG_MODEVAL_tec_cooler_emergency_soc_c:-92.0}"
    rs="${CFG_MODEVAL_tec_cooler_recover_soc_c:-84.0}"

    awk -v cur="$cur" -v tb="$t_batt" -v ts="$t_soc" \
        -v eb="$eb" -v rb="$rb" -v es="$es" -v rs="$rs" '
    BEGIN {
        batt_hot = (tb != "null" && tb != "" && (tb + 0) >= (eb + 0))
        soc_hot = (ts != "null" && ts != "" && (ts + 0) >= (es + 0))
        if (batt_hot || soc_hot) {
            print "tec_emergency_fallback"
            exit
        }
        if (cur == "tec_emergency_fallback") {
            batt_cool = (tb == "null" || tb == "" || (tb + 0) < (rb + 0))
            soc_cool = (ts == "null" || ts == "" || (ts + 0) < (rs + 0))
            if (batt_cool && soc_cool) print "tec_cooler"
            else print "tec_emergency_fallback"
        } else {
            print "tec_cooler"
        }
    }'
}

eval_cool_stage() {
    cur="$1"
    t_batt="$2"

    c2_enter="${CFG_STAGE_cool_stage_2_cool_cap_enter_temp_c:-41.5}"
    c2_rec="${CFG_STAGE_cool_stage_2_cool_cap_recover_temp_c:-40.0}"

    awk -v cur="$cur" -v tb="$t_batt" -v c2e="$c2_enter" -v c2r="$c2_rec" '
    BEGIN {
        if (tb == "null" || tb == "") {
            if (cur == "stage_1_cool" || cur == "stage_2_cool_cap") print cur
            else print "stage_1_cool"
            exit
        }
        t = tb + 0
        if (cur == "stage_2_cool_cap") {
            if (t < (c2r + 0)) print "stage_1_cool"
            else print "stage_2_cool_cap"
        } else {
            if (t >= (c2e + 0)) print "stage_2_cool_cap"
            else print "stage_1_cool"
        }
    }'
}

write_runtime_state() {
    st_pid="$1"
    st_screen="$2"
    st_mode="$3"
    st_pkg="$4"
    st_is_game="$5"
    st_stage="$6"
    st_tb="$7"
    st_ts="$8"
    st_tsoc="$9"

    mkdir -p "$DATA_DIR"
    now_ts=$(date +%s 2>/dev/null)
    [ -z "$now_ts" ] && now_ts=0
    tmp_state="$STATE_FILE.tmp.$$"

    if [ "$LAST_ERROR" = "null" ] || [ -z "$LAST_ERROR" ]; then
        err_json="null"
    else
        esc_err=$(printf '%s' "$LAST_ERROR" | tr '"' "'")
        err_json="\"$esc_err\""
    fi

    esc_pkg=$(printf '%s' "$st_pkg" | tr '"' "'")

    printf '{\n' > "$tmp_state"
    printf '  "schema_version": "%s",\n' "$SCHEMA_VERSION" >> "$tmp_state"
    printf '  "daemon_pid": %s,\n' "$st_pid" >> "$tmp_state"
    printf '  "timestamp": %s,\n' "$now_ts" >> "$tmp_state"
    printf '  "screen_on": %s,\n' "$st_screen" >> "$tmp_state"
    printf '  "active_mode": "%s",\n' "$st_mode" >> "$tmp_state"
    printf '  "foreground_pkg": "%s",\n' "$esc_pkg" >> "$tmp_state"
    printf '  "is_game": %s,\n' "$st_is_game" >> "$tmp_state"
    printf '  "active_stage": "%s",\n' "$st_stage" >> "$tmp_state"
    printf '  "t_batt_c": %s,\n' "$st_tb" >> "$tmp_state"
    printf '  "t_skin_c": %s,\n' "$st_ts" >> "$tmp_state"
    printf '  "t_soc_c": %s,\n' "$st_tsoc" >> "$tmp_state"
    printf '  "last_error": %s\n' "$err_json" >> "$tmp_state"
    printf '}\n' >> "$tmp_state"

    chmod 644 "$tmp_state" 2>/dev/null || true
    mv -f "$tmp_state" "$STATE_FILE"
}

interruptible_sleep() {
    sec="$1"
    sleep "$sec" &
    sleep_pid=$!
    wait "$sleep_pid" 2>/dev/null || true
    kill "$sleep_pid" 2>/dev/null || true
}

case "${1:-}" in
    --reset-stock)
        load_profiles || true
        apply_stock_baseline
        live_pid=0
        if [ -f "$PID_FILE" ]; then
            p=$(cat "$PID_FILE" 2>/dev/null)
            case "$p" in
                ''|*[!0-9]*) ;;
                *) kill -0 "$p" 2>/dev/null && live_pid="$p" ;;
            esac
        fi
        write_runtime_state "$live_pid" "true" "stock" "none" "false" "stock" "null" "null" "null"
        exit 0
        ;;
    --uninstall-restore)
        load_profiles || true
        apply_stock_baseline
        restore_dfps_baseline
        exit 0
        ;;
    --status)
        if [ -f "$STATE_FILE" ]; then
            cat "$STATE_FILE"
            exit 0
        fi
        printf '{"schema_version":"1.0.0","active_stage":"unknown","daemon_pid":0}\n'
        exit 1
        ;;
esac

mkdir -p "$DATA_DIR"
tmp_pid="$PID_FILE.tmp.$$"
printf '%s\n' "$$" > "$tmp_pid"
chmod 644 "$tmp_pid" 2>/dev/null || true
mv -f "$tmp_pid" "$PID_FILE"

trap 'RELOAD=1' HUP
trap 'RUNNING=0' TERM INT

while [ "$RUNNING" -eq 1 ]; do
    cur_mtime=$(get_file_mtime "$PROFILES_FILE")
    if [ "$RELOAD" -eq 1 ] || [ -f "$RELOAD_FLAG" ] || [ "$cur_mtime" != "$LAST_MTIME" ]; then
        load_profiles || true
    fi

    if ! is_screen_on; then
        if [ "$LAST_APPLIED_KEY" != "screen_off|$ACTIVE_MODE" ]; then
            CURRENT_STAGE="screen_off"
            LAST_APPLIED_KEY="screen_off|$ACTIVE_MODE"
            write_runtime_state "$$" "false" "$ACTIVE_MODE" "none" "false" "screen_off" "null" "null" "null"
        fi
        interruptible_sleep 14
        continue
    fi

    t_batt=$(read_temp_c "${CFG_PATH_batt_temp:-}" "${CFG_PATH_batt_scale:-0.001}")
    t_skin=$(read_temp_c "${CFG_PATH_skin_temp:-}" "${CFG_PATH_skin_scale:-0.001}")
    t_soc=$(read_temp_c "${CFG_PATH_soc_temp:-}" "${CFG_PATH_soc_scale:-0.001}")

    fg_pkg=$(get_foreground_pkg)
    if [ "$fg_pkg" != "none" ] && is_game_package "$fg_pkg"; then
        in_game="true"
    else
        in_game="false"
    fi

    if [ "$ACTIVE_MODE" = "stock" ]; then
        CURRENT_STAGE="stock"
        applied_key="stock|$fg_pkg"
        if [ "$LAST_APPLIED_KEY" != "$applied_key" ]; then
            apply_stock_baseline
            LAST_APPLIED_KEY="$applied_key"
        fi
    elif [ "$in_game" = "false" ]; then
        CURRENT_STAGE="daily"
        applied_key="daily"
        if [ "$LAST_APPLIED_KEY" != "$applied_key" ]; then
            ensure_all_cores_online
            apply_profile_prefix "CFG_DAILY_" "none"
            LAST_APPLIED_KEY="$applied_key"
        fi
    else
        ensure_all_cores_online
        eff_mode="$ACTIVE_MODE"
        case "$eff_mode" in
            auto)
                CURRENT_STAGE=$(eval_auto_stage "$CURRENT_STAGE" "$t_batt")
                applied_key="auto|$CURRENT_STAGE|$fg_pkg"
                if [ "$LAST_APPLIED_KEY" != "$applied_key" ]; then
                    apply_profile_prefix "CFG_STAGE_auto_${CURRENT_STAGE}_" "$fg_pkg"
                    LAST_APPLIED_KEY="$applied_key"
                fi
                ;;
            tec_cooler)
                CURRENT_STAGE=$(eval_tec_stage "$CURRENT_STAGE" "$t_batt" "$t_soc")
                applied_key="tec_cooler|$CURRENT_STAGE|$fg_pkg"
                if [ "$LAST_APPLIED_KEY" != "$applied_key" ]; then
                    if [ "$CURRENT_STAGE" = "tec_emergency_fallback" ]; then
                        apply_profile_prefix "CFG_MODEFB_tec_cooler_" "$fg_pkg"
                    else
                        apply_profile_prefix "CFG_MODEVAL_tec_cooler_" "$fg_pkg"
                    fi
                    LAST_APPLIED_KEY="$applied_key"
                fi
                ;;
            cool)
                CURRENT_STAGE=$(eval_cool_stage "$CURRENT_STAGE" "$t_batt")
                applied_key="cool|$CURRENT_STAGE|$fg_pkg"
                if [ "$LAST_APPLIED_KEY" != "$applied_key" ]; then
                    apply_profile_prefix "CFG_STAGE_cool_${CURRENT_STAGE}_" "$fg_pkg"
                    LAST_APPLIED_KEY="$applied_key"
                fi
                ;;
            *)
                CURRENT_STAGE="daily"
                apply_profile_prefix "CFG_DAILY_" "none"
                ;;
        esac
    fi

    write_runtime_state "$$" "true" "$ACTIVE_MODE" "$fg_pkg" "$in_game" "$CURRENT_STAGE" "$t_batt" "$t_skin" "$t_soc"
    interruptible_sleep 2
done

rm -f "$PID_FILE" 2>/dev/null || true
exit 0
