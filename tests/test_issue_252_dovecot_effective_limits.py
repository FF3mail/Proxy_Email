#!/usr/bin/env python3
"""Issue #252 — configure_limits.sh verifies effective Dovecot LIM-3 via doveconf."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
CONFIGURE_LIMITS = _REPO / "configure_limits.sh"
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "issue_252"
_DOVECONF_STUB = _FIXTURES / "doveconf_stub.sh"
_OLD_A8F4CA9_DOVECOT_SH = _FIXTURES / "old_a8f4ca9_dovecot.sh"

_CONFIGURE_LIMITS_DOVECOT_FUNCTIONS = (
    "is_configure_limits_backup_path",
    "backup_file",
    "dovecot_set_param",
    "ensure_dovecot_protocol_parameter",
    "doveconf_available",
    "_doveconf_h",
    "_doveconf_protocol_h",
    "dovecot_imap_max_line_matches",
    "dovecot_quota_tempfail_matches",
    "dovecot_userip_conn_matches",
    "dovecot_lim3_checks_failures",
    "dovecot_lim3_all_effective",
    "dovecot_conf_d_included",
    "dovecot_candidate_files_ordered",
    "dovecot_abs_to_trial_path",
    "dovecot_mutate_candidate_file",
    "dovecot_lim3_trial_cleanup_all",
    "dovecot_lim3_trial_on_exit",
    "dovecot_lim3_trial_on_int",
    "dovecot_lim3_trial_on_term",
    "dovecot_lim3_trial_arm_trap",
    "dovecot_lim3_trial_disarm_trap",
    "dovecot_lim3_trial_path_reserve",
    "dovecot_lim3_trial_register",
    "dovecot_lim3_trial_drop",
    "dovecot_lim3_trial_unregister",
    "dovecot_trial_tree_new",
    "dovecot_lim3_trial_failures_for_chosen_only",
    "_dovecot_configure_lim3_effective_worker",
    "dovecot_configure_lim3_effective",
)

_CONFIGURE_LIMITS_BASELINE_SHA256 = hashlib.sha256(CONFIGURE_LIMITS.read_bytes()).hexdigest()
_OLD_A8F4CA9_DOVECOT_SOURCE_CACHE: str | None = None

_CONFIGURE_LIMITS_DOVECOT_FUNCTIONS_AT_A8F4CA9 = (
    "is_configure_limits_backup_path",
    "backup_file",
    "dovecot_set_param",
    "ensure_dovecot_protocol_parameter",
    "dovecot_conf_d_included",
    "dovecot_candidate_files_ordered",
    "doveconf_available",
    "_doveconf_h",
    "_doveconf_protocol_h",
    "dovecot_imap_max_line_matches",
    "dovecot_quota_tempfail_matches",
    "dovecot_userip_conn_matches",
    "dovecot_lim3_checks_failures",
    "dovecot_lim3_all_effective",
    "dovecot_abs_to_trial_path",
    "dovecot_mutate_candidate_file",
    "dovecot_lim3_trial_cleanup_all",
    "dovecot_lim3_trial_trap_handler",
    "dovecot_lim3_trial_arm_trap",
    "dovecot_lim3_trial_disarm_trap",
    "dovecot_lim3_trial_register",
    "dovecot_lim3_trial_unregister",
    "dovecot_trial_tree_new",
    "dovecot_configure_lim3_effective",
)


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _working_configure_limits_sha256() -> str:
    return hashlib.sha256(CONFIGURE_LIMITS.read_bytes()).hexdigest()


def _assert_configure_limits_unchanged(context: str) -> None:
    digest = _working_configure_limits_sha256()
    if digest != _CONFIGURE_LIMITS_BASELINE_SHA256:
        raise AssertionError(
            f"{context}: configure_limits.sh sha256 changed "
            f"(baseline {_CONFIGURE_LIMITS_BASELINE_SHA256}, now {digest})"
        )


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _functions_present_in_source(source: str, fnames: tuple[str, ...]) -> tuple[str, ...]:
    # For proof runs against older configure_limits.sh revisions.
    return tuple(name for name in fnames if re.search(rf"(?m)^{re.escape(name)}\(\)", source))


def _extract_dovecot_lim3_snippet(
    dovecot_etc: Path,
    source: str | None = None,
    *,
    functions: tuple[str, ...] | None = None,
) -> str:
    if source is None:
        source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
    fnames = functions or _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS
    etc = str(dovecot_etc.resolve())
    parts: list[str] = [
        "set -euo pipefail",
        "declare -A BACKUP_MAP=()",
        "declare -a DOVECOT_LIM3_TRIAL_DIRS=()",
        "DOVECOT_LIM3_TRIAL_TRAP_SET=0",
        'DOVECOT_LIM3_TRIAL_LAST=""',
        'DOVECOT_ETC="/etc/dovecot"',
        'DOVECOT_MAIN_CONF="${DOVECOT_ETC}/dovecot.conf"',
        'DOVECOT_MAX_USERIP_CONN="${DOVECOT_MAX_USERIP_CONN:-50}"',
        'DOVECOT_IMAP_MAX_LINE="${DOVECOT_IMAP_MAX_LINE:-262144}"',
        'GREEN=""; YELLOW=""; RED=""; NC=""',
        'log_info() { echo "[INFO] $*"; }',
        'log_warn() { echo "[WARN] $*" >&2; }',
        'log_error() { echo "[ERROR] $*" >&2; }',
    ]
    for name in fnames:
        body = _named_function_body(source, name)
        parts.append(f"{name}() {{\n{body}\n}}")
    script = "\n".join(parts)
    return script.replace("/etc/dovecot", etc)


def _fixture_bin_dir(tmp: Path, *, with_doveconf: bool = True) -> Path:
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    if with_doveconf:
        shutil.copy(_DOVECONF_STUB, bindir / "doveconf")
        (bindir / "doveconf").chmod(
            (bindir / "doveconf").stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
    (bindir / "dovecot").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bindir / "dovecot").chmod(0o755)
    return bindir


def _copy_fixture(name: str, tmp: Path) -> Path:
    src = _FIXTURES / name
    dest = tmp / name
    shutil.copytree(src, dest)
    return dest


def _trial_dirs_in(tmpdir: Path) -> list[Path]:
    return sorted(tmpdir.glob("dovecot-lim3-trial.*"))


def _run_lim3_configure(
    dovecot_etc: Path,
    tmp: Path,
    source: str | None = None,
    *,
    functions: tuple[str, ...] | None = None,
    extra_env: dict[str, str] | None = None,
    with_doveconf: bool = True,
) -> subprocess.CompletedProcess[str]:
    bindir = _fixture_bin_dir(tmp, with_doveconf=with_doveconf)
    snippet = _extract_dovecot_lim3_snippet(dovecot_etc, source=source, functions=functions)
    script = textwrap.dedent(
        f"""{snippet}
        dovecot_configure_lim3_effective
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["DELTA_TEST_DOVECOT_CONF"] = str(dovecot_etc / "dovecot.conf")
    env["TMPDIR"] = str(tmp / "tmpdir")
    Path(env["TMPDIR"]).mkdir(exist_ok=True)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [_bash(), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(tmp),
    )


def _run_lim3_effective_check(dovecot_etc: Path, tmp: Path) -> subprocess.CompletedProcess[str]:
    bindir = _fixture_bin_dir(tmp)
    snippet = _extract_dovecot_lim3_snippet(dovecot_etc)
    script = textwrap.dedent(
        f"""{snippet}
        if dovecot_lim3_all_effective ""; then
          echo "ALL_EFFECTIVE=yes"
        else
          echo "ALL_EFFECTIVE=no"
        fi
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["DELTA_TEST_DOVECOT_CONF"] = str(dovecot_etc / "dovecot.conf")
    env["TMPDIR"] = str(tmp / "tmpdir")
    Path(env["TMPDIR"]).mkdir(exist_ok=True)
    return subprocess.run(
        [_bash(), "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_stub(conf: Path, args: list[str], tmp: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DELTA_TEST_DOVECOT_CONF"] = str(conf)
    if tmp is not None:
        bindir = tmp / "bin"
        bindir.mkdir(exist_ok=True)
        shutil.copy(_DOVECONF_STUB, bindir / "doveconf")
        (bindir / "doveconf").chmod(0o755)
        env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    return subprocess.run(
        [_bash(), str(_DOVECONF_STUB), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _bak_count(dovecot_etc: Path) -> int:
    return sum(1 for path in dovecot_etc.rglob("*") if ".bak_" in path.name)


def _tmp_artifact_paths(dovecot_etc: Path) -> list[Path]:
    return sorted(p for p in dovecot_etc.rglob("*") if p.is_file() and ".tmp." in p.name)


def _old_a8f4ca9_dovecot_source() -> str:
    global _OLD_A8F4CA9_DOVECOT_SOURCE_CACHE
    if _OLD_A8F4CA9_DOVECOT_SOURCE_CACHE is None:
        _OLD_A8F4CA9_DOVECOT_SOURCE_CACHE = _OLD_A8F4CA9_DOVECOT_SH.read_text(encoding="utf-8")
    return _OLD_A8F4CA9_DOVECOT_SOURCE_CACHE


def _source_uses_old_a8_dovecot(source: str | None) -> bool:
    return source is not None and source == _old_a8f4ca9_dovecot_source()


def _run_lim3_failure_keys(dovecot_etc: Path, tmp: Path, source: str | None = None) -> list[str]:
    bindir = _fixture_bin_dir(tmp)
    fnames: tuple[str, ...] | None = None
    if _source_uses_old_a8_dovecot(source):
        fnames = _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS_AT_A8F4CA9
    snippet = _extract_dovecot_lim3_snippet(dovecot_etc, source=source, functions=fnames)
    script = textwrap.dedent(
        f"""{snippet}
        failures=()
        dovecot_lim3_checks_failures "" failures
        printf '%s\\n' "${{failures[@]}}"
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["DELTA_TEST_DOVECOT_CONF"] = str(dovecot_etc / "dovecot.conf")
    env["TMPDIR"] = str(tmp / "tmpdir")
    Path(env["TMPDIR"]).mkdir(exist_ok=True)
    proc = subprocess.run([_bash(), "-c", script], env=env, capture_output=True, text=True, check=False)
    return [line for line in (proc.stdout or "").splitlines() if line.strip()]


def _run_configure_until_trial_then_signal(
    dovecot_etc: Path,
    tmp: Path,
    sig: signal.Signals,
    *,
    source: str | None = None,
    trial_sleep_seconds: int = 2,
) -> tuple[int, list[Path]]:
    bindir = _fixture_bin_dir(tmp)
    fnames: tuple[str, ...] | None = None
    if _source_uses_old_a8_dovecot(source):
        fnames = _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS_AT_A8F4CA9
    snippet = _extract_dovecot_lim3_snippet(dovecot_etc, source=source, functions=fnames)
    script = textwrap.dedent(
        f"""{snippet}
        dovecot_configure_lim3_effective
        """
    )
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["DELTA_TEST_DOVECOT_CONF"] = str(dovecot_etc / "dovecot.conf")
    env["DELTA_TEST_DOVECOT_ETC"] = str(dovecot_etc.resolve())
    tdir = tmp / "tmpdir"
    tdir.mkdir(exist_ok=True)
    env["TMPDIR"] = str(tdir)
    env["DELTA_TEST_DOVECONF_TRIAL_SLEEP"] = str(trial_sleep_seconds)
    proc = subprocess.Popen(
        [_bash(), "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.time() + 30
    while time.time() < deadline:
        if _trial_dirs_in(tdir):
            os.killpg(proc.pid, sig)
            break
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    try:
        proc.communicate(timeout=35)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
    remaining = _trial_dirs_in(tdir)
    return proc.returncode if proc.returncode is not None else -1, remaining


_ISSUE_265_FOREIGN_MARKER = ".issue_265_foreign_marker"

_MKDIR_WRAPPER = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    set -euo pipefail
    REAL_MKDIR=/usr/bin/mkdir
    trial_path=""
    for arg in "$@"; do
        if [[ "$arg" == *dovecot-lim3-trial.* ]]; then
            trial_path="$arg"
        fi
    done
    if [[ -n "${DELTA_TEST_ISSUE_265_MKDIR_EXISTING:-}" && -n "$trial_path" ]]; then
        # Another party creates the path first; the script's own mkdir must then fail.
        "$REAL_MKDIR" -p "$trial_path"
        : >"$trial_path/${DELTA_TEST_ISSUE_265_EXISTING_MARKER_NAME}"
        exec "$REAL_MKDIR" "$@"
    fi
    if [[ -n "${DELTA_TEST_ISSUE_265_MKDIR_HOLD:-}" && -n "$trial_path" ]]; then
        "$REAL_MKDIR" "$@"
        exec sleep 3600
    fi
    exec "$REAL_MKDIR" "$@"
    """
)

_CP_WRAPPER = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    set -euo pipefail
    REAL_CP=/usr/bin/cp
    dest="${!#}"
    if [[ -n "${DELTA_TEST_ISSUE_267_CHECK_MODE:-}" && "$dest" == *dovecot-lim3-trial.* ]]; then
        marker="${DELTA_TEST_ISSUE_267_CP_STARTED:-}"
        mode_fail="${DELTA_TEST_ISSUE_267_MODE_FAIL:-}"
        "$REAL_CP" "$@" &
        cp_pid=$!
        if [[ -n "$marker" ]]; then
            : >"$marker"
        fi
        while kill -0 "$cp_pid" 2>/dev/null; do
            perm=$(stat -c '%a' "$dest" 2>/dev/null || true)
            if [[ -n "$perm" && "$perm" != "700" ]]; then
                if [[ -n "$mode_fail" ]]; then
                    : >"$mode_fail"
                fi
            fi
            sleep 0.01
        done
        wait "$cp_pid"
        exit $?
    fi
    if [[ -n "${DELTA_TEST_ISSUE_265_CP_HOLD:-}" && "$dest" == *dovecot-lim3-trial.* ]]; then
        marker="${DELTA_TEST_ISSUE_265_CP_STARTED:-}"
        "$REAL_CP" "$@" &
        cp_pid=$!
        if [[ -n "$marker" ]]; then
            : >"$marker"
        fi
        while kill -0 "$cp_pid" 2>/dev/null; do
            sleep 0.02
        done
        wait "$cp_pid"
        exit $?
    fi
    exec "$REAL_CP" "$@"
    """
)


def _install_issue_265_path_wrappers(
    bindir: Path,
    *,
    mkdir_existing: bool = False,
    mkdir_hold: bool = False,
    cp_hold: bool = False,
) -> None:
    def _write_wrapper(name: str, body: str) -> None:
        path = bindir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    if mkdir_hold or mkdir_existing:
        _write_wrapper("mkdir", _MKDIR_WRAPPER)
    if cp_hold:
        _write_wrapper("cp", _CP_WRAPPER)


def _issue_265_trial_tree_env(tmp: Path, bindir: Path, *, mode: str) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    tdir = tmp / "tmpdir"
    tdir.mkdir(exist_ok=True)
    env["TMPDIR"] = str(tdir)
    if mode == "mkdir_existing":
        env["DELTA_TEST_ISSUE_265_MKDIR_EXISTING"] = "1"
        env["DELTA_TEST_ISSUE_265_EXISTING_MARKER_NAME"] = _ISSUE_265_FOREIGN_MARKER
    elif mode == "mkdir_hold":
        env["DELTA_TEST_ISSUE_265_MKDIR_HOLD"] = "1"
    elif mode == "cp_hold":
        env["DELTA_TEST_ISSUE_265_CP_HOLD"] = "1"
        env["DELTA_TEST_ISSUE_265_CP_STARTED"] = str(tmp / "cp_started")
    return env


def _run_issue_265_trial_tree_signal(
    dovecot_etc: Path,
    tmp: Path,
    sig: signal.Signals,
    *,
    mode: str,
    to_process_group: bool,
    arm_trap: bool = True,
) -> tuple[int, list[Path]]:
    bindir = _fixture_bin_dir(tmp)
    _install_issue_265_path_wrappers(
        bindir,
        mkdir_existing=mode == "mkdir_existing",
        mkdir_hold=mode == "mkdir_hold",
        cp_hold=mode == "cp_hold",
    )
    source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
    fnames = _functions_present_in_source(source, _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS)
    snippet = _extract_dovecot_lim3_snippet(dovecot_etc, source=source, functions=fnames)
    body = "dovecot_trial_tree_new\n"
    if arm_trap:
        body = "dovecot_lim3_trial_arm_trap\n" + body
    script = textwrap.dedent(f"""{snippet}\n{body}""")
    env = _issue_265_trial_tree_env(tmp, bindir, mode=mode)
    env["DELTA_TEST_DOVECOT_CONF"] = str(dovecot_etc / "dovecot.conf")
    env["DELTA_TEST_DOVECOT_ETC"] = str(dovecot_etc.resolve())
    tdir = Path(env["TMPDIR"])
    proc = subprocess.Popen(
        [_bash(), "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )

    def _signal_children_of_bash() -> None:
        ps = subprocess.run(
            ["ps", "-o", "pid=", "--ppid", str(proc.pid)],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in (ps.stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                os.kill(int(line), sig)
            except (ProcessLookupError, ValueError):
                pass

    def _deliver_signal() -> None:
        if to_process_group:
            os.killpg(proc.pid, sig)
        else:
            os.kill(proc.pid, sig)
            _signal_children_of_bash()

    cp_started = tmp / "cp_started"
    deadline = time.time() + 30
    while time.time() < deadline:
        if mode == "mkdir_hold" and _trial_dirs_in(tdir):
            _deliver_signal()
            break
        if mode == "cp_hold" and cp_started.is_file():
            _deliver_signal()
            break
        if proc.poll() is not None:
            break
        time.sleep(0.02)
    try:
        proc.communicate(timeout=35)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
    remaining = _trial_dirs_in(tdir)
    return proc.returncode if proc.returncode is not None else -1, remaining


def _issue_265_tree_with_slow_copy(tree: Path) -> Path:
    (tree / "issue_265_slow_copy.bin").write_bytes(b"x" * (32 * 1024 * 1024))
    return tree


def _issue_267_tree_layout(tree: Path, *, slow_copy: bool) -> Path:
    tree.chmod(0o755)
    (tree / ".hidden_issue_267").write_text("hidden\n", encoding="utf-8")
    sub = tree / "issue_267_subdir"
    sub.mkdir(exist_ok=True)
    (sub / "nested.conf").write_text("x\n", encoding="utf-8")
    sub.chmod(0o750)
    if slow_copy:
        (tree / "issue_267_slow_copy.bin").write_bytes(b"x" * (32 * 1024 * 1024))
    return tree


def _run_issue_267_trial_tree_new(
    dovecot_etc: Path,
    tmp: Path,
    *,
    source: str | None = None,
    via_symlink: bool = False,
) -> tuple[int, str, str, Path | None]:
    bindir = _fixture_bin_dir(tmp, with_doveconf=False)
    cp_wrapper = bindir / "cp"
    cp_wrapper.write_text(_CP_WRAPPER, encoding="utf-8")
    cp_wrapper.chmod(0o755)
    etc_for_script = dovecot_etc
    if via_symlink:
        link = tmp / "dovecot_etc_symlink"
        link.symlink_to(dovecot_etc.resolve(), target_is_directory=True)
        etc_for_script = link
    snippet = _extract_dovecot_lim3_snippet(
        etc_for_script,
        source=source,
        functions=_CONFIGURE_LIMITS_DOVECOT_FUNCTIONS,
    )
    script = textwrap.dedent(f"""{snippet}\ndovecot_trial_tree_new\n""")
    tdir = tmp / "tmpdir"
    tdir.mkdir(exist_ok=True)
    cp_started = tmp / "issue_267_cp_started"
    mode_fail = tmp / "issue_267_mode_fail"
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["TMPDIR"] = str(tdir)
    env["DELTA_TEST_ISSUE_267_CHECK_MODE"] = "1"
    env["DELTA_TEST_ISSUE_267_CP_STARTED"] = str(cp_started)
    env["DELTA_TEST_ISSUE_267_MODE_FAIL"] = str(mode_fail)
    proc = subprocess.Popen(
        [_bash(), "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        if cp_started.is_file() and mode_fail.is_file():
            proc.kill()
            out, err = proc.communicate()
            return 1, out, err, None
        if proc.poll() is not None:
            break
        time.sleep(0.02)
    try:
        out, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    trial_dirs = _trial_dirs_in(tdir)
    trial = trial_dirs[0] if trial_dirs else None
    rc = proc.returncode if proc.returncode is not None else -1
    return rc, out, err, trial


def _assert_issue_267_trial_tree_new(
    self: unittest.TestCase,
    *,
    source: str | None = None,
    via_symlink: bool = False,
) -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        tree = _issue_267_tree_layout(_copy_fixture("F2", tmp), slow_copy=True)
        rc, out, err, trial = _run_issue_267_trial_tree_new(
            tree, tmp, source=source, via_symlink=via_symlink
        )
        mode_fail = tmp / "issue_267_mode_fail"
        self.assertFalse(mode_fail.is_file(), msg=f"mode not 0700 during cp; stderr={err}")
        self.assertEqual(rc, 0, msg=f"stdout={out} stderr={err}")
        self.assertIsNotNone(trial)
        assert trial is not None
        self.assertEqual(stat.S_IMODE(trial.stat().st_mode), 0o700)
        self.assertTrue((trial / ".hidden_issue_267").is_file())
        nested = trial / "issue_267_subdir" / "nested.conf"
        self.assertTrue(nested.is_file())
        self.assertEqual(stat.S_IMODE((trial / "issue_267_subdir").stat().st_mode), 0o750)


def _tree_digest(dovecot_etc: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(dovecot_etc.rglob("*")):
        if path.is_file() and ".bak_" not in path.name:
            h.update(str(path.relative_to(dovecot_etc)).encode())
            h.update(path.read_bytes())
    return h.hexdigest()


@unittest.skipIf(platform.system() == "Windows", "bash fixtures")
class DoveconfStubAcceptanceTests(unittest.TestCase):
  # prune-tests-updated-below

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tree = _copy_fixture("F2", Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_V0_baseline_F2_quota_defaults_no(self) -> None:
        conf = self.tree / "dovecot.conf"
        self.assertEqual(_run_stub(conf, ["-h", "-f", "protocol=lmtp", "quota_full_tempfail"]).stdout.strip(), "no")
        self.assertEqual(_run_stub(conf, ["-h", "-f", "protocol=lda", "quota_full_tempfail"]).stdout.strip(), "no")

    def test_V1_top_level_quota_yes_effective_lmtp_and_lda(self) -> None:
        conf = self.tree / "dovecot.conf"
        text = conf.read_text(encoding="utf-8") + "\nquota_full_tempfail = yes\n"
        conf.write_text(text, encoding="utf-8")
        self.assertEqual(_run_stub(conf, ["-h", "-f", "protocol=lmtp", "quota_full_tempfail"]).stdout.strip(), "yes")
        self.assertEqual(_run_stub(conf, ["-h", "-f", "protocol=lda", "quota_full_tempfail"]).stdout.strip(), "yes")

    def test_V2_V3_imap_pop3_userip_from_protocol_blocks(self) -> None:
        conf = self.tree / "dovecot.conf"
        self.assertEqual(
            _run_stub(conf, ["-h", "-f", "protocol=imap", "mail_max_userip_connections"]).stdout.strip(),
            "10",
        )
        self.assertEqual(
            _run_stub(conf, ["-h", "-f", "protocol=pop3", "mail_max_userip_connections"]).stdout.strip(),
            "10",
        )

    def test_V4_imap_max_line_256k_under_protocol_imap(self) -> None:
        conf = self.tree / "dovecot.conf"
        conf.write_text(
            conf.read_text(encoding="utf-8").replace(
                "imap_max_line_length = 65536",
                "imap_max_line_length = 262144",
            ),
            encoding="utf-8",
        )
        proc = _run_stub(conf, ["-h", "-f", "protocol=imap", "imap_max_line_length"])
        self.assertEqual(proc.stdout.strip(), "256 k")

    def test_V4b_F1_conf_d_included_reads_split_files(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            f1 = _copy_fixture("F1", Path(raw))
            conf = f1 / "dovecot.conf"
            self.assertEqual(
                _run_stub(conf, ["-h", "-f", "protocol=imap", "mail_max_userip_connections"]).stdout.strip(),
                "20",
            )

    def test_stub_ignores_commented_line_in_protocol_block(self) -> None:
        conf = self.tree / "dovecot.conf"
        conf.write_text(
            "protocol imap {\n"
            "  #quota_full_tempfail = yes\n"
            "}\n"
            "quota_full_tempfail = no\n",
            encoding="utf-8",
        )
        self.assertEqual(
            _run_stub(conf, ["-h", "-f", "protocol=imap", "quota_full_tempfail"]).stdout.strip(),
            "no",
        )

    def test_stub_protocol_block_overrides_top_level_userip(self) -> None:
        conf = self.tree / "dovecot.conf"
        conf.write_text(
            "protocol imap {\n  mail_max_userip_connections = 10\n}\n"
            "mail_max_userip_connections = 50\n",
            encoding="utf-8",
        )
        self.assertEqual(
            _run_stub(conf, ["-h", "-f", "protocol=imap", "mail_max_userip_connections"]).stdout.strip(),
            "10",
        )

    def test_stub_top_level_userip_applies_when_no_block_value(self) -> None:
        conf = self.tree / "dovecot.conf"
        conf.write_text(
            "protocol imap {\n}\nmail_max_userip_connections = 50\n",
            encoding="utf-8",
        )
        for proto in ("imap", "pop3", "lmtp"):
            self.assertEqual(
                _run_stub(conf, ["-h", "-f", f"protocol={proto}", "mail_max_userip_connections"]).stdout.strip(),
                "50",
            )

    def test_V4c_absolute_conf_d_include_reads_conf_d(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fixture_parent = Path(raw)
            tree = _copy_fixture("F3_abs", fixture_parent)
            dovecot_etc_for_include = fixture_parent / "F3_abs"
            proc = subprocess.run(
                [_bash(), str(_DOVECONF_STUB), "-h", "-f", "protocol=imap", "mail_max_userip_connections"],
                env={
                    **os.environ,
                    "DELTA_TEST_DOVECOT_CONF": str(tree / "dovecot.conf"),
                    "DELTA_TEST_DOVECOT_ETC": str(dovecot_etc_for_include),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.stdout.strip(), "20")


@unittest.skipIf(platform.system() == "Windows", "bash fixtures")
class DovecotImapMaxLineMatcherTests(unittest.TestCase):
    def test_imap_max_line_match_variants(self) -> None:
        snippet = _extract_dovecot_lim3_snippet(
            Path(tempfile.mkdtemp()),
            functions=("dovecot_imap_max_line_matches",),
        )
        cases = [
            ("262144", "yes"),
            ("256 k", "yes"),
            ("256k", "yes"),
            ("65536", "no"),
            ("", "no"),
            ("garbage", "no"),
        ]
        for raw, expect in cases:
            script = f"{snippet}\nif dovecot_imap_max_line_matches {raw!r}; then echo yes; else echo no; fi\n"
            proc = subprocess.run([_bash(), "-c", script], capture_output=True, text=True, check=False)
            self.assertEqual(proc.stdout.strip(), expect, msg=f"value={raw!r}")


@unittest.skipIf(platform.system() == "Windows", "bash fixtures")
class Issue252DovecotEffectiveLimitsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        global _CONFIGURE_LIMITS_BASELINE_SHA256
        _CONFIGURE_LIMITS_BASELINE_SHA256 = hashlib.sha256(CONFIGURE_LIMITS.read_bytes()).hexdigest()

    def tearDown(self) -> None:
        _assert_configure_limits_unchanged(self._testMethodName)

    def test_F3_old_code_failure_list_exactly_quota_keys(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F3", tmp)
            keys = _run_lim3_failure_keys(tree, tmp, source=_old_a8f4ca9_dovecot_source())
            self.assertEqual(keys, ["quota_full_tempfail:lmtp", "quota_full_tempfail:lda"])

    def test_module_source_does_not_invoke_git(self) -> None:
        module_text = Path(__file__).read_text(encoding="utf-8").split(
            "def test_module_source_does_not_invoke_git", 1
        )[0]
        self.assertNotIn("git", module_text)

    def test_F2_realistic_iredmail_succeeds_top_level_quota(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            digest_before_conf = hashlib.sha256((tree / "dovecot.conf").read_bytes()).hexdigest()
            before_bak = _bak_count(tree)
            proc = _run_lim3_configure(tree, tmp)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertEqual(proc.returncode, 0, combined)
            self.assertIn("verified effective", combined.lower())
            main = (tree / "dovecot.conf").read_text(encoding="utf-8")
            self.assertRegex(main, r"(?m)^quota_full_tempfail = yes\s*$")
            self.assertIn("mail_max_userip_connections = 50", main)
            self.assertIn("imap_max_line_length = 262144", main)
            check = _run_lim3_effective_check(tree, tmp)
            self.assertIn("ALL_EFFECTIVE=yes", check.stdout)
            self.assertEqual(_bak_count(tree), before_bak + 1)
            stale = (tree / "conf.d" / "15-lda.conf").read_text(encoding="utf-8")
            self.assertNotIn("protocol lmtp", stale)
            self.assertNotEqual(digest_before_conf, hashlib.sha256((tree / "dovecot.conf").read_bytes()).hexdigest())

    def test_F2_fixes_10_and_65536(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            main = (tree / "dovecot.conf").read_text(encoding="utf-8")
            self.assertNotIn("mail_max_userip_connections = 10", main)
            self.assertNotIn("imap_max_line_length = 65536", main)
            self.assertIn("mail_max_userip_connections = 50", main)
            self.assertIn("imap_max_line_length = 262144", main)
            self.assertRegex(main, r"(?m)^quota_full_tempfail = yes\s*$")

    def test_F3_dovecot_conf_mode_0600_unchanged_no_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F3", tmp)
            conf = tree / "dovecot.conf"
            conf.chmod(0o600)
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o600)
            self.assertEqual(_tmp_artifact_paths(tree), [])

    def test_F2_missing_imap_userip_preserves_mode_0600_no_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            conf = tree / "dovecot.conf"
            conf.chmod(0o600)
            conf.write_text(
                re.sub(
                    r"^[ \t]*mail_max_userip_connections = 10\n",
                    "",
                    conf.read_text(encoding="utf-8"),
                    count=1,
                    flags=re.M,
                ),
                encoding="utf-8",
            )
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o600)
            self.assertEqual(_tmp_artifact_paths(tree), [])

    def test_F2_missing_imap_userip_inserts_in_block(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            conf = tree / "dovecot.conf"
            conf.write_text(
                re.sub(
                    r"^[ \t]*mail_max_userip_connections = 10\n",
                    "",
                    conf.read_text(encoding="utf-8"),
                    count=1,
                    flags=re.M,
                ),
                encoding="utf-8",
            )
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            block = conf.read_text(encoding="utf-8")
            self.assertRegex(
                block,
                r"protocol imap \{[^}]*mail_max_userip_connections = 50",
                block,
            )

    def test_F3_quota_only_append_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F3", tmp)
            keys_before = _run_lim3_failure_keys(tree, tmp)
            self.assertEqual(keys_before, ["quota_full_tempfail:lmtp", "quota_full_tempfail:lda"])
            conf_d_digest = hashlib.sha256((tree / "conf.d" / "15-lda.conf").read_bytes()).hexdigest()
            before_conf = (tree / "dovecot.conf").read_text(encoding="utf-8")
            before_bak = _bak_count(tree)
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            after_conf = (tree / "dovecot.conf").read_text(encoding="utf-8")
            self.assertEqual(after_conf, before_conf + "\nquota_full_tempfail = yes\n")
            self.assertEqual(_bak_count(tree), before_bak + 1)
            baks = list(tree.glob("dovecot.conf.bak_*"))
            self.assertEqual(len(baks), 1)
            self.assertEqual(baks[0].read_text(encoding="utf-8"), before_conf)
            self.assertEqual(
                hashlib.sha256((tree / "conf.d" / "15-lda.conf").read_bytes()).hexdigest(),
                conf_d_digest,
            )
            proc2 = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            self.assertEqual((tree / "dovecot.conf").read_text(encoding="utf-8"), after_conf)
            self.assertEqual(_bak_count(tree), before_bak + 1)

    def test_F3_inc_unnecessary_conf_d_not_chosen(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F3_inc", tmp)
            mail_conf = tree / "conf.d" / "10-mail.conf"
            mail_before = mail_conf.read_bytes()
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(mail_conf.read_bytes(), mail_before)
            self.assertEqual(_bak_count(tree), 1)
            self.assertFalse(list(tree.glob("conf.d/*.bak_*")))

    def test_F1_split_conf_includes_conf_d(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F1", tmp)
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("ALL_EFFECTIVE=yes", _run_lim3_effective_check(tree, tmp).stdout)

    def test_idempotent_no_extra_backup(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            proc1 = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc1.returncode, 0, proc1.stdout + proc1.stderr)
            bak = _bak_count(tree)
            proc2 = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            self.assertIn("already effective", (proc2.stdout + proc2.stderr).lower())
            self.assertEqual(_bak_count(tree), bak)

    def test_already_effective_tree_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            _run_lim3_configure(tree, tmp)
            digest = _tree_digest(tree)
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(digest, _tree_digest(tree))

    def test_bak_target_never_mutated(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            bak = tree / "dovecot.conf.bak_20251207_120000_000000000"
            shutil.copy(tree / "dovecot.conf", bak)
            digest_before = hashlib.sha256(bak.read_bytes()).hexdigest()
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(hashlib.sha256(bak.read_bytes()).hexdigest(), digest_before)

    def test_failure_no_candidate_tree_hash_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = tmp / "F_empty"
            tree.mkdir()
            (tree / "dovecot.conf").write_text("# empty\n", encoding="utf-8")
            digest_before = _tree_digest(tree)
            proc = _run_lim3_configure(tree, tmp)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertNotEqual(proc.returncode, 0, combined)
            self.assertRegex(
                combined,
                r"Could not find a Dovecot config file|still not effective after trial writes",
            )
            self.assertIn("quota_full_tempfail:lmtp", combined)
            self.assertEqual(digest_before, _tree_digest(tree))
            self.assertEqual(_trial_dirs_in(Path(tmp / "tmpdir")), [])

    def test_doveconf_missing_loud_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            proc = _run_lim3_configure(tree, tmp, with_doveconf=False)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertNotEqual(proc.returncode, 0, combined)
            self.assertIn("doveconf not found", combined)

    def test_trial_tmpdir_cleanup_success(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            tdir = tmp / "tmpdir"
            proc = _run_lim3_configure(tree, tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(_trial_dirs_in(tdir), [])

    def test_trial_tmpdir_cleanup_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = tmp / "F_empty"
            tree.mkdir()
            (tree / "dovecot.conf").write_text("# x\n", encoding="utf-8")
            proc = _run_lim3_configure(tree, tmp)
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(_trial_dirs_in(Path(tmp / "tmpdir")), [])

    def test_mutation_revert_dovecot_conf_quota_specific_error(self) -> None:
        source = CONFIGURE_LIMITS.read_text(encoding="utf-8")
        mutated = re.sub(
            r'(dovecot\.conf\)\n)(\s+dovecot_set_param "\$target" "quota_full_tempfail" "yes"\n)',
            r"\1",
            source,
            count=1,
        )
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            proc = _run_lim3_configure(tree, tmp, source=mutated)
            combined = (proc.stdout or "") + (proc.stderr or "")
            self.assertNotEqual(proc.returncode, 0, combined)
            self.assertRegex(
                combined,
                r"Could not find a Dovecot config file|still not effective after trial writes",
            )
            self.assertIn("quota_full_tempfail:lmtp", combined)
            self.assertIn("ALL_EFFECTIVE=no", _run_lim3_effective_check(tree, tmp).stdout)

    def test_mutation_disable_trial_tree_new_fails(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            reduced = tuple(f for f in _CONFIGURE_LIMITS_DOVECOT_FUNCTIONS if f != "dovecot_trial_tree_new")
            snippet = _extract_dovecot_lim3_snippet(tree, functions=reduced)
            snippet = "dovecot_trial_tree_new() { return 1; }\n" + snippet
            env = os.environ.copy()
            bindir = _fixture_bin_dir(tmp)
            env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
            env["DELTA_TEST_DOVECOT_CONF"] = str(tree / "dovecot.conf")
            env["TMPDIR"] = str(tmp / "tmpdir")
            Path(env["TMPDIR"]).mkdir(exist_ok=True)
            proc = subprocess.run(
                [_bash(), "-c", snippet + "\ndovecot_configure_lim3_effective\n"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Failed to create trial Dovecot config tree", proc.stderr + proc.stdout)

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_sigterm_exit_143_cleans_trial_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            rc, remaining = _run_configure_until_trial_then_signal(
                tree, tmp, signal.SIGTERM, source=CONFIGURE_LIMITS.read_text(encoding="utf-8")
            )
            self.assertEqual(rc, 143, msg=f"remaining trial dirs: {remaining}")
            self.assertEqual(remaining, [])

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_sigint_exit_130_cleans_trial_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            rc, remaining = _run_configure_until_trial_then_signal(
                tree, tmp, signal.SIGINT, source=CONFIGURE_LIMITS.read_text(encoding="utf-8")
            )
            self.assertEqual(rc, 130, msg=f"remaining trial dirs: {remaining}")
            self.assertEqual(remaining, [])

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_a8f4ca9_sigterm_does_not_exit_143_or_leaves_trial_dir(self) -> None:
        """Documents pre-fix signal/cleanup behavior (finding 3)."""
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            rc, remaining = _run_configure_until_trial_then_signal(
                tree, tmp, signal.SIGTERM, source=_old_a8f4ca9_dovecot_source()
            )
            self.assertTrue(
                rc != 143 or len(remaining) > 0,
                msg=f"old code unexpectedly clean: rc={rc} trials={remaining}",
            )

    def _assert_issue_265_signal_cleans(
        self,
        tree: Path,
        tmp: Path,
        sig: signal.Signals,
        *,
        mode: str,
        to_process_group: bool,
        use_slow_copy: bool = False,
    ) -> None:
        work_tree = _issue_265_tree_with_slow_copy(tree) if use_slow_copy else tree
        rc, remaining = _run_issue_265_trial_tree_signal(
            work_tree,
            tmp,
            sig,
            mode=mode,
            to_process_group=to_process_group,
        )
        expected_rc = 130 if sig == signal.SIGINT else 143
        self.assertEqual(rc, expected_rc, msg=f"remaining trial dirs: {remaining}")
        self.assertEqual(remaining, [])

    def test_issue_265_existing_trial_path_preserves_foreign_marker(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            rc, remaining = _run_issue_265_trial_tree_signal(
                tree,
                tmp,
                signal.SIGTERM,
                mode="mkdir_existing",
                to_process_group=True,
                arm_trap=False,
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(remaining), 1)
            marker = remaining[0] / _ISSUE_265_FOREIGN_MARKER
            self.assertTrue(marker.is_file(), msg=f"foreign marker removed: {remaining}")

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigint_during_mkdir_cleans_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree, tmp, signal.SIGINT, mode="mkdir_hold", to_process_group=True
            )

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigterm_during_mkdir_cleans_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree, tmp, signal.SIGTERM, mode="mkdir_hold", to_process_group=True
            )

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigint_during_mkdir_cleans_script_pid(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree, tmp, signal.SIGINT, mode="mkdir_hold", to_process_group=False
            )

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigterm_during_mkdir_cleans_script_pid(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree, tmp, signal.SIGTERM, mode="mkdir_hold", to_process_group=False
            )

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigint_during_cp_cleans_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree,
                tmp,
                signal.SIGINT,
                mode="cp_hold",
                to_process_group=True,
                use_slow_copy=True,
            )

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigterm_during_cp_cleans_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree,
                tmp,
                signal.SIGTERM,
                mode="cp_hold",
                to_process_group=True,
                use_slow_copy=True,
            )

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigint_during_cp_cleans_script_pid(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree,
                tmp,
                signal.SIGINT,
                mode="cp_hold",
                to_process_group=False,
                use_slow_copy=True,
            )

    @unittest.skipIf(platform.system() not in {"Linux", "Darwin"}, "signal delivery")
    def test_issue_265_sigterm_during_cp_cleans_script_pid(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            tree = _copy_fixture("F2", tmp)
            self._assert_issue_265_signal_cleans(
                tree,
                tmp,
                signal.SIGTERM,
                mode="cp_hold",
                to_process_group=False,
                use_slow_copy=True,
            )

    def test_issue_267_trial_dir_stays_0700_during_and_after_cp(self) -> None:
        _assert_issue_267_trial_tree_new(self)

    def test_issue_267_trial_dir_0700_when_dovecot_etc_is_symlink(self) -> None:
        _assert_issue_267_trial_tree_new(self, via_symlink=True)

    def test_issue_267_trial_dir_mode_regression_on_master_script(self) -> None:
        master_source = subprocess.run(
            ["git", "show", "origin/master:configure_limits.sh"],
            cwd=_REPO,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        with self.assertRaises(AssertionError):
            _assert_issue_267_trial_tree_new(self, source=master_source)


if __name__ == "__main__":
    unittest.main()
