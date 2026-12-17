#!/usr/bin/env python3
"""Issue #288 — create_base_directories must not break existing CONFIG_DIR permissions."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent  # pragma: allowlist secret
INSTALLER = _REPO / "delta-transit-install.sh"


def _bash() -> str:
    return os.environ.get("DELTA_TEST_BASH", "bash")


def _run_phase(
    tmp: Path,
    *,
    config_preexists: bool,
    config_mode: int = 0o750,
    log_path: Path,
) -> subprocess.CompletedProcess[str]:
    base = tmp / "layout"
    inst_dir = base / "opt" / "delta-transit"
    config_dir = base / "etc" / "mail-proxy"
    log_dir = base / "var" / "log" / "mail-proxy"
    temp_dir = base / "var" / "spool" / "mail-proxy" / "tmp"
    group_logs = "mail-proxy-logs-test"
    group_crypto = "mail-proxy-crypto-test"

    if config_preexists:
        config_dir.mkdir(parents=True)
        os.chmod(config_dir, config_mode)
        # Distinct owner semantics: group bit set via chmod; record mode for assertions.
        sentinel = config_dir / "db.conf"
        sentinel.write_text("[db]\n", encoding="utf-8")

    stub_install = textwrap.dedent(
        f"""
        INSTALL_CALL_LOG="{log_path}"

        install() {{
          local args=("$@")
          printf '%s\\n' "${{args[@]}}" >> "$INSTALL_CALL_LOG"
          local d=0 mode="" owner="" group="" paths=()
          local i=0
          while (( i < ${{#args[@]}} )); do
            case "${{args[i]}}" in
              -d) d=1; ((i++)) || true ;;
              -m) mode="${{args[i+1]}}"; ((i+=2)) || true ;;
              -o) owner="${{args[i+1]}}"; ((i+=2)) || true ;;
              -g) group="${{args[i+1]}}"; ((i+=2)) || true ;;
              -*) ((i++)) || true ;;
              *) paths+=("${{args[i]}}"); ((i++)) || true ;;
            esac
          done
          for p in "${{paths[@]}}"; do
            if [[ -d "$p" ]] && [[ "$p" == "{config_dir}" ]]; then
              # Simulate privileged install resetting ownership (issue #288 trigger).
              if [[ -n "$mode" ]]; then chmod "$mode" "$p" || true; fi
              if [[ -n "$owner" ]] && [[ -n "$group" ]]; then
                chown "$owner:$group" "$p" 2>/dev/null || true
              fi
            else
              mkdir -p "$p"
              [[ -n "$mode" ]] && chmod "$mode" "$p" || true
            fi
          done
          return 0
        }}
        """
    )

    runner = textwrap.dedent(
        f"""
        #!/usr/bin/env bash
        set -euo pipefail
        {stub_install}
        cd "{_REPO}"
        source "./delta-transit-install.sh"
        INSTALL_ROOT="{inst_dir}"  # pragma: allowlist secret
        CONFIG_DIR="{config_dir}"
        LOG_DIR="{log_dir}"
        TEMP_DIR="{temp_dir}"
        GROUP_LOGS="{group_logs}"
        GROUP_CRYPTO="{group_crypto}"
        create_base_directories
        stat -c '%a %U %G' "{config_dir}"
        """
    )
    script = tmp / "run_create_base_directories.sh"
    script.write_text(runner, encoding="utf-8")
    script.chmod(0o755)
    log_path.write_text("", encoding="utf-8")
    before_mode = config_dir.stat().st_mode if config_preexists else None

    proc = subprocess.run(
        [_bash(), str(script)],
        cwd=_REPO,
        text=True,
        capture_output=True,
        check=False,
    )
    proc._test_before_mode = before_mode  # type: ignore[attr-defined]
    proc._test_config_dir = config_dir  # type: ignore[attr-defined]
    proc._test_log_path = log_path  # type: ignore[attr-defined]
    return proc


class CreateBaseDirectoriesConfigDirTests(unittest.TestCase):
    def test_existing_config_dir_not_touched_by_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            log_path = tmp / "install.log"
            proc = _run_phase(tmp, config_preexists=True, config_mode=0o750, log_path=log_path)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            config_dir: Path = proc._test_config_dir  # type: ignore[attr-defined]
            before_mode = proc._test_before_mode  # type: ignore[attr-defined]
            self.assertIsNotNone(before_mode)
            self.assertEqual(config_dir.stat().st_mode & 0o7777, before_mode & 0o7777)

            log_text = log_path.read_text(encoding="utf-8")
            config_calls = [
                line
                for line in log_text.splitlines()
                if str(config_dir) in line
            ]
            self.assertEqual(
                config_calls,
                [],
                "existing CONFIG_DIR must not invoke install (issue #288)",
            )

    def test_fresh_config_dir_created_like_packages_phase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            log_path = tmp / "install.log"
            proc = _run_phase(tmp, config_preexists=False, log_path=log_path)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            config_dir: Path = proc._test_config_dir  # type: ignore[attr-defined]
            self.assertTrue(config_dir.is_dir())
            self.assertEqual(stat.S_IMODE(config_dir.stat().st_mode), 0o750)

            log_text = log_path.read_text(encoding="utf-8")
            self.assertRegex(
                log_text,
                re.escape(str(config_dir)),
                "fresh CONFIG_DIR must be created via install",
            )
            joined = "\n".join(log_text.splitlines())
            self.assertIn("-m", joined)
            self.assertIn("0750", joined)

    def test_secure_config_directory_sets_crypto_group_after_base(self) -> None:
        """Full fresh path: base then secure_config_directory (production end state)."""
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            base = tmp / "layout"
            inst_dir = base / "opt" / "delta-transit"
            config_dir = base / "etc" / "mail-proxy"
            log_dir = base / "var" / "log" / "mail-proxy"
            temp_dir = base / "var" / "spool" / "mail-proxy" / "tmp"
            group_crypto = "mail-proxy-crypto-test"

            log_path = tmp / "install_secure.log"
            stub_install = textwrap.dedent(
                f"""
                INSTALL_CALL_LOG="{log_path}"

                install() {{
                  local args=("$@")
                  printf '%s\\n' "${{args[@]}}" >> "$INSTALL_CALL_LOG"
                  local mode="" group="" paths=()
                  local i=0
                  while (( i < ${{#args[@]}} )); do
                    case "${{args[i]}}" in
                      -d) ((i++)) || true ;;
                      -m) mode="${{args[i+1]}}"; ((i+=2)) || true ;;
                      -o) ((i+=2)) || true ;;
                      -g) group="${{args[i+1]}}"; ((i+=2)) || true ;;
                      -*) ((i++)) || true ;;
                      *) paths+=("${{args[i]}}"); ((i++)) || true ;;
                    esac
                  done
                  for p in "${{paths[@]}}"; do
                    mkdir -p "$p"
                    [[ -n "$mode" ]] && chmod "$mode" "$p" || true
                  done
                  return 0
                }}
                """
            )
            runner = textwrap.dedent(
                f"""
                #!/usr/bin/env bash
                set -euo pipefail
                {stub_install}
                cd "{_REPO}"
                source "./delta-transit-install.sh"
                INSTALL_ROOT="{inst_dir}"  # pragma: allowlist secret
                CONFIG_DIR="{config_dir}"
                LOG_DIR="{log_dir}"
                TEMP_DIR="{temp_dir}"
                GROUP_LOGS="mail-proxy-logs-test"
                GROUP_CRYPTO="{group_crypto}"
                create_base_directories
                secure_config_directory
                stat -c '%a' "{config_dir}"
                """
            )
            script = tmp / "run_secure.sh"
            script.write_text(runner, encoding="utf-8")
            script.chmod(0o755)
            log_path.write_text("", encoding="utf-8")
            proc = subprocess.run(
                [_bash(), str(script)],
                cwd=_REPO,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertEqual(proc.stdout.strip(), "750")
            log_text = log_path.read_text(encoding="utf-8")
            self.assertIn(str(config_dir), log_text)
            self.assertIn(
                group_crypto,
                log_text,
                "secure_config_directory must install CONFIG_DIR with GROUP_CRYPTO",
            )


if __name__ == "__main__":
    unittest.main()