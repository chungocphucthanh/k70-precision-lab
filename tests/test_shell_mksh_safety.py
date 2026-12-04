from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MODULE_DIR = ROOT / "module" / "k70p_runtime"
LAB_DIR = ROOT / "lab"
WEBROOT_APP_JS = MODULE_DIR / "webroot" / "app.js"

SH_FILES = sorted(MODULE_DIR.rglob("*.sh"))

PIPE_GLOB_RE = re.compile(r"\$\{[^}]*(?:%%|%|##|#)[^}]*\|[^}]*\}")
HEREDOC_RE = re.compile(r"<<-?\s*['\"]?[A-Za-z_][A-Za-z0-9_]*|<<<")
EXT_INTERP_RE = re.compile(r"(?<![A-Za-z0-9_./-])(?:jq|python3?|perl|node)\b")


def _strip_single_quoted_awk(text: str) -> str:
    """Remove single-quoted strings (such as awk programs) for shell-token checks."""
    out: list[str] = []
    in_sq = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'" and (i == 0 or text[i - 1] != "\\"):
            in_sq = not in_sq
            out.append(" ")
        elif in_sq:
            out.append("\n" if ch == "\n" else " ")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _strip_all_quotes_and_comments(text: str) -> str:
    """Strip single/double quotes and # comments for unquoted syntax checks."""
    out: list[str] = []
    in_sq = False
    in_dq = False
    in_comment = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
                out.append(ch)
            else:
                out.append(" ")
            i += 1
            continue
        if in_sq:
            if ch == "'":
                in_sq = False
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                in_dq = False
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if ch == "#" and (i == 0 or text[i - 1] in (" ", "\t", "\n", ";")):
            in_comment = True
            out.append(" ")
        elif ch == "'":
            in_sq = True
            out.append(" ")
        elif ch == '"':
            in_dq = True
            out.append(" ")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _find_working_sh() -> str | None:
    candidates = [
        shutil.which("mksh"),
        shutil.which("dash"),
        shutil.which("sh"),
        r"C:\Program Files\Git\bin\sh.exe",
    ]
    for cand in candidates:
        if not cand or not Path(cand).exists():
            continue
        try:
            proc = subprocess.run(
                [cand, "-c", "true"],
                capture_output=True,
                timeout=3,
            )
            if proc.returncode == 0:
                return cand
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def test_expected_module_scripts_exist() -> None:
    expected = {
        MODULE_DIR / "customize.sh",
        MODULE_DIR / "service.sh",
        MODULE_DIR / "action.sh",
        MODULE_DIR / "uninstall.sh",
        MODULE_DIR / "bin" / "runtime_guard.sh",
    }
    assert expected.issubset(set(SH_FILES))


@pytest.mark.parametrize("sh_path", SH_FILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_shell_lf_line_endings_and_shebang(sh_path: Path) -> None:
    raw = sh_path.read_bytes()
    assert b"\r" not in raw, f"CRLF detected in {sh_path}"
    text = raw.decode("utf-8")
    first_line = text.splitlines()[0]
    assert first_line == "#!/system/bin/sh", f"Unexpected shebang in {sh_path}: {first_line!r}"


@pytest.mark.parametrize("sh_path", SH_FILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_shell_no_pipe_globs_heredocs_or_bashisms(sh_path: Path) -> None:
    text = sh_path.read_text(encoding="utf-8")
    no_sq = _strip_single_quoted_awk(text)
    unquoted = _strip_all_quotes_and_comments(text)

    assert not PIPE_GLOB_RE.search(text), f"Forbidden pipe-glob parameter expansion in {sh_path}"
    assert "<<" not in no_sq, f"Forbidden heredoc '<<' in {sh_path}"
    assert not HEREDOC_RE.search(text), f"Forbidden heredoc pattern in {sh_path}"

    # Bashisms check
    assert "[[" not in no_sq, f"Bashism '[[' found in {sh_path}"
    assert re.search(r"(?<!\$)\(\(", unquoted) is None, f"Bashism '((' found in {sh_path}"
    assert re.search(r"\b(?:declare|typeset)\s+-[aA]", unquoted) is None, f"Bash array/declare in {sh_path}"
    assert re.search(r"^\s*function\s+[A-Za-z_]", unquoted, re.M) is None, f"Bashism 'function' in {sh_path}"
    assert re.search(r"^\s*source\s+", unquoted, re.M) is None, f"Bashism 'source' in {sh_path}"
    assert re.search(r"\becho\s+-e\b", no_sq) is None, f"Bashism 'echo -e' in {sh_path}"
    assert "set -o pipefail" not in no_sq, f"Bashism 'set -o pipefail' in {sh_path}"
    assert re.search(r"&>", unquoted) is None, f"Bashism '&>' in {sh_path}"
    assert re.search(r"\bprintf\s+-v\b", no_sq) is None, f"Bashism 'printf -v' in {sh_path}"
    assert re.search(r"[A-Za-z0-9_]+\s*=\s*\(", unquoted) is None, f"Bash array literal in {sh_path}"
    assert re.search(r"\{[A-Za-z0-9_]+\.\.[A-Za-z0-9_]+\}|\{[^\s{},]+,[^\s{},]+\}", unquoted) is None, (
        f"Brace expansion found in {sh_path}"
    )


@pytest.mark.parametrize("sh_path", SH_FILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_shell_no_external_interpreters_or_forbidden_hacks(sh_path: Path) -> None:
    text = sh_path.read_text(encoding="utf-8")
    # Strip comments so doc comments don't trigger false positives
    code_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    code = "\n".join(code_lines)

    assert not EXT_INTERP_RE.search(code), f"External interpreter referenced in {sh_path}"
    assert re.search(r"\bchmod\s+444\b", code) is None, f"Forbidden chmod 444 in {sh_path}"
    assert re.search(r"\bmount\s+--bind\b", code) is None, f"Forbidden mount --bind in {sh_path}"
    assert re.search(r"(?:stop|kill|killall|pkill)\s+[^\n]*mi_thermald", code) is None, (
        f"Forbidden mi_thermald stop/kill in {sh_path}"
    )


def test_runtime_guard_uses_mandatory_ifs_splitting_and_awk() -> None:
    guard_text = (MODULE_DIR / "bin" / "runtime_guard.sh").read_text(encoding="utf-8")
    assert "IFS='|'" in guard_text
    assert "set -f" in guard_text
    assert "set -- $line" in guard_text
    assert "set +f" in guard_text
    assert "awk '" in guard_text


def test_app_js_shell_strings_safety() -> None:
    js_text = WEBROOT_APP_JS.read_text(encoding="utf-8")
    assert ".join('; ')" not in js_text
    assert '.join("; ")' not in js_text
    assert "do;" not in js_text
    assert "then;" not in js_text
    assert not PIPE_GLOB_RE.search(js_text)
    assert not HEREDOC_RE.search(js_text)
    assert "<<" not in js_text
    assert "[[" not in js_text
    assert 'sh "$d/' in js_text
    assert "exit 0" in js_text
    assert re.search(r"\bchmod\s+444\b", js_text) is None
    assert re.search(r"\bmount\s+--bind\b", js_text) is None
    assert "mi_thermald" not in js_text


def test_lab_shell_strings_safety_when_present() -> None:
    if not LAB_DIR.exists():
        pytest.skip("lab/ directory not yet created by peer builders")
    for py_file in sorted(LAB_DIR.glob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        assert not PIPE_GLOB_RE.search(text), f"Forbidden pipe glob in {py_file}"
        assert re.search(r"\bchmod\s+444\b", text) is None, f"Forbidden chmod 444 in {py_file}"
        assert re.search(r"\bmount\s+--bind\b", text) is None, f"Forbidden mount --bind in {py_file}"
        assert re.search(r"(?:stop|kill|killall|pkill)\s+[^\n]*mi_thermald", text) is None, (
            f"Forbidden mi_thermald stop/kill in {py_file}"
        )


def test_module_id_parity_and_profiles_json() -> None:
    mod_prop_raw = (MODULE_DIR / "module.prop").read_bytes()
    assert b"\r" not in mod_prop_raw
    mod_prop = mod_prop_raw.decode("utf-8")
    assert "id=k70p_runtime" in mod_prop.splitlines()

    customize_text = (MODULE_DIR / "customize.sh").read_text(encoding="utf-8")
    assert 'MODID="k70p_runtime"' in customize_text

    app_js = WEBROOT_APP_JS.read_text(encoding="utf-8")
    assert "MODULE_ID = 'k70p_runtime'" in app_js

    profiles = json.loads((MODULE_DIR / "data" / "profiles.json").read_text(encoding="utf-8"))
    assert profiles["schema_version"] == "1.0.0"
    assert profiles["module_id"] == "k70p_runtime"
    assert profiles["active_mode"] in {"auto", "tec_cooler", "cool", "stock"}
    auto_stages = profiles["modes"]["auto"]["stages"]
    assert set(auto_stages.keys()) == {
        "stage_0_burst",
        "stage_1_sweetspot",
        "stage_2_sustained",
        "stage_3_safety",
    }
    assert auto_stages["stage_1_sweetspot"]["enter_temp_c"] == 41.0
    assert auto_stages["stage_1_sweetspot"]["recover_temp_c"] == 39.8
    assert auto_stages["stage_2_sustained"]["enter_temp_c"] == 43.2
    assert auto_stages["stage_2_sustained"]["recover_temp_c"] == 42.0
    assert auto_stages["stage_3_safety"]["enter_temp_c"] == 45.2
    assert auto_stages["stage_3_safety"]["recover_temp_c"] == 43.5
    assert profiles["modes"]["tec_cooler"]["emergency_batt_c"] == 46.5
    assert profiles["modes"]["tec_cooler"]["emergency_soc_c"] == 92.0
    assert profiles["daily"]["all_cores_online"] == 1
    assert "dfps_enable" not in profiles["daily"]
    for stage_cfg in auto_stages.values():
        assert "dfps_enable" not in stage_cfg
    assert "dfps_enable" not in profiles["modes"]["tec_cooler"]
    assert "dfps_enable" not in profiles["modes"]["tec_cooler"]["emergency_fallback"]
    for stage_cfg in profiles["modes"]["cool"]["stages"].values():
        assert "dfps_enable" not in stage_cfg
    for game_cfg in profiles["games"].values():
        assert "dfps_enable" not in game_cfg
    assert profiles["baseline"]["dfps_enable"] == 1


def test_dfps_untouched_at_runtime_and_restored_on_uninstall() -> None:
    guard_text = (MODULE_DIR / "bin" / "runtime_guard.sh").read_text(encoding="utf-8")
    uninstall_text = (MODULE_DIR / "uninstall.sh").read_text(encoding="utf-8")
    assert "CFG_PATH_dfps_enable" in guard_text
    assert "restore_dfps_baseline" in guard_text
    assert "--uninstall-restore)" in guard_text
    # Ensure apply_profile_prefix no longer reads or writes dfps_enable
    prefix_block = guard_text.split("apply_profile_prefix()")[1].split("apply_stock_baseline()")[0]
    assert "dfps_enable" not in prefix_block
    assert "--uninstall-restore" in uninstall_text


@pytest.mark.parametrize("sh_path", SH_FILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_shell_awk_toybox_compatible_no_gawk_extensions(sh_path: Path) -> None:
    text = sh_path.read_text(encoding="utf-8")
    assert re.search(r"\b(?:gensub|asort|asorti|strftime|systime|mktime)\s*\(", text) is None
    # No 3-argument GNU gawk match(str, regex, arr)
    assert re.search(r"\bmatch\s*\([^;\n)]*,[^;\n)]*,[^;\n)]*\)", text) is None
    # No GNU gawk multi-dimensional array syntax a[i][j]
    assert re.search(r"\b[A-Za-z_][A-Za-z0-9_]*\[[^\]\n]+\]\[[^\]\n]+\]", text) is None


def test_foreground_detection_prioritizes_top_resumed_and_window_displays() -> None:
    guard_text = (MODULE_DIR / "bin" / "runtime_guard.sh").read_text(encoding="utf-8")
    assert "dumpsys activity activities" in guard_text
    assert "topResumedActivity=" in guard_text
    assert "mResumedActivity=" in guard_text
    assert "dumpsys window displays" in guard_text

    sh_bin = _find_working_sh()
    if sh_bin is None:
        pytest.skip("POSIX sh unavailable for foreground detection test")
    has_awk = subprocess.run(
        [sh_bin, "-c", "command -v awk >/dev/null 2>&1"],
        capture_output=True,
    )
    if has_awk.returncode != 0:
        pytest.skip("awk unavailable inside POSIX sh")

    # Test topResumedActivity priority even when mResumedActivity appears earlier
    fn_block = "get_foreground_pkg() {" + guard_text.split("get_foreground_pkg() {")[1].split("is_game_package()")[0]
    script = (
        fn_block
        + "\n"
        + "dumpsys() {\n"
        + '  if [ "$1" = "activity" ]; then\n'
        + '    printf "  mResumedActivity: ActivityRecord{1 u0 com.android.launcher3/.Launcher}\\n"\n'
        + '    printf "  topResumedActivity=ActivityRecord{2 u0 com.miHoYo.GenshinImpact/com.miHoYo.GetMobileInfo.MainActivity}\\n"\n'
        + "  fi\n"
        + "}\n"
        + 'get_foreground_pkg\n'
    )
    proc = subprocess.run([sh_bin, "-c", script], capture_output=True, text=True)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "com.miHoYo.GenshinImpact"

    # Test fallback to dumpsys window displays when activity activities is empty
    script_fb = (
        fn_block
        + "\n"
        + "dumpsys() {\n"
        + '  if [ "$1" = "window" ] && [ "$2" = "displays" ]; then\n'
        + '    printf "  mCurrentFocus=Window{abc u0 com.HoYoverse.Nap/com.unity3d.player.UnityPlayerActivity}\\n"\n'
        + "  fi\n"
        + "}\n"
        + 'get_foreground_pkg\n'
    )
    proc_fb = subprocess.run([sh_bin, "-c", script_fb], capture_output=True, text=True)
    assert proc_fb.returncode == 0
    assert proc_fb.stdout.strip() == "com.HoYoverse.Nap"


def test_sh_syntax_check_if_shell_available() -> None:
    sh_bin = _find_working_sh()
    if sh_bin is None:
        pytest.skip("No working POSIX sh binary available on host")
    for sh_path in SH_FILES:
        proc = subprocess.run([sh_bin, "-n", str(sh_path)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{sh_bin} -n failed for {sh_path}: {proc.stderr}"
