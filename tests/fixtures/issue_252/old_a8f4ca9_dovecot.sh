# Frozen copy of configure_limits.sh Dovecot-related functions at commit
# a8f4ca9d575b28ccfd6abcd2ba7ba2de861993ae (audit baseline before round 3).
# Used only by issue #252 tests to prove F3 failure-key regression and
# signal/cleanup regression without invoking git in CI. No secrets.
is_configure_limits_backup_path() {
    [[ "$1" == *.bak_* ]]
}

backup_file() {
    local file="$1"
    [[ -f "$file" ]] || { log_warn "Backup skipped, not found: $file"; return 0; }
    if is_configure_limits_backup_path "$file"; then
        log_warn "Backup skipped, configure_limits backup file: $file"
        return 0
    fi

    local backup="${file}.bak_$(date +%Y%m%d_%H%M%S_%N)"
    cp -a "$file" "$backup" || { log_error "Backup failed: $backup"; return 1; }
    [[ -f "$backup" ]]     || { log_error "Backup verify failed: $backup"; return 1; }
    BACKUP_MAP["$file"]="$backup"
    log_info "Backup: $backup"
}

# -----------------------------------------------------------------------------
# PHP / Dovecot — универсальный set-or-add
#
# FIX-CL-1: ищем ТОЛЬКО раскомментированные строки (без ведущего '#').
# Паттерн grep/sed намеренно не совпадает с закомментированными строками,
# чтобы не «активировать» закомментированные параметры.
# -----------------------------------------------------------------------------

# Для PHP .ini — формат "key = value" (пробелы опциональны)
php_set_param() {
    local file="$1" key="$2" value="$3"

    if grep -Eq "^[[:space:]]*${key}[[:space:]]*=" "$file" 2>/dev/null; then
        sed -i -E "s|^([[:space:]]*)${key}([[:space:]]*)=.*|\1${key}\2= ${value}|" "$file"
    else
        printf "\n%s = %s\n" "$key" "$value" >> "$file"
    fi
}

php_pool_set_param() {
    local file="$1" key="$2" value="$3"

    if grep -Eq "^[[:space:]]*;?[[:space:]]*${key}[[:space:]]*=" "$file" 2>/dev/null; then
        sed -i -E "s|^[[:space:]]*;?[[:space:]]*${key}([[:space:]]*)=.*|${key}\1= ${value}|" "$file"
    else
        printf "\n%s = %s\n" "$key" "$value" >> "$file"
    fi
}

detect_php_fpm_environment() {
    PHP_FPM_VERSION="$(
        find /etc/php -mindepth 3 -maxdepth 3 -path '*/fpm/php.ini' 2>/dev/null \
            | sed 's|/etc/php/||;s|/fpm/php.ini||' \
            | sort -V \
            | tail -1
    )"

    if [[ -z "$PHP_FPM_VERSION" ]]; then
        log_error "PHP-FPM not found: no /etc/php/*/fpm/php.ini"
        return 1
    fi

    if [[ "$(printf '%s\n' "$PHP_FPM_MIN_VERSION" "$PHP_FPM_VERSION" | sort -V | tail -1)" != "$PHP_FPM_VERSION" ]]; then
        log_error "PHP ${PHP_FPM_VERSION} is below minimum ${PHP_FPM_MIN_VERSION}"
        return 1
    fi

    PHP_INI="/etc/php/${PHP_FPM_VERSION}/fpm/php.ini"
    PHP_FPM_POOL_CONF="/etc/php/${PHP_FPM_VERSION}/fpm/pool.d/www.conf"
    PHP_FPM_SERVICE="php${PHP_FPM_VERSION}-fpm"

    if ! systemctl list-unit-files --no-pager "${PHP_FPM_SERVICE}.service" 2>/dev/null \
        | awk '{print $1}' | grep -qx "${PHP_FPM_SERVICE}.service"
    then
        local fallback=""
        fallback="$(
            systemctl list-unit-files --no-pager 'php*-fpm.service' 2>/dev/null \
                | awk '/^php[0-9.]+\-fpm\.service/ {print $1; exit}' \
                | sed 's/\.service$//'
        )"
        if [[ -n "$fallback" ]]; then
            log_warn "Unit ${PHP_FPM_SERVICE} not found, using ${fallback}"
            PHP_FPM_SERVICE="$fallback"
            PHP_FPM_VERSION="${fallback#php}"
            PHP_FPM_VERSION="${PHP_FPM_VERSION%-fpm}"
            PHP_INI="/etc/php/${PHP_FPM_VERSION}/fpm/php.ini"
            PHP_FPM_POOL_CONF="/etc/php/${PHP_FPM_VERSION}/fpm/pool.d/www.conf"
        else
            log_error "PHP-FPM systemd unit not found for version ${PHP_FPM_VERSION}"
            return 1
        fi
    fi

    if [[ ! -f "$PHP_INI" ]]; then
        log_error "PHP-FPM ini not found: ${PHP_INI}"
        return 1
    fi

    log_info "Detected PHP-FPM ${PHP_FPM_VERSION} (service=${PHP_FPM_SERVICE}, ini=${PHP_INI})"
    return 0
}

# FIX-CL-1: для Dovecot — ищем строки БЕЗ ведущего '#'
# Паттерн: начало строки → необязательные пробелы → НЕ '#' → ключ → '='
dovecot_set_param() {
    local file="$1" key="$2" value="$3"

    # Активная (не закомментированная) строка с этим ключом
    if grep -Eq "^[[:space:]]*[^#[:space:]][^#]*${key}[[:space:]]*=" "$file" 2>/dev/null ||
       grep -Eq "^${key}[[:space:]]*=" "$file" 2>/dev/null; then
        # Заменяем только строки без ведущего '#'
        sed -i -E "/^[[:space:]]*#/!s|^([[:space:]]*)${key}([[:space:]]*)=.*|\1${key}\2= ${value}|" "$file"
    else
        printf "\n%s = %s\n" "$key" "$value" >> "$file"
    fi
}

# FIX-CL-8 (#252): эффективные значения LIM-3 проверяются через doveconf; правки
# вносятся только в файлы, которые Dovecot реально читает (проба на копии дерева).

DOVECOT_ETC="/etc/dovecot"
DOVECOT_MAIN_CONF="${DOVECOT_ETC}/dovecot.conf"
declare -a DOVECOT_LIM3_TRIAL_DIRS=()
DOVECOT_LIM3_TRIAL_TRAP_SET=0

doveconf_available() {
    command -v doveconf >/dev/null 2>&1
}

_doveconf_h() {
    local conf="${1:-}"
    shift
    if [[ -z "$conf" ]]; then
        conf="$DOVECOT_MAIN_CONF"
    fi
    doveconf -c "$conf" -h "$@"
}

_doveconf_protocol_h() {
    local conf="${1:-}"
    local protocol="$2"
    shift 2
    if [[ -z "$conf" ]]; then
        conf="$DOVECOT_MAIN_CONF"
    fi
    doveconf -c "$conf" -h -f "protocol=${protocol}" "$@"
}

dovecot_imap_max_line_matches() {
    local raw="${1,,}"
    raw="${raw//[[:space:]]/}"
    case "$raw" in
        262144) return 0 ;;
        256k) return 0 ;;
    esac
    [[ "$1" == "256 k" || "$1" == "256k" ]]
}

dovecot_quota_tempfail_matches() {
    [[ "${1,,}" == "yes" ]]
}

dovecot_userip_conn_matches() {
    [[ "$1" == "50" ]]
}

dovecot_lim3_checks_failures() {
    local conf="${1:-}"
    local -n _out="$2"
    _out=()

    if ! doveconf_available; then
        _out+=("doveconf_missing")
        return 0
    fi

    local val
    val="$(_doveconf_protocol_h "$conf" lmtp quota_full_tempfail 2>/dev/null || true)"
    dovecot_quota_tempfail_matches "$val" || _out+=("quota_full_tempfail:lmtp")

    val="$(_doveconf_protocol_h "$conf" lda quota_full_tempfail 2>/dev/null || true)"
    dovecot_quota_tempfail_matches "$val" || _out+=("quota_full_tempfail:lda")

    val="$(_doveconf_protocol_h "$conf" imap mail_max_userip_connections 2>/dev/null || true)"
    dovecot_userip_conn_matches "$val" || _out+=("mail_max_userip_connections:imap")

    val="$(_doveconf_protocol_h "$conf" pop3 mail_max_userip_connections 2>/dev/null || true)"
    dovecot_userip_conn_matches "$val" || _out+=("mail_max_userip_connections:pop3")

    val="$(_doveconf_protocol_h "$conf" imap imap_max_line_length 2>/dev/null || true)"
    dovecot_imap_max_line_matches "$val" || _out+=("imap_max_line_length:imap")
}

dovecot_lim3_all_effective() {
    local conf="${1:-}"
    local -a failures=()
    dovecot_lim3_checks_failures "$conf" failures
    [[ ${#failures[@]} -eq 0 ]]
}

ensure_dovecot_protocol_parameter() {
    local file="$1" protocol="$2" key="$3" value="$4"
    [[ -f "$file" ]] || return 0
    grep -Eq "^[[:space:]]*protocol[[:space:]]+${protocol}[[:space:]]*\{" "$file" || return 0

    awk -v proto="$protocol" -v key="$key" -v val="$value" '
        BEGIN { in_block = 0; depth = 0; key_found = 0 }
        {
            if (in_block == 0 && $0 ~ "^[[:space:]]*protocol[[:space:]]+" proto "[[:space:]]*\\{") {
                in_block = 1
                depth = 1
                key_found = 0
                print
                next
            }
            if (in_block == 1) {
                if ($0 ~ "^[[:space:]#]*" key "[[:space:]]*=") {
                    sub("^[[:space:]#]*" key "[[:space:]]*=.*", "    " key " = " val)
                    key_found = 1
                    print
                    next
                }
                if ($0 ~ /\{/) depth++
                if ($0 ~ /\}/) {
                    if (depth == 1 && !key_found) {
                        print "    " key " = " val
                        key_found = 1
                    }
                    depth--
                    if (depth == 0) in_block = 0
                }
            }
            print
        }
    ' "$file" > "${file}.tmp.$$" && mv "${file}.tmp.$$" "$file"
}

dovecot_conf_d_included() {
    [[ -f "$DOVECOT_MAIN_CONF" ]] \
        && grep -qE '^[[:space:]]*!include(_try)?[[:space:]]+conf\.d/\*\.conf' "$DOVECOT_MAIN_CONF"
}

dovecot_candidate_files_ordered() {
    local -a candidates=()
    local path
    if dovecot_conf_d_included; then
        candidates+=(
            "${DOVECOT_ETC}/conf.d/10-mail.conf"
            "${DOVECOT_ETC}/conf.d/20-imap.conf"
            "${DOVECOT_ETC}/conf.d/15-lda.conf"
            "${DOVECOT_ETC}/conf.d/20-lmtp.conf"
        )
    fi
    candidates+=("${DOVECOT_MAIN_CONF}")
    for path in "${candidates[@]}"; do
        [[ -f "$path" ]] && echo "$path"
    done
}

dovecot_lim3_trial_cleanup_all() {
    local d
    for d in "${DOVECOT_LIM3_TRIAL_DIRS[@]}"; do
        [[ -n "$d" && -d "$d" ]] && rm -rf "$d"
    done
    DOVECOT_LIM3_TRIAL_DIRS=()
}

dovecot_lim3_trial_trap_handler() {
    dovecot_lim3_trial_cleanup_all
}

dovecot_lim3_trial_arm_trap() {
    if [[ "$DOVECOT_LIM3_TRIAL_TRAP_SET" -eq 0 ]]; then
        trap 'dovecot_lim3_trial_trap_handler' EXIT INT TERM
        DOVECOT_LIM3_TRIAL_TRAP_SET=1
    fi
}

dovecot_lim3_trial_disarm_trap() {
    if [[ "$DOVECOT_LIM3_TRIAL_TRAP_SET" -eq 1 ]]; then
        trap - EXIT INT TERM
        DOVECOT_LIM3_TRIAL_TRAP_SET=0
    fi
}

dovecot_lim3_trial_register() {
    local td="$1"
    DOVECOT_LIM3_TRIAL_DIRS+=("$td")
}

dovecot_lim3_trial_unregister() {
    local td="$1" d
    rm -rf "$td"
    local -a kept=()
    for d in "${DOVECOT_LIM3_TRIAL_DIRS[@]}"; do
        [[ "$d" == "$td" ]] && continue
        kept+=("$d")
    done
    DOVECOT_LIM3_TRIAL_DIRS=("${kept[@]}")
}

dovecot_abs_to_trial_path() {
    local trial_base="$1"
    local abs="$2"
    local rel="${abs#${DOVECOT_ETC}/}"
    printf '%s/%s' "$trial_base" "$rel"
}

dovecot_mutate_candidate_file() {
    local target="$1"
    local base
    base="$(basename "$target")"

    if is_configure_limits_backup_path "$target"; then
        return 1
    fi

    case "$base" in
        10-mail.conf)
            dovecot_set_param "$target" "mail_max_userip_connections" "$DOVECOT_MAX_USERIP_CONN"
            ;;
        20-imap.conf)
            dovecot_set_param "$target" "imap_max_line_length" "$DOVECOT_IMAP_MAX_LINE"
            ;;
        15-lda.conf)
            dovecot_set_param "$target" "quota_full_tempfail" "yes"
            ensure_dovecot_protocol_parameter "$target" lda quota_full_tempfail yes
            ;;
        20-lmtp.conf)
            ensure_dovecot_protocol_parameter "$target" lmtp quota_full_tempfail yes
            dovecot_set_param "$target" "quota_full_tempfail" "yes"
            ;;
        dovecot.conf)
            dovecot_set_param "$target" "quota_full_tempfail" "yes"
            dovecot_set_param "$target" "imap_max_line_length" "$DOVECOT_IMAP_MAX_LINE"
            ensure_dovecot_protocol_parameter "$target" imap mail_max_userip_connections "$DOVECOT_MAX_USERIP_CONN"
            ensure_dovecot_protocol_parameter "$target" pop3 mail_max_userip_connections "$DOVECOT_MAX_USERIP_CONN"
            ;;
        *)
            return 1
            ;;
    esac
    return 0
}

dovecot_trial_tree_new() {
    local td
    td="$(mktemp -d "${TMPDIR:-/tmp}/dovecot-lim3-trial.XXXXXX")" || return 1
    chmod 0700 "$td"
    cp -a "${DOVECOT_ETC}/." "$td/" || {
        rm -rf "$td"
        return 1
    }
    dovecot_lim3_trial_register "$td"
    printf '%s' "$td"
}

dovecot_configure_lim3_effective() {
    local -a failures=()
    local -a chosen_files=()
    local trial chosen conf_path candidate rel_trial guard=0 found_candidate=0
    local -A chosen_set=()

    if ! doveconf_available; then
        log_error "doveconf not found — cannot verify effective Dovecot limits (LIM-3)"
        return 1
    fi

    if dovecot_lim3_all_effective ""; then
        log_info "Dovecot LIM-3 limits already effective (doveconf); config files unchanged"
        return 0
    fi

    dovecot_lim3_trial_arm_trap

    while [[ "$guard" -lt 20 ]]; do
        guard=$((guard + 1))
        local -a round_failures=()
        dovecot_lim3_checks_failures "" failures
        round_failures=("${failures[@]}")
        [[ ${#failures[@]} -eq 0 ]] && return 0

        found_candidate=0
        while IFS= read -r candidate; do
            [[ -n "$candidate" ]] || continue
            is_configure_limits_backup_path "$candidate" && continue
            [[ -n "${chosen_set[$candidate]+x}" ]] && continue

            trial="$(dovecot_trial_tree_new)" || {
                log_error "Failed to create trial Dovecot config tree"
                dovecot_lim3_trial_cleanup_all
                dovecot_lim3_trial_disarm_trap
                return 1
            }

            for chosen in "${chosen_files[@]}"; do
                rel_trial="$(dovecot_abs_to_trial_path "$trial" "$chosen")"
                dovecot_mutate_candidate_file "$rel_trial" || true
            done
            rel_trial="$(dovecot_abs_to_trial_path "$trial" "$candidate")"
            if ! dovecot_mutate_candidate_file "$rel_trial"; then
                dovecot_lim3_trial_unregister "$trial"
                continue
            fi

            conf_path="${trial}/dovecot.conf"
            [[ -f "$conf_path" ]] || conf_path="$candidate"

            local -a trial_failures=()
            if dovecot_lim3_all_effective "$conf_path"; then
                chosen_files+=("$candidate")
                chosen_set["$candidate"]=1
                found_candidate=1
                dovecot_lim3_trial_unregister "$trial"
                break
            fi

            dovecot_lim3_checks_failures "$conf_path" trial_failures
            if [[ ${#trial_failures[@]} -lt ${#round_failures[@]} ]]; then
                chosen_files+=("$candidate")
                chosen_set["$candidate"]=1
                found_candidate=1
                dovecot_lim3_trial_unregister "$trial"
                break
            fi

            dovecot_lim3_trial_unregister "$trial"
        done < <(dovecot_candidate_files_ordered)

        if [[ "$found_candidate" -eq 0 ]]; then
            if [[ ${#chosen_files[@]} -gt 0 ]]; then
                trial="$(dovecot_trial_tree_new)" || {
                    log_error "Failed to create trial Dovecot config tree"
                    dovecot_lim3_trial_cleanup_all
                    dovecot_lim3_trial_disarm_trap
                    return 1
                }
                for chosen in "${chosen_files[@]}"; do
                    rel_trial="$(dovecot_abs_to_trial_path "$trial" "$chosen")"
                    dovecot_mutate_candidate_file "$rel_trial" || true
                done
                conf_path="${trial}/dovecot.conf"
                if dovecot_lim3_all_effective "$conf_path"; then
                    dovecot_lim3_trial_unregister "$trial"
                    break
                fi
                dovecot_lim3_trial_unregister "$trial"
            fi
            if [[ ${#chosen_files[@]} -eq 0 ]]; then
                log_error "Could not find a Dovecot config file that makes LIM-3 settings effective (trial doveconf)"
            else
                log_error "Dovecot LIM-3 limits still not effective after trial writes: ${failures[*]}"
            fi
            dovecot_lim3_trial_cleanup_all
            dovecot_lim3_trial_disarm_trap
            return 1
        fi

        trial="$(dovecot_trial_tree_new)" || {
            log_error "Failed to create trial Dovecot config tree"
            dovecot_lim3_trial_cleanup_all
            dovecot_lim3_trial_disarm_trap
            return 1
        }
        for chosen in "${chosen_files[@]}"; do
            rel_trial="$(dovecot_abs_to_trial_path "$trial" "$chosen")"
            dovecot_mutate_candidate_file "$rel_trial" || true
        done
        conf_path="${trial}/dovecot.conf"
        if dovecot_lim3_all_effective "$conf_path"; then
            dovecot_lim3_trial_unregister "$trial"
            break
        fi
        dovecot_lim3_trial_unregister "$trial"
    done

    if [[ "$guard" -ge 20 ]]; then
        log_error "Dovecot LIM-3 trial search exceeded iteration limit"
        dovecot_lim3_trial_cleanup_all
        dovecot_lim3_trial_disarm_trap
        return 1
    fi

    for chosen in "${chosen_files[@]}"; do
        backup_file "$chosen"
        dovecot_mutate_candidate_file "$chosen"
    done

    if ! dovecot_lim3_all_effective ""; then
        dovecot_lim3_checks_failures "" failures
        log_error "Dovecot LIM-3 effective verification failed after write: ${failures[*]}"
        log_error "Check doveconf -h -f protocol=lmtp quota_full_tempfail and related LIM-3 keys"
        dovecot_lim3_trial_cleanup_all
        dovecot_lim3_trial_disarm_trap
        return 1
    fi

    log_info "Dovecot LIM-3 limits applied and verified effective (doveconf)"
    dovecot_lim3_trial_cleanup_all
    dovecot_lim3_trial_disarm_trap
    return 0
}
