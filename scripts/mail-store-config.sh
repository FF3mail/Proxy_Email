#!/usr/bin/env bash
# Mail store path configuration for installer/systemd (issue #256). Sourced only.

# shellcheck disable=SC2034
MAIL_STORE_LEGACY_DEFAULT="${MAIL_STORE_LEGACY_DEFAULT:-/var/vmail/vmail1}"

reject_mail_store_path_for_unit() {
    local p="$1"
    if [[ -z "$p" ]]
    then
        fatal "Invalid mail store path for systemd unit (not absolute): <empty>"
    fi
    if ! python3 - "$p" <<'PY'
import sys

path = sys.argv[1]
if not path.startswith("/"):
    sys.exit(2)
if any(ch in path for ch in " \t\n\r\0"):
    sys.exit(3)
PY
    then
        case "$?" in
            2)
                fatal "Invalid mail store path for systemd unit (not absolute): ${p}"
                ;;
            *)
                fatal "Invalid mail store path for systemd unit (injection rejected): ${p}"
                ;;
        esac
    fi
}

read_configured_mail_store_path() {
    local conf="${1:-${MAIL_STORE_CONF:-/etc/mail-proxy/mail-store.conf}}"
    python3 - "$conf" "$MAIL_STORE_LEGACY_DEFAULT" <<'PY'
import configparser
import os
import sys

conf_file, legacy = sys.argv[1], sys.argv[2]
if not os.path.isfile(conf_file):
    print(legacy)
    raise SystemExit(0)
cfg = configparser.ConfigParser()
cfg.read(conf_file, encoding="utf-8")
if "mail" not in cfg or not cfg.has_option("mail", "mail_store_path"):
    print(legacy)
    raise SystemExit(0)
raw = cfg.get("mail", "mail_store_path", fallback="").strip()
if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
    raw = raw[1:-1].strip()
if not raw:
    print(legacy)
    raise SystemExit(0)
print(raw.rstrip("/"))
PY
}

write_mail_store_config() {
    local detected existing

    if [[ "${#DETECTED_MAIL_STORE_DIRS[@]}" -eq 0 ]]
    then
        detect_mail_store_directories || return 1
    fi

    detected="$(normalize_mail_path "${DETECTED_MAIL_STORE_DIRS[0]}")"
    if [[ ${#DETECTED_MAIL_STORE_DIRS[@]} -gt 1 ]]
    then
        log_warn "Multiple mail store nodes detected; mail-store.conf uses primary path ${detected}"
    fi

    local conf="${MAIL_STORE_CONF:-/etc/mail-proxy/mail-store.conf}"
    if [[ -f "$conf" ]]
    then
        existing="$(read_configured_mail_store_path "$conf")"
        if [[ "$existing" != "$detected" ]]
        then
            log_warn "mail-store.conf keeps existing mail_store_path=${existing} (newly detected: ${detected})"
        else
            log_info "mail-store.conf already records mail_store_path=${existing}"
        fi
        return 0
    fi

    log_info "Writing mail-store.conf (mail_store_path=${detected})"
    if ! MAIL_STORE_DETECTED_PATH="$detected" python3 - "$conf" <<'PY'
import configparser
import os
import sys

out_file = sys.argv[1]
path = os.environ.get("MAIL_STORE_DETECTED_PATH", "")
if not path or not path.startswith("/"):
    sys.exit("invalid MAIL_STORE_DETECTED_PATH")
if any(ch in path for ch in " \t\n\r\0"):
    sys.exit("invalid MAIL_STORE_DETECTED_PATH characters")

cfg = configparser.ConfigParser()
cfg["mail"] = {"mail_store_path": path.rstrip("/")}
tmp = out_file + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    cfg.write(f)
os.chmod(tmp, 0o644)
os.replace(tmp, out_file)
PY
    then
        fatal "mail-store.conf write failed"
    fi
    chmod 0644 "$conf"
    if [[ "$(id -u)" -eq 0 ]]
    then
        chown root:root "$conf"  # pragma: allowlist secret
    fi
    log_ok "mail-store.conf provisioned"
}