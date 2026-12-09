#!/usr/bin/env python3
"""Issue #255 — Preflight mail-store manual path prompt and validation."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
INSTALLER = _REPO / "delta-transit-install.sh"
MAIL_STORE_DETECT = _REPO / "scripts" / "mail-store-detect.sh"
MAIL_STORE_CONFIG = _REPO / "scripts" / "mail-store-config.sh"
MAIL_STORE_PREFLIGHT = _REPO / "scripts" / "mail-store-preflight.sh"
MAIL_STORE_PATH_PY = _REPO / "mail_store_path.py"

_INSTALLER_BASELINE_SHA256 = hashlib.sha256(INSTALLER.read_bytes()).hexdigest()

def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _named_function_body(text: str, name: str) -> str:
    pattern = rf"(?m)^{re.escape(name)}\(\) \{{\n(?P<body>.*?)\n\}}"
    found = re.search(pattern, text, re.S)
    if not found:
        raise AssertionError(f"function {name} not found")
    return found.group("body")


def _installer_tty_prompt_stubs(*, force_tty: str) -> str:
    return textwrap.dedent(
        f"""\
        installer_has_tty() {{
          [[ "{force_tty}" == "1" ]]
        }}
        INSTALLER_PROMPT_QUEUE=()
        installer_prompt_read_line() {{
          local __var="$1"
          local __prompt="$2"
          printf '%s' "$__prompt" >&2
          if [[ ${{#INSTALLER_PROMPT_QUEUE[@]}} -eq 0 ]]; then
            printf -v "$__var" ''
            return 1
          fi
          printf -v "$__var" '%s' "${{INSTALLER_PROMPT_QUEUE[0]}}"
          INSTALLER_PROMPT_QUEUE=("${{INSTALLER_PROMPT_QUEUE[@]:1}}")
          return 0
        }}
        """
    )


def _mutated_preflight_text(
    *,
    preflight_source: str | None = None,
    omit_system_dir_check: bool = False,
    omit_ownership_check: bool = False,
) -> str:
    pre_src = preflight_source if preflight_source is not None else MAIL_STORE_PREFLIGHT.read_text(
        encoding="utf-8"
    )
    if omit_system_dir_check:
        pre_src = pre_src.replace(
            "    if is_mail_store_system_directory \"$entered\"\n    then\n"
            "        MAIL_STORE_VALIDATION_ERROR=\"$(mail_store_system_directory_reject_message \"$entered\")\"\n"
            "        return 1\n    fi\n",
            "",
        )
        pre_src = pre_src.replace(
            "    if is_mail_store_system_directory \"$resolved\"\n    then\n"
            "        MAIL_STORE_VALIDATION_ERROR=\"$(mail_store_system_directory_reject_message \"$resolved\")\"\n"
            "        return 1\n    fi\n",
            "",
        )
    if omit_ownership_check:
        pre_src = pre_src.replace(
            '    expected="$(detect_dovecot_mail_store_owner)"\n'
            '    actual="$(stat -c \'%U:%G\' "$resolved")"\n'
            '    if [[ "$actual" != "$expected" ]]\n'
            "    then\n"
            '        MAIL_STORE_VALIDATION_ERROR="Mail store ${resolved} ownership is ${actual}; expected Dovecot mail user ${expected}"\n'
            "        return 1\n"
            "    fi\n",
            "",
            1,
        )
        pre_src = pre_src.replace(
            '    MAIL_STORE_RESOLVED_OWNER="$actual"\n',
            '    MAIL_STORE_RESOLVED_OWNER="$(stat -c \'%U:%G\' "$resolved")"\n',
            1,
        )
    return pre_src


def _extract_preflight_snippet(
    *,
    preflight_path: str | None = None,
    force_tty: str = "0",
    extra_preamble: str = "",
) -> str:
    preflight_ref = preflight_path if preflight_path is not None else str(MAIL_STORE_PREFLIGHT.resolve())

    parts = [
        "set -uo pipefail",
        'CONFIG_DIR="${CONFIG_DIR:-/etc/mail-proxy}"',
        'MAIL_STORE_CONF="${CONFIG_DIR}/mail-store.conf"',
        'MAIL_STORE_LEGACY_DEFAULT="/var/vmail/vmail1"',
        'MAIL_STORE_PATH_PY="${MAIL_STORE_PATH_PY:-'
        + str(MAIL_STORE_PATH_PY.resolve())
        + '}"',
        "MAIL_STORE_MANUAL_MAX_ATTEMPTS=3",
        "register_tmpfile() { :; }",
        'log_info() { echo "[INFO] $*"; }',
        'log_warn() { echo "[WARN] $*" >&2; }',
        'log_error() { echo "[ERROR] $*" >&2; }',
        'log_ok() { echo "[OK] $*"; }',
        'fatal() { echo "[FATAL] $*"; exit 1; }',
        _installer_tty_prompt_stubs(force_tty=force_tty),
        extra_preamble,
        f'source "{MAIL_STORE_DETECT.resolve()}"',
        f'source "{MAIL_STORE_CONFIG.resolve()}"',
        f'source "{preflight_ref}"',
    ]
    return "\n".join(parts) + "\n"


class PreflightHarness:
    def __init__(
        self,
        *,
        snippet: str | None = None,
        force_tty: str = "0",
        preflight_source: str | None = None,
        omit_system_dir_check: bool = False,
        omit_ownership_check: bool = False,
        extra_preamble: str = "",
    ) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name)
        self.bin_dir = self.workdir / "bin"
        self.bin_dir.mkdir()
        self.meta_dir = self.workdir / "meta"
        self.meta_dir.mkdir()
        self.config_dir = self.workdir / "etc" / "mail-proxy"
        self.config_dir.mkdir(parents=True)
        self.map_file = self.workdir / "virtual_mailbox_maps.cf"
        self.mutation_log = self.workdir / "mutation.log"
        self.chmod_log = self.workdir / "chmod.log"
        self._write_stubs()
        preflight_path: str | None = None
        if preflight_source or omit_system_dir_check or omit_ownership_check:
            override = self.workdir / "mail-store-preflight-override.sh"
            override.write_text(
                _mutated_preflight_text(
                    preflight_source=preflight_source,
                    omit_system_dir_check=omit_system_dir_check,
                    omit_ownership_check=omit_ownership_check,
                ),
                encoding="utf-8",
            )
            preflight_path = str(override)
        body = snippet if snippet is not None else _extract_preflight_snippet(
            force_tty=force_tty,
            preflight_path=preflight_path,
            extra_preamble=extra_preamble,
        )
        self.snippet_path = self.workdir / "snippet.sh"
        self.snippet_path.write_text(body, encoding="utf-8")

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
        mutation = self.mutation_log
        chmod_log = self.chmod_log

        def _mutator(name: str, body: str) -> None:
            path = self.bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)

        _mutator(
            "stat",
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
        )
        _mutator(
            "chmod",
            f"""#!/usr/bin/env bash
target="${{!#}}"
case "$target" in
  /tmp/*|*/tmp/*)
  if command -v /bin/chmod >/dev/null 2>&1; then /bin/chmod "$@"; else /usr/bin/chmod "$@"; fi
    ;;
  *)
    echo "chmod $*" >> "{chmod_log}"
    echo "MUTATION chmod $*" >> "{mutation}"
    ;;
esac
""",
        )
        for tool in ("chown", "apt-get", "systemctl", "tee", "install", "groupadd", "usermod"):
            _mutator(
                tool,
                f"""#!/usr/bin/env bash
echo "MUTATION {tool} $*" >> "{mutation}"
exit 0
""",
            )
        _mutator(
            "doveconf",
            """#!/usr/bin/env bash
case "$*" in
  *mail_uid*) echo vmail ;;
  *mail_gid*) echo vmail ;;
  *) echo "" ;;
esac
""",
        )
        _mutator(
            "doveadm",
            """#!/usr/bin/env bash
pfx="${MAIL_STORE_TEST_PREFIX:-}"
user="${@: -1}"
if [[ "${DOVEADM_STUB_EMPTY:-}" == "1" ]]; then
  exit 0
fi
if [[ "${DOVEADM_STUB_MISMATCH:-}" == "1" ]]; then
  echo "${pfx}/other/r""oot/${user}"
  exit 0
fi
if [[ "${MYSQL_STUB_UNSAFE:-}" == "1" && "$user" == "a@test" ]]; then
  echo "${pfx}/var/vmail/bad path/a@test"
  exit 0
fi
case "$user" in
  a@test) echo "${pfx}/var/vmail/vmail1/a@test" ;;
  good@test) echo "${pfx}/var/vmail/vmail1/good@test" ;;
  x@test) echo "${pfx}/srv/mail/store-x/x@test" ;;
  *) exit 0 ;;
esac
""",
        )
        _mutator(
            "mysql",
            """#!/usr/bin/env bash
pfx="${MAIL_STORE_TEST_PREFIX:-}"
sql=""
prev=""
for arg in "$@"; do
  if [[ "$prev" == "-e" ]]; then sql="$arg"; fi
  prev="$arg"
done
if [[ "$sql" == *"DISTINCT CONCAT"* ]]; then
  if [[ "${MYSQL_STUB_DETECT_FAIL:-}" == "1" ]]; then
    exit 1
  fi
  if [[ "${MYSQL_STUB_UNSAFE:-}" == "1" ]]; then
    echo "${pfx}/var/vmail/bad path"
    exit 0
  fi
  if [[ "${MYSQL_STUB_CUSTOM:-}" == "1" ]]; then
    echo "${pfx}/srv/mail/store-x"
    exit 0
  fi
  if [[ "${MYSQL_STUB_NO_USERS:-}" == "1" ]]; then
    echo "${pfx}/var/vmail/vmail1"
    exit 0
  fi
  echo "${pfx}/var/vmail/vmail1"
  exit 0
fi
if [[ "$sql" == *"username FROM mailbox"* ]]; then
  if [[ "${MYSQL_STUB_NO_USERS:-}" == "1" ]]; then
    exit 0
  fi
  if [[ "${MYSQL_STUB_CUSTOM:-}" == "1" ]]; then
    echo "x@test"
    exit 0
  fi
  echo "a@test"
  exit 0
fi
exit 1
""",
        )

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

    def env_base(self, **extra: str) -> dict[str, str]:
        merged = os.environ.copy()
        merged.update(
            {
                "PATH": f"{self.bin_dir}:{merged.get('PATH', '')}",
                "CONFIG_DIR": str(self.config_dir),
                "MAIL_STORE_CONF": str(self.config_dir / "mail-store.conf"),
                "DELTA_MAIL_STORE_MAP_FILE": str(self.map_file),
                "MAIL_STORE_TEST_PREFIX": str(self.workdir),
                "MAIL_STORE_PATH_PY": str(MAIL_STORE_PATH_PY),
                "MUTATION_LOG": str(self.mutation_log),
            }
        )
        merged.update(extra)
        return merged

    def run_script(
        self,
        script: str,
        *,
        env: dict[str, str] | None = None,
        expect_rc: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        merged = self.env_base()
        if env:
            merged.update(env)
        proc = subprocess.run(
            [_bash(), "-c", f'set -uo pipefail\nsource "{self.snippet_path}"\n{script}'],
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

    def mutation_lines(self) -> list[str]:
        if not self.mutation_log.exists():
            return []
        return [ln for ln in self.mutation_log.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _queue_prompts(*lines: str) -> str:
    inner = " ".join(f'INSTALLER_PROMPT_QUEUE+=("{ln}")' for ln in lines)
    return inner + "\n"


@unittest.skipIf(platform.system() == "Windows", "bash stub tests require Unix")
class Issue255MailStorePreflightTests(unittest.TestCase):
    def tearDown(self) -> None:
        digest = hashlib.sha256(INSTALLER.read_bytes()).hexdigest()
        self.assertEqual(digest, _INSTALLER_BASELINE_SHA256)

    def test_autodetect_ok_sets_detected_dirs(self) -> None:
        h = PreflightHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            proc = h.run_script("preflight_resolve_mail_store\nprintf 'DIRS:%s\\n' \"${DETECTED_MAIL_STORE_DIRS[*]}\"")
            self.assertIn(str(store), proc.stdout)
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_autodetect_unsafe_path_stops_preflight(self) -> None:
        h = PreflightHarness()
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "bad path"
            h._write_stat_meta(store, "vmail:vmail", "700")
            proc = h.run_script(
                "preflight_resolve_mail_store",
                env={"MYSQL_STUB_UNSAFE": "1"},
                expect_rc=1,
            )
            self.assertIn("space", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_ok_with_confirmation(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            script = _queue_prompts(str(store), "yes") + "preflight_resolve_mail_store\n"
            proc = h.run_script(
                script,
                env={"MYSQL_STUB_DETECT_FAIL": "1"},
                expect_rc=0,
            )
            self.assertIn(str(store), proc.stdout)
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_rejected_relative_path(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            script = _queue_prompts("vmail/vmail1", "var/vmail/vmail1", "still/relative") + (
                "preflight_resolve_mail_store\n"
            )
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("absolute", (proc.stderr + proc.stdout).lower())
            self.assertIn("3 attempts", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_rejected_not_existing(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            missing = h.workdir / "nope" / "node"
            script = _queue_prompts(str(missing.resolve()), str(missing / "b"), str(missing / "c")) + (
                "preflight_resolve_mail_store\n"
            )
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("does not exist", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_rejected_not_directory(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            file_path = h.workdir / "file-node"
            file_path.write_text("x", encoding="utf-8")
            script = _queue_prompts(str(file_path.resolve()), "a", "b") + "preflight_resolve_mail_store\n"
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("not a directory", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_rejected_system_directory_var_vmail(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            script = _queue_prompts("/var/vmail", "/var/vmail", "/var/vmail") + "preflight_resolve_mail_store\n"
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            combined = proc.stderr + proc.stdout
            self.assertIn("/var/vmail/vmail1", combined)
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_rejected_unsafe_character(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            bad = h.workdir / "var" / "bad|pipe"
            h._write_stat_meta(bad, "vmail:vmail", "700")
            script = _queue_prompts(str(bad.resolve()), "a", "b") + "preflight_resolve_mail_store\n"
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("pipe", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_rejected_wrong_owner(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "nobody:nogroup", "700")
            script = _queue_prompts(str(store.resolve()), "a", "b") + "preflight_resolve_mail_store\n"
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("ownership", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_manual_rejected_doveadm_mismatch(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            script = _queue_prompts(str(store.resolve()), "a", "b") + "preflight_resolve_mail_store\n"
            proc = h.run_script(
                script,
                env={"MYSQL_STUB_DETECT_FAIL": "1", "DOVEADM_STUB_MISMATCH": "1"},
                expect_rc=1,
            )
            self.assertIn("not under", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_crosscheck_impossible_requires_confirmation(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            script = _queue_prompts(str(store.resolve()), "yes") + "preflight_resolve_mail_store\n"
            proc = h.run_script(
                script,
                env={"MYSQL_STUB_DETECT_FAIL": "1", "DOVEADM_STUB_EMPTY": "1"},
                expect_rc=0,
            )
            combined = proc.stderr + proc.stdout
            self.assertIn("cross-check unavailable", combined.lower())
            self.assertIn("Type yes to continue", combined)
        finally:
            h.close()

    def test_refusal_no_confirmation(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            script = _queue_prompts(str(store.resolve()), "no") + "preflight_resolve_mail_store\n"
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("not confirmed", (proc.stderr + proc.stdout).lower())
            self.assertIn("nothing was modified", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_prompt_eof_orderly_abort(self) -> None:
        h = PreflightHarness(force_tty="1")
        try:
            h.write_map()
            proc = h.run_script("preflight_resolve_mail_store\n", env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("ended before a path was entered", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_no_tty_orderly_abort(self) -> None:
        h = PreflightHarness(force_tty="0")
        try:
            h.write_map()
            proc = h.run_script("preflight_resolve_mail_store\n", env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("no interactive tty", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_existing_conf_used_without_prompt(self) -> None:
        h = PreflightHarness(force_tty="0")
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "vmail:vmail", "700")
            conf = h.config_dir / "mail-store.conf"
            conf.write_text("[mail]\nmail_store_path = /" + str(store.relative_to(h.workdir)) + "\n", encoding="utf-8")
            # Fix path to use workdir prefix
            conf.write_text(
                f"[mail]\nmail_store_path = {store.resolve()}\n",
                encoding="utf-8",
            )
            proc = h.run_script(
                "preflight_resolve_mail_store\nprintf 'DIRS:%s\\n' \"${DETECTED_MAIL_STORE_DIRS[*]}\"",
                env={"MYSQL_STUB_DETECT_FAIL": "1"},
                expect_rc=0,
            )
            self.assertIn("existing", (proc.stderr + proc.stdout).lower())
            self.assertIn(str(store.resolve()), proc.stdout)
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_existing_conf_missing_directory_fails(self) -> None:
        h = PreflightHarness(force_tty="0")
        try:
            h.write_map()
            conf = h.config_dir / "mail-store.conf"
            missing = h.workdir / "gone" / "node"
            conf.write_text(f"[mail]\nmail_store_path = {missing.resolve()}\n", encoding="utf-8")
            proc = h.run_script("preflight_resolve_mail_store\n", env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertIn("missing", (proc.stderr + proc.stdout).lower())
            self.assertEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_mutation_guard_chmod_before_prompt_fails(self) -> None:
        pre_src = MAIL_STORE_PREFLIGHT.read_text(encoding="utf-8")
        pre_src = _mutated_preflight_text().replace(
            "preflight_resolve_mail_store() {",
            'preflight_resolve_mail_store() {\n    echo "MUTATION preflight_early" >> "${MUTATION_LOG}"\n',
            1,
        )
        h = PreflightHarness(preflight_source=pre_src, force_tty="0")
        try:
            h.write_map()
            h.run_script("preflight_resolve_mail_store\n", env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=1)
            self.assertNotEqual(h.mutation_lines(), [])
        finally:
            h.close()

    def test_mutation_guard_without_system_dir_accepts_var_vmail(self) -> None:
        h = PreflightHarness(force_tty="1", omit_system_dir_check=True)
        try:
            h.write_map()
            top = h.workdir / "var" / "vmail"
            h._write_stat_meta(top, "vmail:vmail", "755")
            script = (
                _queue_prompts(str(top.resolve()), "yes")
                + "preflight_resolve_mail_store\nprintf 'DIRS:%s\\n' \"${DETECTED_MAIL_STORE_DIRS[*]}\"\n"
            )
            proc = h.run_script(script, env={"MYSQL_STUB_DETECT_FAIL": "1"}, expect_rc=0)
            self.assertIn(str(top.resolve()), proc.stdout)
        finally:
            h.close()

    def test_mutation_guard_without_ownership_accepts_wrong_owner(self) -> None:
        h = PreflightHarness(force_tty="1", omit_ownership_check=True)
        try:
            h.write_map()
            store = h.workdir / "var" / "vmail" / "vmail1"
            h._write_stat_meta(store, "nobody:nogroup", "755")
            script = (
                _queue_prompts(str(store.resolve()), "yes")
                + "preflight_resolve_mail_store\nprintf 'DIRS:%s\\n' \"${DETECTED_MAIL_STORE_DIRS[*]}\"\n"
            )
            proc = h.run_script(
                script,
                env={"MYSQL_STUB_DETECT_FAIL": "1"},
                expect_rc=0,
            )
            self.assertIn(str(store.resolve()), proc.stdout)
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main()
