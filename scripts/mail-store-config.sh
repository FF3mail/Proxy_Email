#!/usr/bin/env bash
# Mail store path configuration for installer/systemd (issue #256). Sourced only.

# shellcheck disable=SC2034
MAIL_STORE_LEGACY_DEFAULT="${MAIL_STORE_LEGACY_DEFAULT:-/var/vmail/vmail1}"

_mail_store_path_py() {
    if [[ -n "${MAIL_STORE_PATH_PY:-}" ]]
    then
        printf '%s' "$MAIL_STORE_PATH_PY"
        return 0
    fi
    local src_tree
    src_tree="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    printf '%s' "${src_tree}/mail_store_path.py"
}

reject_mail_store_path_for_unit() {
    local p="$1" py err_file
    py="$(_mail_store_path_py)"
    err_file="$(mktemp)"
    if declare -F register_tmpfile >/dev/null 2>&1
    then
        register_tmpfile "$err_file"
    fi
    if ! python3 "$py" check-unit "$p" 2>"$err_file"
    then
        fatal "$(tr -d '\n' < "$err_file")"
    fi
    rm -f "$err_file"
}

read_configured_mail_store_path() {
    local conf="${1:-${MAIL_STORE_CONF:-/etc/mail-proxy/mail-store.conf}}"
    local py
    py="$(_mail_store_path_py)"
    python3 "$py" read-effective --conf "$conf" --legacy "$MAIL_STORE_LEGACY_DEFAULT"
}

# Raw mail_store_path from conf only (no legacy fallback); returns 1 when absent.
read_raw_mail_store_path_from_conf() {
    local conf="${1:-${MAIL_STORE_CONF:-/etc/mail-proxy/mail-store.conf}}"
    local py err_file path rc
    py="$(_mail_store_path_py)"
    err_file="$(mktemp)"
    if declare -F register_tmpfile >/dev/null 2>&1
    then
        register_tmpfile "$err_file"
    fi
    path="$(python3 "$py" read-raw --conf "$conf" 2>"$err_file")" && rc=0 || rc=$?
    if [[ "$rc" -eq 3 ]]
    then
        rm -f "$err_file"
        return 1
    fi
    if [[ "$rc" -ne 0 ]]
    then
        fatal "$(tr -d '\n' < "$err_file")"
    fi
    rm -f "$err_file"
    printf '%s' "$path"
}

write_mail_store_config() {
    local detected conf py action rc stderr_file line

    if [[ "${#DETECTED_MAIL_STORE_DIRS[@]}" -eq 0 ]]
    then
        detect_mail_store_directories || return 1
    fi

    detected="$(normalize_mail_path "${DETECTED_MAIL_STORE_DIRS[0]}")"
    if [[ ${#DETECTED_MAIL_STORE_DIRS[@]} -gt 1 ]]
    then
        log_warn "Multiple mail store nodes detected; mail-store.conf uses primary path ${detected}"
    fi

    conf="${MAIL_STORE_CONF:-/etc/mail-proxy/mail-store.conf}"
    py="$(_mail_store_path_py)"

    reject_mail_store_path_for_unit "$detected"

    stderr_file="$(mktemp)"
    if declare -F register_tmpfile >/dev/null 2>&1
    then
        register_tmpfile "$stderr_file"
    fi
    rc=0
    action="$(python3 "$py" provision --conf "$conf" --detected "$detected" 2>"$stderr_file")" || rc=$?
    if [[ -s "$stderr_file" ]]
    then
        while IFS= read -r line
        do
            case "$line" in
                "[WARN]"*)
                    log_warn "${line#\[WARN\] }"
                    ;;
                "[ERROR]"*)
                    log_error "${line#\[ERROR\] }"
                    ;;
                *)
                    log_error "$line"
                    ;;
            esac
        done < "$stderr_file"
    fi
    rm -f "$stderr_file"
    if [[ "$rc" -ne 0 ]]
    then
        fatal "mail-store.conf provisioning refused: invalid existing mail_store_path"
    fi
    case "$action" in
        written|provisioned)
            log_info "Writing mail-store.conf (mail_store_path=${detected})"
            log_ok "mail-store.conf provisioned"
            ;;
        unchanged)
            log_info "mail-store.conf already records mail_store_path=${detected}"
            ;;
        kept)
            ;;
        *)
            fatal "unexpected mail-store provision action: ${action}"
            ;;
    esac
}
