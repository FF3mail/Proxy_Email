#!/usr/bin/env python3
"""Issue #249 — detect Dovecot/iRedMail mail store nodes in the installer."""  # pragma: allowlist secret

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
INSTALLER = _REPO / "delta-transit-install.sh"
MAIL_STORE_DETECT = _REPO / "scripts" / "mail-store-detect.sh"
VERIFY_REGRESSION = _REPO / "scripts" / "verify-install-regression.sh"

_MAIL_STORE_FUNCTIONS = (
    "normalize_mail_path",
    "_mail_store_detection_fail",
    "_read_iredmail_mailbox_map_credentials",
    "_iredmail_vmail_mysql",
    "_collect_mail_store_nodes_from_iredmail_db",
    "_collect_sample_mailbox_usernames_from_db",
    "_collect_mailbox_homes_from_dovecot",
    "_home_matches_store_node",
    "detect_mail_store_directories",
    "detect_dovecot_mail_store_owner",
    "verify_mail_store_ownership_before_harden",
    "harden_maildir_permissions",
)

_INSTALLER_BASELINE_SHA256 = hashlib.sha256(INSTALLER.read_bytes()).hexdigest()

_HARDCODED_VMAIL_OWNERSHIP_RE = re.compile(
    r'verify_vmail_ownership_before_harden|'
    r'Refusing to harden /var/vmail until ownership|'
    r'path="/var/vmail"\s*\n\s*\[\[ -d "\$path" \]\] \|\| return 0'
)


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _mail_store_source() -> str:
    return MAIL_STORE_DETECT.read_text(encoding="utf-8")


def _function_source(name: str, source: str | None = None) -> str:
    if name in ("verify_mail_store_ownership_before_harden", "harden_maildir_permissions"):
        return INSTALLER.read_text(encoding="utf-8")
    if source is not None:
        return source
    return _mail_store_source()


def _extract_mail_store_snippet(
    source: str,
    *,
    verify_body_override: str | None = None,
) -> str:
    parts: list[str] = [
        "set -uo pipefail",
        'CONFIG_DIR="${CONFIG_DIR:-/etc/mail-proxy}"',
        "register_tmpfile() { :; }",
        'log_info() { echo "[INFO] $*"; }',
        'log_warn() { echo "[WARN] $*" >&2; }',
        'log_error() { echo "[ERROR] $*" >&2; }',
        'log_ok() { echo "[OK] $*"; }',
        'fatal() { echo "[FATAL] $*"; exit 1; }',
        "MAIL_STORE_DOVEADM_SAMPLE_LIMIT=5",
        "DETECTED_MAIL_STORE_DIRS=()",
        "DETECTED_MAILBOX_HOMES=()",
        f'source "{MAIL_STORE_DETECT.resolve()}"',
    ]
    for name in _MAIL_STORE_FUNCTIONS:
        if name in (
            "normalize_mail_path",
            "_mail_store_detection_fail",
            "_read_iredmail_mailbox_map_credentials",
            "_iredmail_vmail_mysql",
            "_collect_mail_store_nodes_from_iredmail_db",
            "_collect_sample_mailbox_usernames_from_db",
            "_collect_mailbox_homes_from_dovecot",
            "_home_matches_store_node",
            "detect_mail_store_directories",
            "detect_dovecot_mail_store_owner",
        ):
            continue
        if name == "verify_mail_store_ownership_before_harden" and verify_body_override is not None:
            parts.append(f"{name}() {{\n{verify_body_override}\n}}")
            continue
        src = _function_source(name, source)
        parts.append(f"{name}() {{\n{_named_function_body(src, name)}\n}}")
    return "\n".join(parts) + "\n"


def _mutate_revert_to_var_vmail_guard(source: str, *, vmail_top: str = "/var/vmail") -> str:
    """In-memory PROMPT-34 guard on top-level vmail dir (must make tests fail)."""
    inst = INSTALLER.read_text(encoding="utf-8")
    if "verify_mail_store_ownership_before_harden" not in inst:
        raise AssertionError("expected mail store guard in source")
    body = _named_function_body(inst, "verify_mail_store_ownership_before_harden")
    reverted = f"""    local path="{vmail_top}"
    [[ -d "$path" ]] || return 0
    local expected actual
    expected="$(detect_dovecot_mail_store_owner)"
    actual="$(stat -c '%U:%G' "$path")"
    if [[ "$actual" == "$expected" ]]; then
        return 0
    fi
    fatal "Refusing to harden /var/vmail until ownership is ${{expected}} (found ${{actual}})"
"""
    return reverted


class MailStoreHarness:
    def __init__(self, source: str | None = None) -> None:
        self.source = source if source is not None else _mail_store_source()
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.bin_dir = self.workdir / "bin"
        self.bin_dir.mkdir()
        self.meta_dir = self.workdir / "meta"
        self.meta_dir.mkdir()
        self.map_file = self.workdir / "virtual_mailbox_maps.cf"
        self.chmod_log = self.workdir / "chmod.log"
        self._write_stubs()
        self.snippet_path = self.workdir / "snippet.sh"
        self.snippet_path.write_text(_extract_mail_store_snippet(self.source), encoding="utf-8")

    def close(self) -> None:
        self.tmp.cleanup()

    def _write_stat_meta(self, path: Path, owner: str, mode: str = "700") -> None:
        path.mkdir(parents=True, exist_ok=True)
        key = str(path.resolve())
        safe = hashlib.sha256(key.encode()).hexdigest()
        (self.meta_dir / f"{safe}.owner").write_text(owner, encoding="utf-8")
        (self.meta_dir / f"{safe}.mode").write_text(mode, encoding="utf-8")

    def _write_stubs(self) -> None:
        meta = self.meta_dir
        (self.bin_dir / "stat").write_text(
            f"""#!/usr/bin/env bash
set -eu
path="${{!#}}"
key="$(printf '%s' "$path" | sha256sum | awk '{{print $1}}')"
meta="{meta}"
if [[ "$1" == "-c" && "$2" == "%U:%G" ]]; then
  cat "$meta/${{key}}.owner"
elif [[ "$1" == "-c" && "$2" == "%a" ]]; then
  cat "$meta/${{key}}.mode"
else
  /usr/bin/stat "$@"
fi
""",
            encoding="utf-8",
        )
        (self.bin_dir / "chmod").write_text(
            f"""#!/usr/bin/env bash
echo "$*" >> "{self.chmod_log}"
""",
            encoding="utf-8",
        )
        (self.bin_dir / "doveconf").write_text(
            """#!/usr/bin/env bash
case "$*" in
  *mail_uid*) echo vmail ;;
  *mail_gid*) echo vmail ;;
  *) echo "" ;;
esac
""",
            encoding="utf-8",
        )
        (self.bin_dir / "doveadm").write_text(
            """#!/usr/bin/env bash
pfx="${MAIL_STORE_TEST_PREFIX:-}"
user="${@: -1}"
if [[ "${MYSQL_STUB_DISAGREE:-}" == "1" && "$user" == "x@test" ]]; then
  echo "${pfx}/var/vmail/vmail1/x@test"
  exit 0
fi
case "$user" in
  a@test) echo "${pfx}/var/vmail/vmail1/a@test" ;;
  b@test) echo "${pfx}/srv/mail/store-y/b@test" ;;
  x@test) echo "${pfx}/srv/mail/store-x/x@test" ;;
  good@test) echo "${pfx}/var/vmail/vmail1/good@test" ;;
  *) exit 1 ;;
esac
""",
            encoding="utf-8",
        )
        (self.bin_dir / "mysql").write_text(
            """#!/usr/bin/env bash
args=("$@")
defaults=""
idx=0
while [[ $idx -lt ${#args[@]} ]]; do
  arg="${args[$idx]}"
  case "$arg" in
    --defaults-file=*) defaults="${arg#--defaults-file=}" ;;
    --defaults-file)
      next=$((idx + 1))
      defaults="${args[$next]}"
      ;;
  esac
  idx=$((idx + 1))
done
if [[ -n "$defaults" && -f "$defaults" && -n "${MYSQL_CRED_LOG:-}" ]]; then
  if grep -q 'password=' "$defaults" && grep -q 'vmailuser' "$defaults"; then
    echo "credentials_ok" >> "$MYSQL_CRED_LOG"
  fi
fi
if [[ "${MYSQL_STUB_FAIL:-}" == "1" ]]; then
  exit 1
fi
pfx="${MAIL_STORE_TEST_PREFIX:-}"
sql=""
prev=""
for arg in "${args[@]}"; do
  if [[ "$prev" == "-e" ]]; then sql="$arg"; fi
  prev="$arg"
done
if [[ "$sql" == *"DISTINCT CONCAT"* ]]; then
  if [[ "${MYSQL_STUB_TWO_NODES:-}" == "1" ]]; then
    printf '%s\\n' "${pfx}/var/vmail/vmail1" "${pfx}/srv/mail/store-y"
    exit 0
  fi
  if [[ "${MYSQL_STUB_CUSTOM:-}" == "1" || "${MYSQL_STUB_DISAGREE:-}" == "1" ]]; then
    echo "${pfx}/srv/mail/store-x"
    exit 0
  fi
  echo "${pfx}/var/vmail/vmail1"
  exit 0
fi
if [[ "$sql" == *"username FROM mailbox"* ]]; then
  if [[ "${MYSQL_STUB_TWO_NODES:-}" == "1" ]]; then
    echo "good@test"
    exit 0
  fi
  if [[ "${MYSQL_STUB_CUSTOM:-}" == "1" || "${MYSQL_STUB_DISAGREE:-}" == "1" ]]; then
    echo "x@test"
    exit 0
  fi
  echo "a@test"
  exit 0
fi
echo "stub mysql: unknown query: $sql" >&2
exit 1
""",
            encoding="utf-8",
        )
        for script in ("stat", "chmod", "doveconf", "doveadm", "mysql"):
            (self.bin_dir / script).chmod(0o755)

    def write_map(self) -> None:
        self.map_file.write_text(
            "\n".join(
                [
                    "hosts = 127.0.0.1",
                    "user = vmailuser",
                    "password = secret",
                    "dbname = vmail",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    def run(
        self,
        script: str,
        *,
        env: dict[str, str] | None = None,
        expect_rc: int = 0,
        strict_e: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        merged = os.environ.copy()
        merged["PATH"] = f"{self.bin_dir}:{merged.get('PATH', '')}"
        merged["DELTA_MAIL_STORE_MAP_FILE"] = str(self.map_file)
        merged["MAIL_STORE_TEST_PREFIX"] = str(self.workdir)
        merged["MAIL_STORE_DETECT_NO_FATAL"] = "1"
        merged.setdefault("MYSQL_CRED_LOG", str(self.workdir / "mysql_cred.log"))
        if env:
            merged.update(env)
        set_line = "set -euo pipefail" if strict_e else "set -uo pipefail"
        proc = subprocess.run(
            [_bash(), "-c", f'{set_line}\nsource "{self.snippet_path}"\n{script}'],
            capture_output=True,
            text=True,
            check=False,
            env=merged,
        )
        if proc.returncode != expect_rc:
            raise AssertionError(
                f"rc {proc.returncode} != {expect_rc}\nstdout={proc.stdout}\nstderr={proc.stderr}"
            )
        return proc


@unittest.skipIf(platform.system() == "Windows", "bash stub tests require Unix")
class MailStoreDetectionTests(unittest.TestCase):
    def tearDown(self) -> None:
        digest = hashlib.sha256(INSTALLER.read_bytes()).hexdigest()
        self.assertEqual(digest, _INSTALLER_BASELINE_SHA256)

    def test_top_level_parent_unchanged_store_accepted(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            top = h.workdir / "var" / "vmail"
            store = top / "vmail1"
            h._write_stat_meta(top, "nobody:nogroup", "755")
            h._write_stat_meta(store, "vmail:vmail", "700")
            proc = h.run(
                f"""
top="{top}"
store="{store}"
detect_mail_store_directories
printf 'STORES:%s\\n' "${{DETECTED_MAIL_STORE_DIRS[*]}}"
verify_mail_store_ownership_before_harden
harden_maildir_permissions
""",
                expect_rc=0,
            )
            self.assertIn(str(store), proc.stdout)
            log = h.chmod_log.read_text(encoding="utf-8") if h.chmod_log.exists() else ""
            chmod_lines = [ln.strip() for ln in log.splitlines() if ln.strip()]
            self.assertIn(f"o-rwx {store}", chmod_lines)
            self.assertNotIn(f"o-rwx {top}", chmod_lines)
        finally:
            h.close()

    def test_wrong_store_owner_refused(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "nobody:nogroup", "755")
            proc = h.run(
                f"""
store="{store}"
detect_mail_store_directories
verify_mail_store_ownership_before_harden
""",
                expect_rc=1,
            )
            self.assertIn("Refusing to harden", proc.stderr + proc.stdout)
        finally:
            h.close()

    def test_detection_failure_no_mailbox(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            (h.bin_dir / "mysql").write_text(
                """#!/usr/bin/env bash
pfx="${MAIL_STORE_TEST_PREFIX:-}"
sql=""
prev=""
for arg in "$@"; do
  if [[ "$prev" == "-e" ]]; then sql="$arg"; fi
  prev="$arg"
done
if [[ "$sql" == *"DISTINCT CONCAT"* ]]; then
  echo "${pfx}/var/vmail/vmail1"
  exit 0
fi
if [[ "$sql" == *"username FROM mailbox"* ]]; then
  exit 0
fi
exit 1
""",
                encoding="utf-8",
            )
            (h.bin_dir / "mysql").chmod(0o755)
            proc = h.run("detect_mail_store_directories", expect_rc=1)
            self.assertIn("Mail store detection failed", proc.stderr + proc.stdout)
            self.assertIn("no mailbox users", (proc.stderr + proc.stdout).lower())
        finally:
            h.close()

    def test_custom_store_path(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "srv" / "mail" / "store-x"
            h._write_stat_meta(store, "vmail:vmail", "700")
            proc = h.run(
                f"""
store="{store}"
detect_mail_store_directories
""",
                env={"MYSQL_STUB_CUSTOM": "1"},
                expect_rc=0,
            )
            self.assertIn(str(store), proc.stdout)
        finally:
            h.close()

    def test_two_nodes_one_wrong_owner_refuses(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store_a = h.workdir / "var" / "vmail" / "vmail1"
            store_b = h.workdir / "srv" / "mail" / "store-y"
            h._write_stat_meta(store_a, "vmail:vmail", "700")
            h._write_stat_meta(store_b, "nobody:nogroup", "755")
            proc = h.run(
                """
detect_mail_store_directories
verify_mail_store_ownership_before_harden
""",
                env={"MYSQL_STUB_TWO_NODES": "1"},
                expect_rc=1,
            )
            self.assertIn("Refusing to harden", proc.stderr + proc.stdout)
        finally:
            h.close()

    def test_db_doveadm_disagree_refused(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "srv" / "mail" / "store-x"
            h._write_stat_meta(store, "vmail:vmail", "700")
            proc = h.run(
                "detect_mail_store_directories",
                env={"MYSQL_STUB_DISAGREE": "1"},
                expect_rc=1,
            )
            combined = proc.stderr + proc.stdout
            self.assertIn("do not match", combined.lower())
        finally:
            h.close()

    def test_no_fatal_on_parent_top_level_with_valid_store(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            top = h.workdir / "var" / "vmail"
            store = top / "vmail1"
            h._write_stat_meta(top, "nobody:nogroup", "755")
            h._write_stat_meta(store, "vmail:vmail", "700")
            proc = h.run(
                f"""
top="{top}"
detect_mail_store_directories
harden_maildir_permissions
""",
                expect_rc=0,
            )
            self.assertNotIn("Refusing to harden /var/vmail", proc.stderr + proc.stdout)
        finally:
            h.close()

    def test_mutation_old_var_vmail_guard_fails(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            top = h.workdir / "var" / "vmail"
            store = top / "vmail1"
            h._write_stat_meta(top, "nobody:nogroup", "755")
            h._write_stat_meta(store, "vmail:vmail", "700")
            reverted_verify = _mutate_revert_to_var_vmail_guard(
                _mail_store_source(),
                vmail_top=str(top),
            )
            h.snippet_path.write_text(
                _extract_mail_store_snippet(
                    _mail_store_source(),
                    verify_body_override=reverted_verify,
                ),
                encoding="utf-8",
            )
            proc = h.run(
                """
detect_mail_store_directories
verify_mail_store_ownership_before_harden
""",
                expect_rc=1,
            )
            self.assertIn("Refusing to harden", proc.stderr + proc.stdout)
            h.snippet_path.write_text(
                _extract_mail_store_snippet(_mail_store_source()),
                encoding="utf-8",
            )
            h.run(
                """
detect_mail_store_directories
verify_mail_store_ownership_before_harden
""",
                expect_rc=0,
            )
        finally:
            h.close()

    def test_strict_and_non_strict_pipefail_modes(self) -> None:
        scenarios = (
            "top_level_parent_unchanged_store_accepted",
            "wrong_store_owner_refused",
            "custom_store_path",
        )
        for name in scenarios:
            for strict in (False, True):
                with self.subTest(scenario=name, strict_e=strict):
                    method = getattr(self, f"test_{name}")
                    # Re-run body inline is heavy; call simplified checks
                    h = MailStoreHarness()
                    try:
                        h.write_map()
                        if name == "top_level_parent_unchanged_store_accepted":
                            top = h.workdir / "var" / "vmail"
                            store = top / "vmail1"
                            h._write_stat_meta(top, "nobody:nogroup", "755")
                            h._write_stat_meta(store, "vmail:vmail", "700")
                            proc = h.run(
                                "detect_mail_store_directories",
                                expect_rc=0,
                                strict_e=strict,
                            )
                            self.assertIn(str(store), proc.stdout)
                        elif name == "wrong_store_owner_refused":
                            store = h.workdir / "var" / "vmail" / "vmail1"
                            h._write_stat_meta(store, "nobody:nogroup", "755")
                            proc = h.run(
                                "detect_mail_store_directories\nverify_mail_store_ownership_before_harden",
                                expect_rc=1,
                                strict_e=strict,
                            )
                            self.assertIn("Refusing to harden", proc.stderr + proc.stdout)
                        elif name == "custom_store_path":
                            store = h.workdir / "srv" / "mail" / "store-x"
                            h._write_stat_meta(store, "vmail:vmail", "700")
                            proc = h.run(
                                "detect_mail_store_directories",
                                env={"MYSQL_STUB_CUSTOM": "1"},
                                expect_rc=0,
                                strict_e=strict,
                            )
                            self.assertIn(str(store), proc.stdout)
                    finally:
                        h.close()

    def test_mysql_option_file_removed_when_mysql_fails(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            private_tmp = h.workdir / "tmp"
            private_tmp.mkdir()
            before = 0
            proc = h.run(
                """
_read_iredmail_mailbox_map_credentials
_iredmail_vmail_mysql -e "SELECT 1" || true
""",
                env={"MYSQL_STUB_FAIL": "1", "TMPDIR": str(private_tmp)},
                expect_rc=0,
                strict_e=True,
            )
            after = sum(1 for p in private_tmp.iterdir() if p.is_file())
            self.assertEqual(before, after, proc.stderr)
        finally:
            h.close()

    def test_detection_uses_mysql_defaults_file_credentials(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            cred_log = h.workdir / "mysql_cred.log"
            h.run("detect_mail_store_directories", env={"MYSQL_CRED_LOG": str(cred_log)})
            log = cred_log.read_text(encoding="utf-8") if cred_log.exists() else ""
            self.assertIn("credentials_ok", log)
        finally:
            h.close()


class VerifyScriptMailStoreIntegrationTests(unittest.TestCase):
    def _detection_runner(self, verify_dir: Path, harness: MailStoreHarness) -> str:
        lib = verify_dir / "mail-store-detect.sh"
        if not lib.is_file():
            lib = _REPO / "scripts" / "mail-store-detect.sh"
        return f"""
set -uo pipefail
_verify_script_dir="{verify_dir}"
FAILURES=0
pass() {{ echo "[PASS] $*"; }}
fail() {{ echo "[FAIL] $*"; FAILURES=$((FAILURES + 1)); }}
_mail_store_lib=""
if [[ -f "${{_verify_script_dir}}/mail-store-detect.sh" ]]; then
  _mail_store_lib="${{_verify_script_dir}}/mail-store-detect.sh"
elif [[ -f "${{_verify_script_dir}}/../scripts/mail-store-detect.sh" ]]; then
  _mail_store_lib="${{_verify_script_dir}}/../scripts/mail-store-detect.sh"
fi
if [[ -z "$_mail_store_lib" ]]; then
  fail "mail-store-detect.sh not found (expected beside verify script or repo scripts/)"
  exit 1
fi
log_error() {{ echo "[ERROR] $*" >&2; }}
log_info() {{ :; }}
log_warn() {{ :; }}
log_ok() {{ :; }}
fatal() {{ echo "[FATAL] $*"; exit 1; }}
register_tmpfile() {{ :; }}
MAIL_STORE_DETECT_NO_FATAL=1
source "$_mail_store_lib"
if detect_mail_store_directories; then
  echo "[PASS] detect ok ${{DETECTED_MAIL_STORE_DIRS[*]}}"
else
  fail "mail store detection failed"
fi
exit "$FAILURES"
"""

    def test_verify_block_repo_layout(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            cred_log = h.workdir / "cred.log"
            env = {
                "DELTA_MAIL_STORE_MAP_FILE": str(h.map_file),
                "MAIL_STORE_TEST_PREFIX": str(h.workdir),
                "MYSQL_CRED_LOG": str(cred_log),
                "PATH": f"{h.bin_dir}:{os.environ.get('PATH', '')}",
            }
            script = self._detection_runner(_REPO / "scripts", h)
            proc = subprocess.run(
                [_bash(), "-c", script],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **env},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("[PASS] detect ok", proc.stdout)
            self.assertIn("credentials_ok", cred_log.read_text(encoding="utf-8"))
        finally:
            h.close()

    def test_verify_block_installed_layout(self) -> None:
        h = MailStoreHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            inst_dir = h.workdir / "usr" / "local" / "bin"
            inst_dir.mkdir(parents=True)
            shutil.copy2(MAIL_STORE_DETECT, inst_dir / "mail-store-detect.sh")
            env = {
                "DELTA_MAIL_STORE_MAP_FILE": str(h.map_file),
                "MAIL_STORE_TEST_PREFIX": str(h.workdir),
                "PATH": f"{h.bin_dir}:{os.environ.get('PATH', '')}",
            }
            script = self._detection_runner(inst_dir, h)
            proc = subprocess.run(
                [_bash(), "-c", script],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **env},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("[PASS] detect ok", proc.stdout)
        finally:
            h.close()

    def test_verify_block_missing_library_fails(self) -> None:
        h = MailStoreHarness()
        try:
            empty = h.workdir / "empty-bin"
            empty.mkdir()
            script = self._detection_runner(empty, h)
            proc = subprocess.run(
                [_bash(), "-c", script],
                capture_output=True,
                text=True,
                check=False,
                env=os.environ.copy(),
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("[FAIL] mail-store-detect.sh not found", proc.stdout + proc.stderr)
        finally:
            h.close()


class InstallerRegressionGrepTests(unittest.TestCase):
    def test_no_hardcoded_var_vmail_ownership_guard(self) -> None:
        combined = INSTALLER.read_text(encoding="utf-8") + MAIL_STORE_DETECT.read_text(
            encoding="utf-8"
        )
        self.assertNotRegex(combined, _HARDCODED_VMAIL_OWNERSHIP_RE)
        self.assertNotIn("verify_vmail_ownership_before_harden", combined)
        self.assertIn("detect_mail_store_directories", combined)
        self.assertNotIn("chmod o-rwx /var/vmail", combined)
        self.assertIn("mail-store-detect.sh", INSTALLER.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()