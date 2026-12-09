#!/usr/bin/env bash
# Mail store path resolution in Preflight (issue #255). Sourced only.

MAIL_STORE_MANUAL_MAX_ATTEMPTS="${MAIL_STORE_MANUAL_MAX_ATTEMPTS:-3}"

_MAIL_STORE_SYSTEM_DIRECTORY_EXACT=(
    /
    /bin
    /boot
    /dev
    /etc
    /home
    /lib
    /lib64
    /opt
    /proc
    /root # pragma: allowlist secret
    /run
    /sbin
    /srv
    /sys
    /tmp
    /usr
    /var
    /var/lib
    /var/log
    /var/spool
    /var/vmail
)

_mail_store_preflight_cleanup() {
    if declare -F cleanup >/dev/null 2>&1
    then
        cleanup
    fi
}

abort_mail_store_orderly() {
    local reason="$1"
    cat >&2 <<EOF
[ERROR] ${reason}

Installation stopped in Preflight before any system changes; nothing was modified.
EOF
    _mail_store_preflight_cleanup
    exit 1
}

abort_mail_store_no_tty() {
    cat >&2 <<'EOF'
[ERROR] Mail store could not be determined automatically and no interactive TTY is available.

Run the installer from a console or pseudo-TTY, for example:
  sudo ./delta-transit-install.sh
  # or: script -q -c './delta-transit-install.sh' /tmp/install.log

Installation stopped in Preflight before any system changes; nothing was modified.
EOF
    _mail_store_preflight_cleanup
    exit 1
}

_mail_store_path_entry_refused() {
    local entered="$1"
    [[ -z "$entered" ]] && return 0
    case "${entered,,}" in
        no|n|q|quit)
            return 0
            ;;
    esac
    return 1
}

_mail_store_path_segment_count() {
    local p="${1#/}"
    local part count=0

    [[ -n "$p" ]] || {
        printf '0'
        return 0
    }
    while IFS= read -r part
    do
        [[ -n "$part" ]] && count=$((count + 1))
    done < <(printf '%s\n' "$p" | tr '/' '\n')
    printf '%d' "$count"
}

is_mail_store_system_directory() {
    local path="$1"
    local norm candidate

    norm="$(normalize_mail_path "$path")"
    for candidate in "${_MAIL_STORE_SYSTEM_DIRECTORY_EXACT[@]}"
    do
        if [[ "$norm" == "$(normalize_mail_path "$candidate")" ]]
        then
            return 0
        fi
    done
    if [[ "$(_mail_store_path_segment_count "$norm")" -lt 2 ]]
    then
        return 0
    fi
    return 1
}

mail_store_system_directory_reject_message() {
    local path="$1"
    local norm
    norm="$(normalize_mail_path "$path")"
    if [[ "$norm" == "/var/vmail" ]]
    then
        printf '%s' \
            "Refusing mail store path /var/vmail: specify the storage node directory (for example /var/vmail/vmail1), not the top-level vmail tree."
        return 0
    fi
    printf 'Refusing system directory as mail store: %s' "$norm"
}

_check_mail_store_unit_path_soft() {
    local path="$1"
    local py err_file

    py="$(_mail_store_path_py)"
    err_file="$(mktemp)"
    if declare -F register_tmpfile >/dev/null 2>&1
    then
        register_tmpfile "$err_file"
    fi
    if ! python3 "$py" check-unit "$path" 2>"$err_file"
    then
        MAIL_STORE_VALIDATION_ERROR="$(tr -d '\n' < "$err_file")"
        rm -f "$err_file"
        return 1
    fi
    rm -f "$err_file"
    MAIL_STORE_VALIDATION_ERROR=""
    return 0
}

_validate_manual_mail_store_candidate() {
    local entered="$1"
    local resolved expected actual cross_rc cross_summary

    MAIL_STORE_VALIDATION_ERROR=""
    MAIL_STORE_CROSSCHECK_SUMMARY=""

    if [[ "$entered" != /* ]]
    then
        MAIL_STORE_VALIDATION_ERROR="Mail store path must be absolute (start with /)"
        return 1
    fi
    if is_mail_store_system_directory "$entered"
    then
        MAIL_STORE_VALIDATION_ERROR="$(mail_store_system_directory_reject_message "$entered")"
        return 1
    fi
    if ! resolved="$(realpath -e "$entered" 2>/dev/null)"
    then
        MAIL_STORE_VALIDATION_ERROR="Mail store path does not exist: ${entered}"
        return 1
    fi
    resolved="$(normalize_mail_path "$resolved")"
    if [[ ! -d "$resolved" ]]
    then
        MAIL_STORE_VALIDATION_ERROR="Mail store path is not a directory: ${resolved}"
        return 1
    fi
    if is_mail_store_system_directory "$resolved"
    then
        MAIL_STORE_VALIDATION_ERROR="$(mail_store_system_directory_reject_message "$resolved")"
        return 1
    fi
    if ! _check_mail_store_unit_path_soft "$resolved"
    then
        return 1
    fi
    expected="$(detect_dovecot_mail_store_owner)"
    actual="$(stat -c '%U:%G' "$resolved")"
    if [[ "$actual" != "$expected" ]]
    then
        MAIL_STORE_VALIDATION_ERROR="Mail store ${resolved} ownership is ${actual}; expected Dovecot mail user ${expected}"
        return 1
    fi
    cross_rc=0
    mail_store_cross_check_doveadm_under_node "$resolved" || cross_rc=$?
    case "$cross_rc" in
        0)
            MAIL_STORE_CROSSCHECK_SUMMARY="at least one Dovecot mailbox home is under ${resolved}"
            MAIL_STORE_CROSSCHECK_POSSIBLE=1
            ;;
        1)
            MAIL_STORE_VALIDATION_ERROR="Dovecot mailbox homes from doveadm are not under ${resolved}"
            return 1
            ;;
        2)
            MAIL_STORE_CROSSCHECK_SUMMARY="Dovecot cross-check unavailable (no doveadm, no mailbox users, or no homes returned)"
            MAIL_STORE_CROSSCHECK_POSSIBLE=0
            ;;
        *)
            MAIL_STORE_VALIDATION_ERROR="Dovecot cross-check failed unexpectedly (code ${cross_rc})"
            return 1
            ;;
    esac
    MAIL_STORE_RESOLVED_PATH="$resolved"
    MAIL_STORE_RESOLVED_OWNER="$actual"
    return 0
}

ask_mail_store_manual_path_confirmation() {
    local answer=""

    cat >&2 <<EOF

Mail store path summary:
  Resolved path: ${MAIL_STORE_RESOLVED_PATH}
  Owner: ${MAIL_STORE_RESOLVED_OWNER}
  Dovecot cross-check: ${MAIL_STORE_CROSSCHECK_SUMMARY}

EOF
    if ! installer_prompt_read_line \
        answer "Confirm this mail store path? Type yes or y to continue (anything else aborts): "
    then
        abort_mail_store_orderly "Mail store confirmation ended before an answer (nothing confirmed)"
    fi
    case "${answer,,}" in
        yes|y)
            return 0
            ;;
        "")
            abort_mail_store_orderly "Mail store path not confirmed (empty answer)"
            ;;
        *)
            abort_mail_store_orderly "Mail store path not confirmed"
            ;;
    esac
}

prompt_manual_mail_store_path() {
    local invalid=0 entered=""

    while [[ "$invalid" -lt "$MAIL_STORE_MANUAL_MAX_ATTEMPTS" ]]
    do
        if ! installer_prompt_read_line \
            entered "Mail store directory (absolute path to the storage node, attempt $((invalid + 1))/${MAIL_STORE_MANUAL_MAX_ATTEMPTS}): "
        then
            abort_mail_store_orderly "Mail store prompt ended before a path was entered"
        fi
        if _mail_store_path_entry_refused "$entered"
        then
            abort_mail_store_orderly "Mail store path entry refused"
        fi
        if _validate_manual_mail_store_candidate "$entered"
        then
            ask_mail_store_manual_path_confirmation
            DETECTED_MAIL_STORE_DIRS=("${MAIL_STORE_RESOLVED_PATH}")
            log_info "Using operator-entered mail store path ${MAIL_STORE_RESOLVED_PATH}"
            return 0
        fi
        log_error "${MAIL_STORE_VALIDATION_ERROR}"
        invalid=$((invalid + 1))
    done
    abort_mail_store_orderly \
        "Mail store path still invalid after ${MAIL_STORE_MANUAL_MAX_ATTEMPTS} attempts"
}

_try_existing_mail_store_conf_for_preflight() {
    local conf raw path expected actual

    conf="${MAIL_STORE_CONF:-/etc/mail-proxy/mail-store.conf}"
    if ! raw="$(read_raw_mail_store_path_from_conf "$conf")"
    then
        return 1
    fi
    path="$(normalize_mail_path "$raw")"
    if ! _check_mail_store_unit_path_soft "$path"
    then
        log_error "${MAIL_STORE_VALIDATION_ERROR}"
        abort_mail_store_orderly \
            "Existing mail-store.conf mail_store_path is not safe for systemd: ${path}"
    fi
    if [[ ! -d "$path" ]]
    then
        log_error "mail-store.conf records mail_store_path=${path}, but that directory does not exist"
        abort_mail_store_orderly \
            "Existing mail-store.conf points to a missing mail store directory (${path})"
    fi
    expected="$(detect_dovecot_mail_store_owner)"
    actual="$(stat -c '%U:%G' "$path")"
    if [[ "$actual" != "$expected" ]]
    then
        log_error "mail-store.conf path ${path} ownership is ${actual}, expected ${expected}"
        abort_mail_store_orderly \
            "Existing mail-store.conf mail store path has unexpected ownership"
    fi
    DETECTED_MAIL_STORE_DIRS=("$path")
    log_info "Using mail store path from existing ${conf} (mail_store_path=${path})"
    return 0
}

_try_autodetect_mail_store_for_preflight() {
    local primary

    MAIL_STORE_DETECT_NO_FATAL=1
    if detect_mail_store_directories
    then
        MAIL_STORE_DETECT_NO_FATAL=
        primary="$(normalize_mail_path "${DETECTED_MAIL_STORE_DIRS[0]}")"
        reject_mail_store_path_for_unit "$primary"
        if [[ ${#DETECTED_MAIL_STORE_DIRS[@]} -gt 1 ]]
        then
            log_warn "Multiple mail store nodes detected; only primary path ${primary} is supported (see mail-store.conf)"
        fi
        DETECTED_MAIL_STORE_DIRS[0]="$primary"
        log_ok "Mail store auto-detected: ${primary}"
        return 0
    fi
    MAIL_STORE_DETECT_NO_FATAL=
    DETECTED_MAIL_STORE_DIRS=()
    DETECTED_MAILBOX_HOMES=()
    return 1
}

# Resolve DETECTED_MAIL_STORE_DIRS during Preflight (before mutating phases).
preflight_resolve_mail_store() {
    log_info "Resolving Dovecot/iRedMail mail store path (Preflight)"

    if _try_autodetect_mail_store_for_preflight
    then
        return 0
    fi

    if _try_existing_mail_store_conf_for_preflight
    then
        return 0
    fi

    if ! installer_has_tty
    then
        abort_mail_store_no_tty
    fi

    log_warn "Mail store auto-detection failed; prompt for the storage node directory"
    prompt_manual_mail_store_path
}
