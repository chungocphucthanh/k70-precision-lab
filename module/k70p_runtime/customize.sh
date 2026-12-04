#!/system/bin/sh
# APatch / KernelSU module installer script for k70p_runtime

MODID="k70p_runtime"
if [ -z "$MODPATH" ]; then
    MODPATH=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
fi
if [ -z "$NVBASE" ]; then
    NVBASE="/data/adb"
fi

if ! command -v ui_print >/dev/null 2>&1; then
    ui_print() {
        printf '%s\n' "$1"
    }
fi

if ! command -v set_perm >/dev/null 2>&1; then
    set_perm() {
        chown "$2:$3" "$1" 2>/dev/null || true
        chmod "$4" "$1" 2>/dev/null || true
    }
fi

if ! command -v set_perm_recursive >/dev/null 2>&1; then
    set_perm_recursive() {
        find "$1" -type d 2>/dev/null | while IFS= read -r d; do
            chown "$2:$3" "$d" 2>/dev/null || true
            chmod "$4" "$d" 2>/dev/null || true
        done
        find "$1" -type f 2>/dev/null | while IFS= read -r f; do
            chown "$2:$3" "$f" 2>/dev/null || true
            chmod "$5" "$f" 2>/dev/null || true
        done
    }
fi

ui_print "- Installing K70P Precision Runtime ($MODID)"

mkdir -p "$MODPATH/bin" "$MODPATH/data" "$MODPATH/webroot"

EXISTING_PROFILES=""
for candidate in \
    "$NVBASE/modules/$MODID/data/profiles.json" \
    "$NVBASE/ap/modules/$MODID/data/profiles.json"
do
    if [ -s "$candidate" ]; then
        EXISTING_PROFILES="$candidate"
        break
    fi
done

if [ -n "$EXISTING_PROFILES" ]; then
    cp -f "$EXISTING_PROFILES" "$MODPATH/data/profiles.json"
    ui_print "- Preserved existing profiles.json from $EXISTING_PROFILES"
else
    ui_print "- Seeded default K70P SM8650 profiles.json"
fi

set_perm_recursive "$MODPATH" 0 0 0755 0644
set_perm "$MODPATH/customize.sh" 0 0 0755
set_perm "$MODPATH/service.sh" 0 0 0755
set_perm "$MODPATH/action.sh" 0 0 0755
set_perm "$MODPATH/uninstall.sh" 0 0 0755
set_perm "$MODPATH/bin/runtime_guard.sh" 0 0 0755
set_perm "$MODPATH/data/profiles.json" 0 0 0644
set_perm_recursive "$MODPATH/webroot" 0 0 0755 0644

ui_print "- K70P Precision Runtime installed cleanly"
