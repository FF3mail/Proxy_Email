#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# DELTA-transit — configure_limits.sh
# Настройка лимитов: Postfix, Dovecot, MariaDB, Nginx, PHP-FPM
#
# Лимиты согласованы с якорным документом v3.0:
#   Целевое вложение 150 МБ. С Base64-overhead ~33% → SMTP-размер ≈200 МБ.
#   message_size_limit = 209715200  (200 МБ)
#   mailbox_size_limit = 314572800  (300 МБ)
#   Nginx client_max_body_size = 2M   (NGINX_BODY_LIMIT)
#   PHP upload_max_filesize = 2M / post_max_size = 2M / memory_limit = 256M
#   (PHP_UPLOAD, PHP_POST, PHP_MEMORY; max_execution_time / max_input_time = 60 с)
#   MariaDB max_allowed_packet = 256M (MYSQL_MAX_PACKET)
#   Dovecot imap_max_line_length = 262144 (DOVECOT_IMAP_MAX_LINE)
#
# Исправления относительно предыдущей версии:
#   FIX-CL-1  Dovecot: set_or_add_param заменена на dovecot_set_param().
#             Старый sed-паттерн совпадал с закомментированными строками
#             (# key = ...) и перезаписывал их как активные параметры.
#             Новая функция явно пропускает строки, начинающиеся с '#'.
#   FIX-CL-2  Postfix message_size_limit: 157286400 → 209715200 (200 МБ).
#   FIX-CL-3  Nginx client_max_body_size: 150M → 210M. (later replaced by the current values, see constants below)
#   FIX-CL-4  PHP upload_max_filesize: 150M → 200M; post_max_size: 160M → 210M. (later replaced by the current values, see constants below)
#   FIX-CL-5  Nginx: двойной цикл по sites-enabled исключён.
#   FIX-CL-6  Postfix и Dovecot перезапускаются только если оба прошли проверку.
# =============================================================================

[[ $EUID -ne 0 ]] && { echo "Run as root"; exit 1; }

# -----------------------------------------------------------------------------
# Лимиты (единое место для редактирования)
# -----------------------------------------------------------------------------

POSTFIX_MESSAGE_LIMIT="209715200"   # 200 МБ
POSTFIX_MAILBOX_LIMIT="314572800"   # 300 МБ
POSTFIX_SMTPD_TIMEOUT="300s"
POSTFIX_SMTP_DONE_TIMEOUT="300s"

DOVECOT_MAX_USERIP_CONN="50"
DOVECOT_IMAP_MAX_LINE="262144"

MYSQL_MAX_PACKET="256M"

NGINX_BODY_LIMIT="2M"

PHP_FPM_MIN_VERSION="8.1"
PHP_FPM_MAX_CHILDREN="${PHP_FPM_MAX_CHILDREN:-10}"
PHP_FPM_VERSION=""
PHP_INI=""
PHP_FPM_POOL_CONF=""
PHP_FPM_SERVICE=""

PHP_UPLOAD="2M"
PHP_POST="2M"
PHP_MEMORY="256M"
PHP_EXEC_TIME="60"
PHP_INPUT_TIME="60"

# -----------------------------------------------------------------------------
# Цвета / логирование
# -----------------------------------------------------------------------------

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

log_info()  { echo -e "${GREEN}[INFO]${NC} $*"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error() { echo -e "${RED}[ERROR]${NC} $*"; }

# -----------------------------------------------------------------------------
# MariaDB root client without password on argv (DEV-42 / INS-8 remainder)
# Temporary option file via --defaults-file (0600); same safety properties as
# installer helpers, local to this standalone script (not sourced from installer).
# -----------------------------------------------------------------------------

# Write [client] option file. Password is never passed on an external command
# argv (printf is a shell builtin). Values use double quotes with \ and "
# escaped, matching installer mysql_write_client_option_file semantics.
mysql_write_client_option_file() {
    local cnf="$1"
    local user="$2"
    local pass="$3"
    local esc_user esc_pass

    if [[ "$pass" == *$'\n'* || "$pass" == *$'\r'* ]]; then
        log_error "MariaDB password rejected (must not contain newline)"
        return 2
    fi

    esc_user="${user//\\/\\\\}"
    esc_user="${esc_user//\"/\\\"}"
    esc_pass="${pass//\\/\\\\}"
    esc_pass="${esc_pass//\"/\\\"}"

    (umask 077 && : >"$cnf") || return 1
    chmod 600 "$cnf" || return 1
    {
        printf '%s\n' '[client]'
        printf 'user="%s"\n' "$esc_user"
        printf 'password="%s"\n' "$esc_pass"
    } >"$cnf" || return 1
    chmod 600 "$cnf" || return 1
}

mysql_client_with_defaults_file() {
    local cnf="$1"
    shift
    mysql \
        --defaults-file="${cnf}" \
        "$@"
}

# Root mysql CLI: empty password → socket-style mysql -u root (no option file);
# non-empty → temporary --defaults-file only (never -p / --password / MYSQL_PWD).
mysql_root_client() {
    local cnf rc
    if [[ -z "${MYSQL_ROOT_PASSWORD}" ]]; then
        mysql -u root "$@"
        return $?
    fi
    cnf="$(mktemp)" || {
        log_error "Failed to create temporary MariaDB client option file"
        return 1
    }
    # shellcheck disable=SC2064
    trap "rm -f $(printf '%q' "$cnf")" EXIT
    # shellcheck disable=SC2064
    trap "rm -f $(printf '%q' "$cnf"); exit 130" INT
    # shellcheck disable=SC2064
    trap "rm -f $(printf '%q' "$cnf"); exit 143" TERM
    if ! mysql_write_client_option_file "$cnf" root "$MYSQL_ROOT_PASSWORD"; then
        rm -f "$cnf"
        trap - EXIT INT TERM
        log_error "Failed to write temporary MariaDB client option file"
        return 1
    fi
    mysql_client_with_defaults_file "${cnf}" "$@"
    rc=$?
    rm -f "$cnf"
    trap - EXIT INT TERM
    return "$rc"
}

# -----------------------------------------------------------------------------
# Состояние
# -----------------------------------------------------------------------------

declare -A CHANGE_STATUS
declare -A SERVICE_STATUS

POSTFIX_OK=true
DOVECOT_OK=true
MYSQL_OK=true
NGINX_OK=true
PHP_OK=true

declare -A BACKUP_MAP

# -----------------------------------------------------------------------------
# Резервные копии
# -----------------------------------------------------------------------------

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
DOVECOT_LIM3_TRIAL_LAST=""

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
    local tmpf
    [[ -f "$file" ]] || return 0
    grep -Eq "^[[:space:]]*protocol[[:space:]]+${protocol}[[:space:]]*\{" "$file" || return 0

    tmpf="${file}.tmp.$$"
    if ! awk -v proto="$protocol" -v key="$key" -v val="$value" '
        BEGIN { in_block = 0; depth = 0; key_found = 0 }
        {
            if (in_block == 0 && $0 ~ ("^[[:space:]]*protocol[[:space:]]+" proto "[[:space:]]*\\{")) {
                in_block = 1
                depth = 1
                key_found = 0
                print
                next
            }
            if (in_block == 1) {
                if ($0 !~ /^[[:space:]]*#/ && match($0, "^[[:space:]]*" key "[[:space:]]*=")) {
                    line = $0
                    sub("^[[:space:]]*" key "[[:space:]]*=[[:space:]]*", "", line)
                    gsub(/[[:space:]]+$/, "", line)
                    if (line == val) {
                        key_found = 1
                        print
                        next
                    }
                    sub("^[[:space:]]*" key "[[:space:]]*=.*", "  " key " = " val)
                    key_found = 1
                    print
                    next
                }
                if ($0 ~ /\{/) depth++
                if ($0 ~ /\}/) {
                    if (depth == 1 && !key_found) {
                        print "  " key " = " val
                        key_found = 1
                    }
                    depth--
                    if (depth == 0) in_block = 0
                }
            }
            print
        }
    ' "$file" >"$tmpf"; then
        rm -f "$tmpf"
        return 1
    fi
    if ! cat "$tmpf" >"$file"; then
        rm -f "$tmpf"
        return 1
    fi
    rm -f "$tmpf"
    return 0
}

dovecot_conf_d_included() {
    [[ -f "$DOVECOT_MAIN_CONF" ]] || return 1
    grep -qE '^[[:space:]]*!include(_try)?[[:space:]]+conf\.d/\*\.conf' "$DOVECOT_MAIN_CONF" \
        && return 0
    grep -qF "!include ${DOVECOT_ETC}/conf.d/*.conf" "$DOVECOT_MAIN_CONF" \
        && return 0
    grep -qF "!include_try ${DOVECOT_ETC}/conf.d/*.conf" "$DOVECOT_MAIN_CONF"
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

dovecot_lim3_trial_on_exit() {
    dovecot_lim3_trial_cleanup_all
}

dovecot_lim3_trial_on_int() {
    dovecot_lim3_trial_cleanup_all
    exit 130
}

dovecot_lim3_trial_on_term() {
    dovecot_lim3_trial_cleanup_all
    exit 143
}

dovecot_lim3_trial_arm_trap() {
    if [[ "$DOVECOT_LIM3_TRIAL_TRAP_SET" -eq 0 ]]; then
        trap 'dovecot_lim3_trial_on_exit' EXIT
        trap 'dovecot_lim3_trial_on_int' INT
        trap 'dovecot_lim3_trial_on_term' TERM
        DOVECOT_LIM3_TRIAL_TRAP_SET=1
    fi
}

dovecot_lim3_trial_disarm_trap() {
    if [[ "$DOVECOT_LIM3_TRIAL_TRAP_SET" -eq 1 ]]; then
        trap - EXIT INT TERM
        DOVECOT_LIM3_TRIAL_TRAP_SET=0
    fi
}


dovecot_lim3_trial_path_reserve() {
    local -n _path_out="$1"
    local prefix="${TMPDIR:-/tmp}/dovecot-lim3-trial."
    local n candidate
    _path_out=""
    for (( n = 0; n < 64; n++ )); do
        candidate="${prefix}${RANDOM}${RANDOM}${n}"
        if [[ ! -e "$candidate" ]]; then
            _path_out="$candidate"
            return 0
        fi
    done
    return 1
}

dovecot_lim3_trial_register() {
    local td="$1"
    DOVECOT_LIM3_TRIAL_DIRS+=("$td")
}

dovecot_lim3_trial_drop() {
    local td="$1" d
    local -a kept=()
    for d in "${DOVECOT_LIM3_TRIAL_DIRS[@]}"; do
        [[ "$d" == "$td" ]] && continue
        kept+=("$d")
    done
    DOVECOT_LIM3_TRIAL_DIRS=("${kept[@]}")
}

dovecot_lim3_trial_unregister() {
    local td="$1" d
    rm -rf "$td"
    dovecot_lim3_trial_drop "$td"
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
    local td entry
    DOVECOT_LIM3_TRIAL_LAST=""
    dovecot_lim3_trial_path_reserve td || return 1
    dovecot_lim3_trial_register "$td"
    if ! mkdir -m 0700 "$td"; then
        dovecot_lim3_trial_drop "$td"
        return 1
    fi
    shopt -s dotglob nullglob
    for entry in "${DOVECOT_ETC}"/*; do
        cp -a "$entry" "$td/" || {
            shopt -u dotglob nullglob
            dovecot_lim3_trial_unregister "$td"
            return 1
        }
    done
    shopt -u dotglob nullglob
    DOVECOT_LIM3_TRIAL_LAST="$td"
    return 0
}

dovecot_lim3_trial_failures_for_chosen_only() {
    local -n _chosen="$1"
    local -n _fail_out="$2"
    local trial conf_path chosen rel_trial
    [[ ${#_chosen[@]} -eq 0 ]] && return 1
    _fail_out=()
    if ! dovecot_trial_tree_new; then
        return 1
    fi
    trial="$DOVECOT_LIM3_TRIAL_LAST"
    for chosen in "${_chosen[@]}"; do
        rel_trial="$(dovecot_abs_to_trial_path "$trial" "$chosen")"
        dovecot_mutate_candidate_file "$rel_trial" || true
    done
    conf_path="${trial}/dovecot.conf"
    dovecot_lim3_checks_failures "$conf_path" _fail_out
    dovecot_lim3_trial_unregister "$trial"
    return 0
}

_dovecot_configure_lim3_effective_worker() {
    local -a chosen_files=()
    local trial chosen conf_path candidate rel_trial guard=0 found_candidate=0
    local -A chosen_set=()
    local -a failures=()
    local -a round_failures=()
    local -a baseline_trial_failures=()
    local -a trial_failures=()

    while [[ "$guard" -lt 20 ]]; do
        guard=$((guard + 1))
        round_failures=()
        dovecot_lim3_checks_failures "" failures
        round_failures=("${failures[@]}")
        [[ ${#failures[@]} -eq 0 ]] && return 0

        baseline_trial_failures=("${round_failures[@]}")
        if dovecot_lim3_trial_failures_for_chosen_only chosen_files baseline_trial_failures; then
            :
        fi

        found_candidate=0
        while IFS= read -r candidate; do
            [[ -n "$candidate" ]] || continue
            is_configure_limits_backup_path "$candidate" && continue
            [[ -n "${chosen_set[$candidate]+x}" ]] && continue

            if ! dovecot_trial_tree_new; then
                log_error "Failed to create trial Dovecot config tree"
                return 1
            fi
            trial="$DOVECOT_LIM3_TRIAL_LAST"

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

            trial_failures=()
            if dovecot_lim3_all_effective "$conf_path"; then
                chosen_files+=("$candidate")
                chosen_set["$candidate"]=1
                found_candidate=1
                dovecot_lim3_trial_unregister "$trial"
                break
            fi

            dovecot_lim3_checks_failures "$conf_path" trial_failures
            if [[ ${#trial_failures[@]} -lt ${#baseline_trial_failures[@]} ]]; then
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
                if ! dovecot_trial_tree_new; then
                    log_error "Failed to create trial Dovecot config tree"
                    return 1
                fi
                trial="$DOVECOT_LIM3_TRIAL_LAST"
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
                log_error "Could not find a Dovecot config file that makes LIM-3 settings effective (trial doveconf): ${failures[*]}"
            else
                log_error "Dovecot LIM-3 limits still not effective after trial writes: ${failures[*]}"
            fi
            return 1
        fi

        if ! dovecot_trial_tree_new; then
            log_error "Failed to create trial Dovecot config tree"
            return 1
        fi
        trial="$DOVECOT_LIM3_TRIAL_LAST"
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
        return 1
    fi

    log_info "Dovecot LIM-3 limits applied and verified effective (doveconf)"
    return 0
}

dovecot_configure_lim3_effective() {
    local _worker_rc=0

    if ! doveconf_available; then
        log_error "doveconf not found — cannot verify effective Dovecot limits (LIM-3)"
        return 1
    fi

    if dovecot_lim3_all_effective ""; then
        log_info "Dovecot LIM-3 limits already effective (doveconf); config files unchanged"
        return 0
    fi

    dovecot_lim3_trial_arm_trap
    _dovecot_configure_lim3_effective_worker || _worker_rc=$?
    dovecot_lim3_trial_cleanup_all
    dovecot_lim3_trial_disarm_trap
    return "$_worker_rc"
}

_dovecot_syntax_check() {
    local errf
    errf="$(mktemp)"
    if dovecot -n 2>"$errf"; then
        rm -f "$errf"
        return 0
    fi
    log_error "Dovecot syntax ERROR"
    if [[ -s "$errf" ]]; then
        while IFS= read -r line; do
            log_error "$line"
        done <"$errf"
    fi
    rm -f "$errf"
    return 1
}

# Для MariaDB — вставка под [mysqld]
update_mysqld_param() {
    local file="$1" key="$2" value="$3"

    if grep -Eq "^[[:space:]]*${key}[[:space:]]*=" "$file" 2>/dev/null; then
        sed -i -E "s|^([[:space:]]*)${key}([[:space:]]*)=.*|\1${key}\2= ${value}|" "$file"
        return
    fi

    if grep -q "^\[mysqld\]" "$file"; then
        sed -i "/^\[mysqld\]/a ${key} = ${value}" "$file"
    else
        printf "\n[mysqld]\n%s = %s\n" "$key" "$value" >> "$file"
    fi
}

# -----------------------------------------------------------------------------
# Перезапуск сервиса
# -----------------------------------------------------------------------------

restart_service() {
    local name="$1"
    systemctl restart "$name"
    sleep 2
    if systemctl is-active --quiet "$name"; then
        SERVICE_STATUS["$name"]="OK"
        log_info "$name restarted OK"
    else
        SERVICE_STATUS["$name"]="FAILED"
        log_error "$name failed — проверьте: journalctl -u $name"
    fi
}

# -----------------------------------------------------------------------------
# Валидация email
# -----------------------------------------------------------------------------

validate_email() {
    local email="$1"
    [[ "$email" =~ ^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$ ]]
}

# =============================================================================
# PRE-CHECKS
# =============================================================================

echo
log_info "=== PRE-CHECKS ==="

check_bin() {
    command -v "$1" >/dev/null 2>&1 \
        && log_info "Found binary: $1" \
        || log_warn "Binary not found: $1"
}

check_readable() {
    if [[ -e "$1" ]]; then
        [[ -r "$1" ]] && log_info "Readable: $1" || log_warn "Not readable: $1"
    else
        log_warn "Missing: $1"
    fi
}

check_bin postconf
check_bin dovecot
check_bin doveconf
check_bin mysql
check_bin nginx

if detect_php_fpm_environment; then
    if command -v "${PHP_FPM_SERVICE}" >/dev/null 2>&1; then
        log_info "Found binary: ${PHP_FPM_SERVICE}"
    elif command -v "php-fpm${PHP_FPM_VERSION}" >/dev/null 2>&1; then
        log_info "Found binary: php-fpm${PHP_FPM_VERSION}"
    else
        log_warn "PHP-FPM binary not found for version ${PHP_FPM_VERSION}"
    fi
    check_readable "$PHP_INI"
    check_readable "$PHP_FPM_POOL_CONF"
else
    PHP_OK=false
    log_warn "PHP-FPM environment detection failed"
fi

check_readable /etc/postfix/main.cf
check_readable /etc/dovecot/conf.d/10-mail.conf
check_readable /etc/mysql/mariadb.conf.d/50-server.cnf
check_readable /etc/nginx/nginx.conf

# =============================================================================
# BLOCK 1: POSTFIX
# Используем postconf -e — единственный безопасный способ правки main.cf.
# postconf идемпотентен: повторный запуск не создаёт дублей.
# =============================================================================

echo
log_info "=== BLOCK 1: POSTFIX ==="

if [[ -f /etc/postfix/main.cf ]]; then
    backup_file /etc/postfix/main.cf

    # FIX-CL-2: лимит согласован с якорным документом (200 МБ)
    postconf -e "message_size_limit = ${POSTFIX_MESSAGE_LIMIT}"
    postconf -e "mailbox_size_limit = ${POSTFIX_MAILBOX_LIMIT}"
    postconf -e "virtual_mailbox_limit = ${POSTFIX_MAILBOX_LIMIT}"
    postconf -e "smtpd_timeout = ${POSTFIX_SMTPD_TIMEOUT}"
    postconf -e "smtpd_proxy_timeout = ${POSTFIX_SMTPD_TIMEOUT}"
    postconf -e "smtp_data_done_timeout = ${POSTFIX_SMTP_DONE_TIMEOUT}"

    if postfix check; then
        log_info "postfix check OK"
        CHANGE_STATUS["Postfix"]="UPDATED"
    else
        POSTFIX_OK=false
        CHANGE_STATUS["Postfix"]="ERROR"
        log_error "postfix check failed — Postfix не будет перезапущен"
    fi
else
    POSTFIX_OK=false
    CHANGE_STATUS["Postfix"]="CONFIG NOT FOUND"
fi

# =============================================================================
# BLOCK 2: DOVECOT
# FIX-CL-1: dovecot_set_param() не трогает закомментированные строки.
# =============================================================================

echo
log_info "=== BLOCK 2: DOVECOT ==="

if [[ ! -d "$DOVECOT_ETC" || ! -f "$DOVECOT_MAIN_CONF" ]]; then
    DOVECOT_OK=false
    CHANGE_STATUS["Dovecot"]="CONFIG NOT FOUND"
    log_error "Dovecot config tree not found under ${DOVECOT_ETC}"
else
    if dovecot_configure_lim3_effective; then
        if _dovecot_syntax_check; then
            log_info "Dovecot syntax OK"
            DOVECOT_OK=true
            CHANGE_STATUS["Dovecot"]="UPDATED"
        else
            DOVECOT_OK=false
            CHANGE_STATUS["Dovecot"]="ERROR"
        fi
    else
        DOVECOT_OK=false
        CHANGE_STATUS["Dovecot"]="ERROR"
        _dovecot_syntax_check || true
    fi
fi

# =============================================================================
# BLOCK 3: MARIADB
# =============================================================================

echo
log_info "=== BLOCK 3: MARIADB ==="

MYSQL_CONF="/etc/mysql/mariadb.conf.d/50-server.cnf"

if [[ -f "$MYSQL_CONF" ]]; then
    backup_file "$MYSQL_CONF"
    update_mysqld_param "$MYSQL_CONF" "max_allowed_packet" "$MYSQL_MAX_PACKET"
    MYSQL_OK=true
    CHANGE_STATUS["MariaDB"]="UPDATED"
else
    MYSQL_OK=false
    CHANGE_STATUS["MariaDB"]="CONFIG NOT FOUND"
fi

# --- Квоты почтовых ящиков ---

echo
read -rs -p "MySQL root password: " MYSQL_ROOT_PASSWORD
echo

read -rp "Email-адреса через запятую или --all-referents: " MAILBOX_INPUT

if [[ "$MAILBOX_INPUT" == "--all-referents" ]]; then
    read -rp "Домен: " DOMAIN_NAME

    SQL_QUERY="
UPDATE vmail.mailbox
SET quota = 10240
WHERE username LIKE '%@${DOMAIN_NAME}';
"
else
    IFS=',' read -ra ADDRESSES <<< "$MAILBOX_INPUT"
    EMAIL_LIST=""

    for addr in "${ADDRESSES[@]}"; do
        addr="$(echo "$addr" | xargs)"
        [[ -z "$addr" ]] && continue

        if ! validate_email "$addr"; then
            log_error "Невалидный email: $addr"
            exit 1
        fi

        escaped="${addr//\'/\'\'}"
        [[ -n "$EMAIL_LIST" ]] && EMAIL_LIST+=","
        EMAIL_LIST+="'${escaped}'"
    done

    if [[ -z "$EMAIL_LIST" ]]; then
        log_error "Не указано ни одного валидного email"
        exit 1
    fi

    SQL_QUERY="
UPDATE vmail.mailbox
SET quota = 10240
WHERE username IN (${EMAIL_LIST});
"
fi

set +e

MYSQL_RESULT=$(
mysql_root_client -N -B -e "
USE vmail;
${SQL_QUERY}
SELECT ROW_COUNT();
" 2>/tmp/mysql_error.log
)
MYSQL_EXIT_CODE=$?

set -e

if [[ $MYSQL_EXIT_CODE -ne 0 ]]; then
    log_error "MariaDB query failed"
    [[ -s /tmp/mysql_error.log ]] \
        && while IFS= read -r line; do log_error "$line"; done < /tmp/mysql_error.log \
        || log_error "No details available"
    MYSQL_OK=false
    AFFECTED_ROWS=0
else
    AFFECTED_ROWS=$(echo "$MYSQL_RESULT" | tail -n1)
fi

log_info "Updated mailbox rows: ${AFFECTED_ROWS:-0}"

# =============================================================================
# BLOCK 4: NGINX
# FIX-CL-3: client_max_body_size (NGINX_BODY_LIMIT, currently 2M per LIM-5)
# FIX-CL-5: собираем уникальный список файлов без дублей.
# FIX-CL-7: не добавляем client_max_body_size в nginx.conf, если директива
#           уже задана в conf-enabled/conf.d (типичный iRedMail layout).
# =============================================================================

collect_nginx_body_limit_targets() {
    local -n _targets="$1"
    local path file project_file

    for path in /etc/nginx/conf-enabled /etc/nginx/conf.d /etc/nginx/sites-available /etc/nginx/sites-enabled
    do
        [[ -d "$path" ]] || continue
        while IFS= read -r file
        do
            [[ -n "$file" ]] || continue
            is_configure_limits_backup_path "$file" && continue
            _targets["$file"]=1
        done < <(grep -rl '^[[:space:]]*client_max_body_size[[:space:]]' "$path" 2>/dev/null || true)
    done

    for project_file in \
        /etc/nginx/conf.d/mail-proxy.conf \
        /etc/nginx/sites-available/mail-proxy.conf
    do
        [[ -f "$project_file" ]] && _targets["$project_file"]=1
    done
}

nginx_file_has_body_limit() {
    grep -Eq '^[[:space:]]*client_max_body_size[[:space:]]' "$1" 2>/dev/null
}

nginx_file_has_http_block() {
    grep -q 'http[[:space:]]*{' "$1" 2>/dev/null
}

nginx_file_has_server_block() {
    grep -q 'server[[:space:]]*{' "$1" 2>/dev/null
}

update_nginx_body_limit_in_file() {
    local file="$1"

    if is_configure_limits_backup_path "$file"; then
        log_warn "Nginx: skip configure_limits backup file: $file"
        return 0
    fi

    backup_file "$file"

    if nginx_file_has_body_limit "$file"; then
        sed -i -E \
            "s|^([[:space:]]*)client_max_body_size[[:space:]]+[^;]+;|\1client_max_body_size ${NGINX_BODY_LIMIT};|g" \
            "$file"
        log_info "Nginx: обновлён client_max_body_size в $file"
        return 0
    fi

    if nginx_file_has_server_block "$file"; then
        sed -i "/server[[:space:]]*{/a\\    client_max_body_size ${NGINX_BODY_LIMIT};" "$file"
        log_info "Nginx: добавлен client_max_body_size в server {} ($file)"
        return 0
    fi

    if nginx_file_has_http_block "$file"; then
        sed -i "/http[[:space:]]*{/a\\    client_max_body_size ${NGINX_BODY_LIMIT};" "$file"
        log_info "Nginx: добавлен client_max_body_size в http {} ($file)"
        return 0
    fi

    log_warn "Nginx: в $file нет подходящего блока для client_max_body_size"
    return 1
}

echo
log_info "=== BLOCK 4: NGINX ==="

declare -A NGINX_FILE_SET
collect_nginx_body_limit_targets NGINX_FILE_SET

if [[ ${#NGINX_FILE_SET[@]} -eq 0 && -f /etc/nginx/nginx.conf ]]; then
    NGINX_FILE_SET["/etc/nginx/nginx.conf"]=1
    log_info "Nginx: client_max_body_size not found elsewhere, will use nginx.conf"
fi

if [[ ${#NGINX_FILE_SET[@]} -eq 0 ]]; then
    NGINX_OK=false
    CHANGE_STATUS["Nginx"]="CONFIG NOT FOUND"
    log_warn "Nginx: no candidate files for client_max_body_size"
else
    nginx_file=""
    updated_any=0
    for nginx_file in "${!NGINX_FILE_SET[@]}"
    do
        if update_nginx_body_limit_in_file "$nginx_file"; then
            updated_any=1
            NGINX_OK=true
        fi
    done
    if [[ "$updated_any" -eq 0 ]]; then
        NGINX_OK=false
    fi
fi

if nginx -t >/tmp/nginx_test.log 2>&1; then
    CHANGE_STATUS["Nginx"]="UPDATED"
else
    NGINX_OK=false
    CHANGE_STATUS["Nginx"]="ERROR"
    log_error "nginx -t failed"
    if [[ -s /tmp/nginx_test.log ]]; then
        while IFS= read -r line; do log_error "$line"; done < /tmp/nginx_test.log
    fi
    for original in "${!BACKUP_MAP[@]}"; do
        if [[ "$original" == *nginx* ]]; then
            cp -a "${BACKUP_MAP[$original]}" "$original"
            log_warn "Restored: $original"
        fi
    done
fi

# =============================================================================
# BLOCK 5: PHP-FPM
# FIX-CL-4: PHP upload/post/memory (PHP_UPLOAD/PHP_POST/PHP_MEMORY, currently 2M/2M/256M per LIM-5)
# =============================================================================

echo
log_info "=== BLOCK 5: PHP-FPM ==="

if [[ -f "$PHP_INI" ]]; then
    backup_file "$PHP_INI"

    php_set_param "$PHP_INI" "upload_max_filesize" "$PHP_UPLOAD"
    php_set_param "$PHP_INI" "post_max_size"       "$PHP_POST"
    php_set_param "$PHP_INI" "memory_limit"        "$PHP_MEMORY"
    php_set_param "$PHP_INI" "max_execution_time"  "$PHP_EXEC_TIME"
    php_set_param "$PHP_INI" "max_input_time"      "$PHP_INPUT_TIME"

    if [[ -f "$PHP_FPM_POOL_CONF" ]]; then
        backup_file "$PHP_FPM_POOL_CONF"
        php_pool_set_param "$PHP_FPM_POOL_CONF" "pm.max_children" "$PHP_FPM_MAX_CHILDREN"
        log_info "PHP-FPM pool: pm.max_children=${PHP_FPM_MAX_CHILDREN} (override: PHP_FPM_MAX_CHILDREN)"
    else
        log_warn "PHP-FPM pool config not found: ${PHP_FPM_POOL_CONF}"
    fi

    PHP_OK=true
    CHANGE_STATUS["PHP-FPM"]="UPDATED"
else
    PHP_OK=false
    CHANGE_STATUS["PHP-FPM"]="CONFIG NOT FOUND"
fi

# =============================================================================
# SERVICE RESTARTS
# =============================================================================

echo
log_info "=== SERVICE RESTARTS ==="

restart_if_ok() {
    local svc="$1" ok_var="$2"
    if ${!ok_var}; then
        restart_service "$svc"
    else
        SERVICE_STATUS["$svc"]="SKIPPED"
        log_warn "$svc пропущен (ошибка конфигурации)"
    fi
}

restart_if_ok mariadb MYSQL_OK

# Postfix и Dovecot перезапускаем только если оба прошли проверку конфигурации
if $POSTFIX_OK && $DOVECOT_OK; then
    restart_service postfix
    restart_service dovecot
else
    SERVICE_STATUS["postfix"]="SKIPPED"
    SERVICE_STATUS["dovecot"]="SKIPPED"
    log_warn "Postfix/Dovecot пропущены: ошибка конфигурации одного из сервисов"
fi

if [[ -n "$PHP_FPM_SERVICE" ]]; then
    restart_if_ok "$PHP_FPM_SERVICE" PHP_OK
else
    SERVICE_STATUS["php-fpm"]="SKIPPED"
    log_warn "PHP-FPM service restart skipped (service not detected)"
fi
restart_if_ok nginx NGINX_OK

# =============================================================================
# ИТОГОВАЯ ТАБЛИЦА
# =============================================================================

echo
echo "======================================================================"
printf "%-15s | %-20s | %-15s\n" "Компонент" "Статус изменений" "Статус службы"
echo "----------------------------------------------------------------------"

printf "%-15s | %-20s | %-15s\n" "Postfix"  "${CHANGE_STATUS[Postfix]:-N/A}"  "${SERVICE_STATUS[postfix]:-N/A}"
printf "%-15s | %-20s | %-15s\n" "Dovecot"  "${CHANGE_STATUS[Dovecot]:-N/A}"  "${SERVICE_STATUS[dovecot]:-N/A}"
printf "%-15s | %-20s | %-15s\n" "MariaDB"  "${CHANGE_STATUS[MariaDB]:-N/A}"  "${SERVICE_STATUS[mariadb]:-N/A}"
printf "%-15s | %-20s | %-15s\n" "Nginx"    "${CHANGE_STATUS[Nginx]:-N/A}"    "${SERVICE_STATUS[nginx]:-N/A}"
printf "%-15s | %-20s | %-15s\n" "PHP-FPM"  "${CHANGE_STATUS[PHP-FPM]:-N/A}" "${SERVICE_STATUS[${PHP_FPM_SERVICE:-php-fpm}]:-N/A}"
echo "======================================================================"
