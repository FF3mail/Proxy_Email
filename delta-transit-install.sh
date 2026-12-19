#!/usr/bin/env bash

set -Eeuo pipefail

# =============================================================================
# DELTA-transit Installer v3.1.0
# Production Candidate
#
# Changelog v3.1.0 (рефакторинг):
#   FIX-1  Удалена мёртвая функция phase_bootstrap() — заменена phase_preflight()
#   FIX-2  Удалено двойное объявление TMP_FILES/cleanup/fatal/on_error/register_tmpfile
#          (дубли были в "Phase 13", которая была кодом верхнего уровня)
#   FIX-3  Исправлен порядок аргументов python3 в update_php_web_config():
#          было   python3 "$tmp" "$PARAM_APP_URL" <<'PY'  (heredoc — это stdin,
#                 а не скрипт; python3 пытался исполнить $tmp как скрипт)
#          стало  python3 - "$tmp" "$PARAM_APP_URL" <<'PY'  (- означает stdin)
#   FIX-4  render_report(): убраны несуществующие фазы Bootstrap/Crypto/Summary,
#          добавлена фаза Audit (которая вычислялась, но не выводилась)
#   FIX-5  initialize_phase_status(): приведена в соответствие с render_report()
#   FIX-6  Лимиты согласованы с якорным документом v2.0 (целевое вложение 150 МБ,
#          с учётом Base64-overhead ~33% фактический SMTP-размер ≈200 МБ):
#          Postfix  message_size_limit: 209715200  (~200 МБ)
#          Postfix  mailbox_size_limit: 314572800  (~300 МБ)
#          Nginx    client_max_body_size: 210M
#          PHP      upload_max_filesize: 200M / post_max_size: 210M
#   FIX-7  Убран ранний  trap cleanup EXIT  до объявления cleanup():
#          трапы устанавливаются только через install_traps() в main()
#   FIX-8  install_systemd_unit(): убраны git-diff артефакты (+) из
#          mail-proxy.service через sed перед копированием
# =============================================================================

SCRIPT_VERSION="3.1.0"

# -----------------------------------------------------------------------------
# Пути
# -----------------------------------------------------------------------------

INSTALL_ROOT="/opt/delta-transit"
VENV_PATH="${INSTALL_ROOT}/venv"
TEMP_DIR="/var/spool/mail-proxy/tmp"
CONFIG_DIR="/etc/mail-proxy"
DB_CONF="${CONFIG_DIR}/db.conf"
MAIL_STORE_CONF="${CONFIG_DIR}/mail-store.conf"
MAIL_STORE_LEGACY_DEFAULT="/var/vmail/vmail1"
CRYPTO_KEY="${CONFIG_DIR}/crypto.key"
SECRETS_FILE="${CONFIG_DIR}/install-secrets.txt"
SYSTEMD_UNIT="/etc/systemd/system/mail-proxy.service"
LOG_DIR="/var/log/mail-proxy"
DAEMON_LOG="${LOG_DIR}/mail-proxy-daemon.log"
WEB_ADMIN_LOG="${LOG_DIR}/web_admin.log"
WEB_ROOT="/var/www/mail-proxy"
NGINX_INCLUDE_CONF="/etc/nginx/conf.d/mail-proxy.conf"
# -----------------------------------------------------------------------------
# Nginx Virtual Host
# -----------------------------------------------------------------------------
NGINX_SITE_AVAILABLE="/etc/nginx/sites-available/mail-proxy.conf"
NGINX_SITE_ENABLED="/etc/nginx/sites-enabled/mail-proxy.conf"

NGINX_SSL_CERT="/etc/ssl/certs/mail-proxy.crt"
NGINX_SSL_KEY="/etc/ssl/private/mail-proxy.key"

NGINX_VHOST_CREATED="no"
NGINX_VHOST_ENABLED="no"
NGINX_CONFLICTS="unknown"
NGINX_SERVER_NAME=""
PHP_FPM_SOCKET_DETECTED=""
SSL_MODE="none"
PANEL_HSTS_CONF="${CONFIG_DIR}/panel-hsts"
PANEL_HSTS_INTENT="disabled"
PANEL_HSTS_APPLY="no"
PANEL_HSTS_INVALID_REASON=""
# -----------------------------------------------------------------------------
SYSCTL_CONF="/etc/sysctl.d/99-mail-proxy.conf"

# -----------------------------------------------------------------------------
# Пакеты
# -----------------------------------------------------------------------------

APT_PACKAGES=(
    python3
    python3-pip
    python3-venv
    mariadb-server
    nginx
    postfix
    dovecot-imapd
    logrotate
    openssl
    curl
    php-cli
    php-fpm
    php-intl
)

# -----------------------------------------------------------------------------
# Группы
# -----------------------------------------------------------------------------

GROUP_LOGS="mail-proxy-logs"
GROUP_CRYPTO="mail-proxy-crypto"

# -----------------------------------------------------------------------------
# Обязательные файлы дистрибутива
# -----------------------------------------------------------------------------

# Локальные модули, которые mail-proxy-daemon.py импортирует при запуске
# (прямые импорты и транзитивное замыкание, включая referent_notify.py).
DAEMON_RUNTIME_MODULES=(
    "./relationship_lookup.py"
    "./supervisor_db.py"
    "./relationship_routing.py"
    "./message_rebuild.py"
    "./attachment_policy.py"
    "./mail_passage_journal.py"
    "./mail_disposal.py"
    "./referent_notify.py"
    "./large_message_gate.py"
    "./mail_store_path.py"
    "./subject_templates.py"
)

REQUIRED_FILES=(
    "./mail-proxy-daemon.py"
    "${DAEMON_RUNTIME_MODULES[@]}"
    "./mail-proxy.service"
    "./logrotate-mail-proxy"
    "./tmpfiles.d-mail-proxy.conf"
    "./schema.sql"
    "./migrations/004_mail_passage_journal.sql"
    "./migrations/005_mail_passage_journal_skipped.sql"
    "./migrations/007_panel_login_attempts.sql"
    "./migrations/008_panel_admins_must_change_password.sql"
    "./migrations/009_clients_referent_id_restrict.sql"
    "./migrations/010_clients_display_name.sql"
    "./migrations/011_subject_templates.sql"
    "./requirements.txt"
)

# -----------------------------------------------------------------------------
# Глобальные переменные
# -----------------------------------------------------------------------------

declare -a TMP_FILES=()
declare -A PHASE_STATUS
_CLEANUP_DONE=0

MYSQL_ROOT_PASSWORD=""
PARAM_DB_PASS=""
PARAM_APP_URL=""
PARAM_PIP_MIRROR=""
PANEL_MASTER_USERNAME=""
PANEL_MASTER_PASSWORD=""

# -----------------------------------------------------------------------------
# Цвета
# -----------------------------------------------------------------------------

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

# -----------------------------------------------------------------------------
# Логирование
# -----------------------------------------------------------------------------

log_info() { echo -e "${GREEN}[INFO]${NC} $*"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error() { echo -e "${RED}[ERROR]${NC} $*"; }
log_ok()    { echo -e "${GREEN}[OK]${NC} $*"; }

# -----------------------------------------------------------------------------
# Временные файлы
# -----------------------------------------------------------------------------

register_tmpfile() {
    TMP_FILES+=("$1")
}

cleanup() {
    if [[ "${_CLEANUP_DONE}" -eq 1 ]]
    then
        return 0
    fi
    _CLEANUP_DONE=1
    local f
    for f in "${TMP_FILES[@]}"
    do
        [[ -n "$f" ]] || continue
        [[ -f "$f" ]] || continue
        rm -f "$f" || true
    done
}

# -----------------------------------------------------------------------------
# Отчёт о фазах
# -----------------------------------------------------------------------------

render_report() {

    echo
    echo "============================================================"
    printf "%-25s %-15s\n" "PHASE" "STATUS"
    echo "------------------------------------------------------------"

    local phase
    for phase in \
        Preflight   \
        Packages    \
        Database    \
        UsersGroups \
        Python      \
        Web         \
        Postfix     \
        Dovecot     \
        PHP         \
        Nginx       \
        Systemd     \
        Validation  \
        Audit
    do
        printf "%-25s %-15s\n" \
            "$phase" \
            "${PHASE_STATUS[$phase]:-NOT_STARTED}"
    done

    echo "============================================================"
}

# -----------------------------------------------------------------------------
# Обработка ошибок
# -----------------------------------------------------------------------------

fatal() {
    local msg="$1"
    log_error "$msg"
    render_report
    exit 1
}

on_error() {
    local rc="$?"
    local line="$1"
    log_error "Unhandled error at line ${line} (exit code ${rc})"
    render_report
    exit "$rc"
}

install_traps() {
    trap cleanup EXIT
    trap 'cleanup; exit 130' INT
    trap 'cleanup; exit 143' TERM
    trap 'on_error $LINENO' ERR
}

# -----------------------------------------------------------------------------
# Вспомогательные функции
# -----------------------------------------------------------------------------

require_root() {
    [[ "${EUID}" -eq 0 ]] || fatal "Run installer as root"
}

require_file() {
    local file="$1"
    [[ -f "$file" ]] || fatal "Required file not found: $file"
}

require_command() {
    local cmd="$1"
    command -v "$cmd" >/dev/null 2>&1 || fatal "Required command not found: $cmd"
}

ensure_group() {
    local group="$1"
    getent group "$group" >/dev/null 2>&1 || groupadd "$group"
}

ensure_user_in_group() {
    local user="$1"
    local group="$2"
    id "$user" >/dev/null 2>&1 || fatal "User not found: $user"
    if ! id -nG "$user" | grep -qw "$group"
    then
        usermod -aG "$group" "$user"
    fi
}

generate_password() {
    openssl rand -base64 32
}

# -----------------------------------------------------------------------------
# Интерактивный ввод
# -----------------------------------------------------------------------------

# Closed stdin (e.g. </dev/null) before preflight: explicit message, not ERR trap.
abort_preflight_stdin_eof() {
    cat >&2 <<'EOF'
[ERROR] Installer input ended before required prompts could be answered.

Non-interactive runs must pipe at least the panel HTTPS URL on the first line of
stdin (then any further prompts your path needs), or run from a console / pseudo-TTY:
  sudo ./delta-transit-install.sh
  # or: script -q -c './delta-transit-install.sh' /tmp/install.log

Fully closed stdin (</dev/null) is not supported. See README.md (Quick start).

If no active panel master exists, the installer aborts in preflight with further
remediation after the URL is supplied on stdin.
EOF
    exit 1
}

ask_public_url() {
    local postfix_hostname=""
    postfix_hostname="$(postconf -h myhostname 2>/dev/null || true)"
    if [[ -n "$postfix_hostname" ]]; then
        log_info "Postfix myhostname is '${postfix_hostname}' — panel URL hostname must differ"
    fi

    while true
    do
        if ! read -rp "Public URL (https://panel.example.com): " PARAM_APP_URL
        then
            if [[ -z "${PARAM_APP_URL:-}" ]]
            then
                abort_preflight_stdin_eof
            fi
        fi
        [[ -n "$PARAM_APP_URL" ]]                          || continue
        [[ "$PARAM_APP_URL" != "https://mail-proxy.local" ]] || continue
        [[ "$PARAM_APP_URL" =~ ^https://  ]]               || continue
        if [[ -n "$postfix_hostname" ]]; then
            local panel_hostname=""
            panel_hostname="$(
                printf '%s\n' "$PARAM_APP_URL" \
                    | sed -E 's#^https://##' \
                    | sed -E 's#/.*$##'
            )"
            if [[ "$panel_hostname" == "$postfix_hostname" ]]; then
                log_warn "Panel hostname equals Postfix myhostname (${postfix_hostname}); choose another URL"
                continue
            fi
        fi
        break
    done
}

ask_pip_mirror() {
    echo -e "\nИногда стандартный сервер пакетов Python недоступен или работает медленно."
    echo "Вы можете использовать альтернативный сервер (зеркало)."
    echo "Например, рабочее зеркало от Яндекса: https://mirror.yandex.ru/pypi/simple/"
    echo "Вводите полный URL, включая http:// или https://, и желательно с /simple/ на конце."
    echo "Если не знаете, что делать, просто нажмите Enter."
    read -rp "Адрес зеркала (или Enter для стандарта): " PARAM_PIP_MIRROR \
        || PARAM_PIP_MIRROR=""

    if [[ -n "$PARAM_PIP_MIRROR" ]]; then
        # Если не начинается с http:// или https://, добавляем https://
        if [[ ! "$PARAM_PIP_MIRROR" =~ ^https?:// ]]; then
            PARAM_PIP_MIRROR="https://${PARAM_PIP_MIRROR}"
            log_info "Добавлена схема https://, зеркало: $PARAM_PIP_MIRROR"
        fi
        # Если не заканчивается на /simple/ (или /simple), добавляем /simple/
        if [[ ! "$PARAM_PIP_MIRROR" =~ /simple/*$ ]]; then
            PARAM_PIP_MIRROR="${PARAM_PIP_MIRROR%/}/simple/"
            log_info "Добавлен суффикс /simple/, зеркало: $PARAM_PIP_MIRROR"
        fi
    fi
}

# -----------------------------------------------------------------------------
# MariaDB auth
# -----------------------------------------------------------------------------

mysql_root_can_use_socket() {
    mysql -u root -e "SELECT 1" >/dev/null 2>&1
}

mysql_write_client_option_file() {
    local cnf="$1"
    local user="$2"
    local pass="$3"
    touch "$cnf"
    chmod 600 "$cnf"
    if ! MYSQL_CNF_PASS="$pass" python3 - "$cnf" "$user" <<'PY'
import os
import sys

cnf_path = sys.argv[1]
user = sys.argv[2]
password = os.environ.pop("MYSQL_CNF_PASS", "")
if "\0" in password or "\n" in password or "\r" in password:
    sys.exit(2)


def cnf_value(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


with open(cnf_path, "w", encoding="utf-8") as f:
    f.write("[client]\n")
    f.write(f"user={cnf_value(user)}\n")
    f.write(f"password={cnf_value(password)}\n")
PY
    then
        rm -f "$cnf"
        fatal "MariaDB password rejected (must not contain newline or NUL)"
    fi
}

# Run mysql using only the given option file (--defaults-file alone; no ~/.my.cnf).
mysql_client_with_defaults_file() {
    local cnf="$1"
    shift
    mysql \
        --defaults-file="${cnf}" \
        "$@"
}

# Root mysql CLI without -p on argv (password in chmod-600 option file only).
mysql_root_client() {
    local cnf rc
    trap - RETURN
    if [[ -z "${MYSQL_ROOT_PASSWORD}" ]] && mysql_root_can_use_socket
    then
        mysql -u root "$@"
        return $?
    fi
    cnf="$(mktemp)"
    register_tmpfile "$cnf"
    trap "rm -f $(printf '%q' "$cnf")" RETURN
    mysql_write_client_option_file "$cnf" root "$MYSQL_ROOT_PASSWORD"
    mysql_client_with_defaults_file "${cnf}" "$@"
    rc=$?
    rm -f "$cnf"
    trap - RETURN
    return "$rc"
}

mysql_root_exec() {
    local sql="$1"
    mysql_root_client -e "$sql"
}

# Run SQL that contains secrets via stdin (never -e on argv).
# Process substitution keeps mysql_root_client in the current shell so
# register_tmpfile / RETURN cleanup behave like other mysql_root_client calls.
mysql_root_exec_stdin() {
    local sql="$1"
    mysql_root_client < <(printf '%s\n' "$sql")
}

ask_mysql_root_password() {
    if mysql_root_can_use_socket
    then
        return 0
    fi
    if ! read -rsp "MariaDB root password: " MYSQL_ROOT_PASSWORD
    then
        abort_preflight_stdin_eof
    fi
    echo
    if ! mysql_root_client -e "SELECT 1" >/dev/null
    then
        fatal "MariaDB root password validation failed"
    fi
}

# Panel master account (PROMPT 24). Username + password are interactive only;
# plaintext is never written to install-secrets.txt or any other file.
ask_panel_master_credentials() {
    local pass1 pass2
    while true
    do
        read -rp "Panel master username: " PANEL_MASTER_USERNAME
        PANEL_MASTER_USERNAME="${PANEL_MASTER_USERNAME#"${PANEL_MASTER_USERNAME%%[![:space:]]*}"}"
        PANEL_MASTER_USERNAME="${PANEL_MASTER_USERNAME%"${PANEL_MASTER_USERNAME##*[![:space:]]}"}"
        if [[ -z "${PANEL_MASTER_USERNAME}" ]]
        then
            echo "Username must not be empty." >&2
            continue
        fi
        if (( ${#PANEL_MASTER_USERNAME} > 100 ))
        then
            echo "Username must be at most 100 characters." >&2
            continue
        fi
        break
    done

    while true
    do
        read -rsp "Panel master password: " pass1
        echo
        read -rsp "Confirm panel master password: " pass2
        echo
        if [[ -z "${pass1}" ]]
        then
            echo "Password must not be empty." >&2
            continue
        fi
        if (( ${#pass1} < 8 ))
        then
            echo "Password must be at least 8 characters." >&2
            continue
        fi
        if [[ "${pass1}" != "${pass2}" ]]
        then
            echo "Passwords do not match." >&2
            continue
        fi
        PANEL_MASTER_PASSWORD="${pass1}"
        pass1=""
        pass2=""
        break
    done
}

ensure_panel_admins_table() {
    log_info "Ensuring panel_admins table exists"
    mysql_mail_proxy_client \
        <<'SQL'
CREATE TABLE IF NOT EXISTS panel_admins (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    username VARCHAR(100) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    role ENUM('master','admin') NOT NULL DEFAULT 'admin',
    active TINYINT(1) NOT NULL DEFAULT 1,
    must_change_password TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_panel_admins_username (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
SQL
}

# Idempotent JRN-1 / DAT-2 upgrade path (issue #190): applies migrations/004 then 005 as root.
ensure_mail_passage_journal_table() {
    local migration_004="./migrations/004_mail_passage_journal.sql"
    local migration_005="./migrations/005_mail_passage_journal_skipped.sql"
    require_file "$migration_004"
    require_file "$migration_005"
    log_info "Ensuring mail_passage_journal table exists (migrations 004+005, idempotent)"
    if ! mysql_root_client "${DB_NAME}" < "$migration_004"
    then
        fatal "mail_passage_journal migration 004 failed (see mysql/mariadb errors above)"
    fi
    if ! mysql_root_client "${DB_NAME}" < "$migration_005"
    then
        fatal "mail_passage_journal migration 005 failed (see mysql/mariadb errors above)"
    fi
    log_ok "mail_passage_journal migrations 004+005 applied (CREATE IF NOT EXISTS + skipped/detail)"
}

# Idempotent DAT-18 / SEC-10 upgrade path (issue #140): applies migrations/007 as root.
ensure_panel_login_attempts_table() {
    local migration_file="./migrations/007_panel_login_attempts.sql"
    require_file "$migration_file"
    log_info "Ensuring panel_login_attempts table exists (migration 007, idempotent)"
    if ! mysql_root_client "${DB_NAME}" < "$migration_file"
    then
        fatal "panel_login_attempts migration failed (see mysql/mariadb errors above)"
    fi
    log_ok "panel_login_attempts migration applied (CREATE TABLE IF NOT EXISTS only)"
}

# Idempotent DAT-9 / SEC-11 upgrade path (issue #138): applies migrations/008 as root.
ensure_panel_admins_must_change_password_column() {
    local migration_file="./migrations/008_panel_admins_must_change_password.sql"
    require_file "$migration_file"
    log_info "Ensuring panel_admins.must_change_password column exists (migration 008, idempotent)"
    if ! mysql_root_client "${DB_NAME}" < "$migration_file"
    then
        fatal "panel_admins.must_change_password migration failed (see mysql/mariadb errors above)"
    fi
    log_ok "panel_admins.must_change_password migration applied (ADD COLUMN IF NOT EXISTS only)"
}

# Idempotent DAT-24 upgrade path (issue #35): clients.display_name.
ensure_clients_display_name_column() {
    local migration_file="./migrations/010_clients_display_name.sql"
    require_file "$migration_file"
    log_info "Ensuring clients.display_name column exists (migration 010, idempotent)"
    if ! mysql_root_client "${DB_NAME}" < "$migration_file"
    then
        fatal "clients.display_name migration failed (see mysql/mariadb errors above)"
    fi
    log_ok "clients.display_name migration applied (ADD COLUMN IF NOT EXISTS only)"
}

# Idempotent DAT-23 upgrade path (issue #292): subject_templates.
ensure_subject_templates_table() {
    local migration_file="./migrations/011_subject_templates.sql"
    require_file "$migration_file"
    log_info "Ensuring subject_templates table exists (migration 011, idempotent)"
    if ! mysql_root_client "${DB_NAME}" < "$migration_file"
    then
        fatal "subject_templates migration failed (see mysql/mariadb errors above)"
    fi
    log_ok "subject_templates migration applied (CREATE TABLE IF NOT EXISTS + seed)"
}

clients_display_name_column_exists() {
    local count
    count="$(
        mysql_mail_proxy_client \
            -N -e "SHOW COLUMNS FROM clients LIKE 'display_name';" \
            2>/dev/null \
            || true
    )"
    [[ -n "${count}" ]]
}

# Idempotent DAT-11 upgrade path (issue #161): clients.referent_id ON DELETE RESTRICT.
ensure_clients_referent_fk_restrict() {
    local migration_file="./migrations/009_clients_referent_id_restrict.sql"
    require_file "$migration_file"
    log_info "Ensuring clients.referent_id FK uses ON DELETE RESTRICT (migration 009, idempotent)"
    if ! mysql_root_client "${DB_NAME}" < "$migration_file"
    then
        fatal "clients.referent_id RESTRICT migration failed (see mysql/mariadb errors above)"
    fi
    log_ok "clients.referent_id FK migration applied (ON DELETE RESTRICT)"
}

panel_admins_must_change_password_column_exists() {
    local count
    count="$(
        mysql_mail_proxy_client \
            -N -e "SHOW COLUMNS FROM panel_admins LIKE 'must_change_password';" \
            2>/dev/null \
            || true
    )"
    [[ -n "${count}" ]]
}

clients_referent_fk_delete_rule_is_restrict() {
    local rule
    rule="$(
        mysql_mail_proxy_client \
            -N -e "
                SELECT rc.DELETE_RULE
                FROM information_schema.REFERENTIAL_CONSTRAINTS rc
                INNER JOIN information_schema.KEY_COLUMN_USAGE kcu
                    ON kcu.CONSTRAINT_SCHEMA = rc.CONSTRAINT_SCHEMA
                    AND kcu.CONSTRAINT_NAME = rc.CONSTRAINT_NAME
                    AND kcu.TABLE_NAME = rc.TABLE_NAME
                WHERE rc.CONSTRAINT_SCHEMA = DATABASE()
                  AND rc.TABLE_NAME = 'clients'
                  AND rc.REFERENCED_TABLE_NAME = 'referents'
                  AND kcu.COLUMN_NAME = 'referent_id'
                LIMIT 1;
            " \
            2>/dev/null \
            || true
    )"
    [[ "${rule}" == "RESTRICT" ]]
}

panel_login_attempts_table_exists() {
    local count
    count="$(
        mysql_mail_proxy_client \
            -N -e "SHOW TABLES LIKE 'panel_login_attempts';" \
            2>/dev/null \
            || true
    )"
    [[ -n "${count}" ]]
}

mail_passage_journal_table_exists() {
    local count
    count="$(
        mysql_mail_proxy_client \
            -N -e "SHOW TABLES LIKE 'mail_passage_journal';" \
            2>/dev/null \
            || true
    )"
    [[ -n "${count}" ]]
}

panel_master_exists() {
    local count
    count="$(
        mysql_mail_proxy_client \
            -N -e "SELECT COUNT(*) FROM panel_admins WHERE role = 'master';"
    )"
    [[ "${count}" -gt 0 ]]
}

panel_active_master_exists() {
    local count
    count="$(
        mysql_mail_proxy_client \
            -N -e "SELECT COUNT(*) FROM panel_admins WHERE role = 'master' AND active = 1;"
    )"
    [[ "${count}" -gt 0 ]]
}

installer_has_tty() {
    [[ -t 0 ]]
}

# Stubbable wrapper for tests (issue #255 manual mail-store prompts).
installer_prompt_read_line() {
    local __varname="$1"
    local __prompt="$2"
    local __line=""

    printf '%s' "$__prompt" >&2
    if ! IFS= read -r __line
    then
        printf -v "$__varname" ''
        return 1
    fi
    __line="${__line%$'\r'}"
    printf -v "$__varname" '%s' "$__line"
    return 0
}

abort_panel_master_no_tty() {
    cat >&2 <<'EOF'
[ERROR] No active panel master and no interactive TTY available.

Non-interactive install/upgrade cannot auto-generate operator credentials.
Aborting in preflight before schema or credential changes.

Remediation (choose one):
  1. Run from a console session (or wrap with a pseudo-TTY):
       sudo ./delta-transit-install.sh
       # or:  script -q -c './delta-transit-install.sh' /tmp/install.log
     Complete the prompts for master username/password.

  2. If the database already exists, seed master manually (hash only):
       HASH=$(php -r 'echo password_hash("YOUR_PASSWORD", PASSWORD_DEFAULT);')
       umask 077
       APP_CNF=$(mktemp)
       chmod 600 "$APP_CNF"
       read -rsp "mail_proxy DB password: " _MP_PASS; echo
       MYSQL_CNF_PASS="$_MP_PASS" python3 - "$APP_CNF" mail_proxy <<'PY'
import os, sys
cnf, user = sys.argv[1], sys.argv[2]
password = os.environ.pop("MYSQL_CNF_PASS", "")
escaped = password.replace("\\", "\\\\").replace('"', '\\"')
with open(cnf, "w", encoding="utf-8") as f:
    f.write("[client]\n")
    f.write(f'user="{user}"\n')
    f.write(f'password="{escaped}"\n')
PY
       mysql --defaults-file="$APP_CNF" mail_proxy -e \
         "INSERT INTO panel_admins (username, password_hash, role, active) VALUES ('YOUR_USER', '$HASH', 'master', 1);"
       rm -f "$APP_CNF"

Then re-run the installer.
EOF
    exit 1
}

# Best-effort: true if db.conf exists and an active master row is present.
try_detect_active_panel_master() {
    local db_pass count

    db_pass="$(resolve_db_pass 2>/dev/null || true)"
    [[ -n "${db_pass}" ]] || return 1

    count="$(
        mysql_mail_proxy_client \
            -N -e "SELECT COUNT(*) FROM panel_admins WHERE role = 'master' AND active = 1;" \
            2>/dev/null || true
    )"
    [[ "${count}" =~ ^[0-9]+$ ]] || return 1
    [[ "${count}" -gt 0 ]]
}

# PROMPT-26: fail before Database phase when master cannot be seeded.
preflight_panel_master_readiness() {
    log_info "Checking panel master bootstrap path (before schema/credential changes)"

    if try_detect_active_panel_master
    then
        log_ok "Active panel master already present — interactive master seed not required"
        return 0
    fi

    if ! installer_has_tty
    then
        abort_panel_master_no_tty
    fi

    if [[ -z "${PANEL_MASTER_USERNAME:-}" || -z "${PANEL_MASTER_PASSWORD:-}" ]]
    then
        ask_panel_master_credentials
    fi
    log_ok "Panel master credentials collected for Database phase seed"
}

# Idempotent panel-auth migration: schema + master seed (PROMPT 25 upgrade path).
migrate_panel_auth() {
    install_traps
    log_info "Panel auth migration (idempotent)"
    ensure_panel_admins_table
    ensure_mail_passage_journal_table
    ensure_panel_login_attempts_table
    ensure_panel_admins_must_change_password_column
    ensure_clients_referent_fk_restrict
    ensure_clients_display_name_column
    ensure_subject_templates_table
    seed_panel_master
}

# Seeds exactly one master via PHP password_hash(); never logs or stores plaintext.
seed_panel_master() {
    if panel_active_master_exists
    then
        log_ok "Active panel master present — skipping seed"
        PANEL_MASTER_USERNAME=""
        PANEL_MASTER_PASSWORD=""
        return 0
    fi

    if panel_master_exists
    then
        fatal "Panel master exists but active=0. Remediation: UPDATE panel_admins SET active=1 WHERE role='master' LIMIT 1; then re-run installer."
    fi

    if [[ -z "${PANEL_MASTER_USERNAME:-}" || -z "${PANEL_MASTER_PASSWORD:-}" ]]
    then
        if installer_has_tty
        then
            ask_panel_master_credentials
        else
            # Should have been caught in preflight; keep as hard safety net.
            abort_panel_master_no_tty
        fi
    fi

    require_command php

    log_info "Seeding panel master account (hash only)"
    local hash user_sql hash_sql
    hash="$(
        PANEL_MASTER_PASSWORD="${PANEL_MASTER_PASSWORD}" php -r \
            'echo password_hash(getenv("PANEL_MASTER_PASSWORD"), PASSWORD_DEFAULT);'
    )"
    unset PANEL_MASTER_PASSWORD
    PANEL_MASTER_PASSWORD=""

    if [[ -z "${hash}" ]]
    then
        fatal "password_hash produced empty output"
    fi

    user_sql="$(escape_sql_string "${PANEL_MASTER_USERNAME}")"
    hash_sql="$(escape_sql_string "${hash}")"
    hash=""

    mysql_mail_proxy_client \
        -e "INSERT INTO panel_admins (username, password_hash, role, active)
            VALUES ('${user_sql}', '${hash_sql}', 'master', 1);"

    PANEL_MASTER_USERNAME=""
    log_ok "Panel master account seeded"
}

validate_panel_auth() {
    log_info "Validating panel authentication (upgrade safety)"
    ensure_panel_admins_table

    if mail_passage_journal_table_exists
    then
        log_ok "Database: mail_passage_journal table present (JRN-1 / DAT-2)"
    else
        log_warn "Database: mail_passage_journal missing — daemon journal writes fail-closed until migrations 004+005 are applied"
    fi

    if panel_login_attempts_table_exists
    then
        log_ok "Panel auth: panel_login_attempts table present (DAT-18)"
    else
        log_warn "Panel auth: panel_login_attempts table missing — login throttle is fail-closed until migration 007 is applied"
    fi

    if panel_admins_must_change_password_column_exists
    then
        log_ok "Panel auth: panel_admins.must_change_password column present (DAT-9)"
    else
        log_warn "Panel auth: panel_admins.must_change_password column missing — password-change gate is fail-closed until migration 008 is applied"
    fi

    if clients_referent_fk_delete_rule_is_restrict
    then
        log_ok "Database: clients.referent_id FK uses ON DELETE RESTRICT (DAT-11)"
    else
        log_warn "Database: clients.referent_id FK not RESTRICT — apply migrations/009 or re-run installer Database phase"
    fi

    if clients_display_name_column_exists
    then
        log_ok "Database: clients.display_name column present (DAT-24)"
    else
        log_warn "Database: clients.display_name missing — apply migrations/010 or re-run installer Database phase"
    fi

    if panel_active_master_exists
    then
        log_ok "Panel auth: active master present"
        return 0
    fi

    if panel_master_exists
    then
        log_warn "Panel auth: master exists but inactive — panel login disabled until reactivated"
        return 0
    fi

    log_warn "Panel auth: no master account — panel login disabled; run installer interactively to seed"
}

# =============================================================================
# ФАЗА 0: Preflight
# =============================================================================

phase_preflight() {

    log_info "Phase: Preflight"

    require_root

    local f
    for f in "${REQUIRED_FILES[@]}"
    do
        require_file "$f"
    done

    ask_public_url
    ask_mysql_root_password
    ask_pip_mirror
    preflight_resolve_mail_store
    preflight_panel_master_readiness

    command -v systemd-analyze >/dev/null 2>&1 \
        || log_warn "systemd-analyze not available"

    PHASE_STATUS["Preflight"]="OK"
    log_ok "Preflight completed"
}

# =============================================================================
# ФАЗА 1: Packages / OS
# =============================================================================

apt_update_once() {
    if [[ ! -f /tmp/.delta-transit-apt-updated ]]
    then
        log_info "Updating package index"
        apt-get update -qq
        touch /tmp/.delta-transit-apt-updated
    fi
}

package_installed() {
    local pkg="$1"
    dpkg -s "$pkg" >/dev/null 2>&1
}

ensure_package() {
    local pkg="$1"
    if package_installed "$pkg"
    then
        log_info "Package already installed: $pkg"
        return 0
    fi
    apt_update_once
    log_info "Installing package: $pkg"
    DEBIAN_FRONTEND=noninteractive apt-get install -y "$pkg"
}

ensure_packages() {
    local pkg
    for pkg in "${APT_PACKAGES[@]}"
    do
        ensure_package "$pkg"
    done
}

verify_installed_binaries() {
    local commands=(
        python3 pip3 mysql nginx postconf doveconf systemctl openssl
    )
    local cmd
    for cmd in "${commands[@]}"
    do
        require_command "$cmd"
    done
}

enable_services_if_present() {
    local services=( mariadb nginx postfix dovecot php8.1-fpm php8.2-fpm php8.3-fpm )
    local svc
    for svc in "${services[@]}"
    do
        if systemctl list-unit-files \
            | awk '{print $1}' \
            | grep -qx "${svc}.service"
        then
            systemctl enable "$svc" >/dev/null 2>&1 || true
            systemctl start  "$svc" >/dev/null 2>&1 || true
        fi
    done
}

ensure_vmail_user_exists() {
    if id vmail >/dev/null 2>&1
    then
        return 0
    fi
    log_warn "User vmail not found"
    log_info "Creating system user vmail"
    useradd \
        --system \
        --home-dir /var/vmail \
        --shell /usr/sbin/nologin \
        vmail
    mkdir -p /var/vmail
    chown vmail:vmail /var/vmail
    chmod 0750 /var/vmail
}

create_base_directories() {
    install -d -m 0750 -o root -g vmail "$INSTALL_ROOT"  # pragma: allowlist secret
    # Issue #288: do not reset CONFIG_DIR owner/group/mode on re-run; secure_config_directory
    # applies mail-proxy-crypto only after later phases. Abort before that must not block
    # www-data/vmail traversal of an existing installation.
    if [[ ! -d "$CONFIG_DIR" ]]
    then
        install -d -m 0750 -o root -g root "$CONFIG_DIR"  # pragma: allowlist secret
    fi
    install -d -m 2750 -o vmail -g "$GROUP_LOGS" "$LOG_DIR"
    install -d -m 0700 -o vmail -g vmail "$TEMP_DIR"
}

install_sysctl_profile() {
    local tmp
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cat > "$tmp" <<'EOF'
#
# DELTA-transit
#
fs.inotify.max_user_watches = 65536
EOF
    chmod 0644 "$tmp"
    chown root:root "$tmp"
    mv "$tmp" "$SYSCTL_CONF"

    sysctl --system >/dev/null 2>&1 || true
}

verify_network_stack() {
    systemctl is-active mariadb >/dev/null 2>&1 || log_warn "MariaDB not active"
    systemctl is-active nginx   >/dev/null 2>&1 || log_warn "Nginx not active"
    systemctl is-active postfix >/dev/null 2>&1 || log_warn "Postfix not active"
    systemctl is-active dovecot >/dev/null 2>&1 || log_warn "Dovecot not active"
}

phase_packages() {

    log_info "Phase: Packages"

    ensure_packages
    validate_php_intl_extensions
    verify_installed_binaries
    ensure_vmail_user_exists
    ensure_group "$GROUP_LOGS"
    ensure_group "$GROUP_CRYPTO"
    create_base_directories
    install_sysctl_profile
    enable_services_if_present
    verify_network_stack

    PHASE_STATUS["Packages"]="OK"
    log_ok "Packages phase completed"
}

# =============================================================================
# ФАЗА 2: MariaDB / Schema / Secrets
# =============================================================================

DB_NAME="mail_proxy"
DB_USER="mail_proxy"
DB_INSTALL_STATE=""
DB_EXISTING_PASS=""

escape_sql_string() {
    printf "%s" "$1" | sed "s/'/''/g"
}

ensure_mariadb_running() {
    systemctl start mariadb
    local i
    for ((i=0; i<20; i++))
    do
        if mysqladmin ping >/dev/null 2>&1
        then
            return 0
        fi
        sleep 1
    done
    fatal "MariaDB did not become ready"
}

generate_db_password() {
    if [[ -n "${PARAM_DB_PASS}" ]]
    then
        return 0
    fi
    PARAM_DB_PASS="$(generate_password)"
}

database_user_exists() {
    local db_user_sql result
    db_user_sql="$(escape_sql_string "$DB_USER")"
    if ! result="$(mysql_root_client --batch --skip-column-names -e "
        SELECT EXISTS(
            SELECT 1
            FROM mysql.user
            WHERE User = '${db_user_sql}' AND Host = 'localhost'
        );
    ")"
    then
        fatal "Cannot determine whether database account ${DB_USER}@localhost exists"
    fi
    case "$result" in
        0) return 1 ;;
        1) return 0 ;;
        *) fatal "Unexpected result while checking database account ${DB_USER}@localhost" ;;
    esac
}

determine_database_install_state() {
    local user_exists="no"
    local conf_exists="no"
    if database_user_exists
    then
        user_exists="yes"
    fi
    if [[ -f "$DB_CONF" ]]
    then
        conf_exists="yes"
    fi

    if [[ "$user_exists" == "yes" && "$conf_exists" == "yes" ]]
    then
        if [[ -n "$PARAM_DB_PASS" ]]
        then
            fatal "PARAM_DB_PASS cannot be used when ${DB_USER}@localhost and ${DB_CONF} already exist; unset it and re-run"
        fi
        if ! DB_EXISTING_PASS="$(read_db_pass_from_conf 2>/dev/null)"
        then
            fatal "Inconsistent database credentials: ${DB_CONF} cannot be parsed or has no db.db_pass. Restore a valid db.conf from backup, then re-run."
        fi
        if [[ -z "$DB_EXISTING_PASS" ]]
        then
            fatal "Inconsistent database credentials: ${DB_CONF} has an empty db.db_pass. Restore a valid db.conf from backup, then re-run."
        fi
        DB_INSTALL_STATE="existing"
        log_info "Existing database account and db.conf detected; preserving both unchanged"
        return 0
    fi

    if [[ "$user_exists" == "no" && "$conf_exists" == "no" ]]
    then
        DB_INSTALL_STATE="fresh"
        return 0
    fi

    if [[ "$user_exists" == "yes" ]]
    then
        fatal "Inconsistent database credentials: ${DB_USER}@localhost exists but ${DB_CONF} is missing. Restore db.conf from backup or remove the database account, then re-run."
    fi
    fatal "Inconsistent database credentials: ${DB_CONF} exists but ${DB_USER}@localhost is missing. Restore the database account or remove db.conf, then re-run."
}

create_database() {
    mysql_root_exec "
        CREATE DATABASE IF NOT EXISTS ${DB_NAME}
        CHARACTER SET utf8mb4
        COLLATE utf8mb4_unicode_ci;
    "
}

create_database_user() {
    local db_pass_sql
    db_pass_sql="$(escape_sql_string "$PARAM_DB_PASS")"

    mysql_root_exec_stdin "
        CREATE USER IF NOT EXISTS '${DB_USER}'@'localhost'
        IDENTIFIED BY '${db_pass_sql}';
    "
    mysql_root_exec_stdin "
        ALTER USER '${DB_USER}'@'localhost'
        IDENTIFIED BY '${db_pass_sql}';
    "
    mysql_root_exec "
        GRANT ALL PRIVILEGES ON ${DB_NAME}.* TO '${DB_USER}'@'localhost';
    "
    mysql_root_exec "FLUSH PRIVILEGES;"
}

schema_already_installed() {
    mysql_mail_proxy_client \
        -e "SHOW TABLES;" \
        2>/dev/null \
        | grep -q .
}

import_schema() {
    if schema_already_installed
    then
        log_warn "Database already contains tables"
        return 0
    fi
    log_info "Importing schema.sql"
    if ! mysql_root_client "${DB_NAME}" < ./schema.sql
    then
        fatal "schema.sql import failed (see mysql/mariadb errors above)"
    fi
}

write_db_config() {
    log_info "Writing db.conf"
    local tmp_file
    tmp_file="$(mktemp)"
    register_tmpfile "$tmp_file"

    if ! DB_CONF_PASS="$PARAM_DB_PASS" python3 - "$tmp_file" <<'PY'
import configparser
import io
import os
import sys

password = os.environ.pop("DB_CONF_PASS", "")
if not password:
    sys.exit("DB_CONF_PASS missing")
outfile = sys.argv[1]

cfg = configparser.ConfigParser()
cfg["db"] = {
    "db_host": "127.0.0.1",
    "db_user": "mail_proxy",
    "db_pass": password,
    "db_name": "mail_proxy",
    "db_port": "3306",
}

with open(outfile, "w", encoding="utf-8") as f:
    cfg.write(f)

# Round-trip: value read back must match exactly (covers #, =, whitespace).
read_back = configparser.ConfigParser()
read_back.read(outfile)
if read_back.get("db", "db_pass") != password:
    sys.exit("db.conf round-trip verification failed")

# Regression probe for characters that break naive manual quoting (in memory only).
probe = configparser.ConfigParser()
probe["db"] = {"db_pass": "p#ass=word with spaces"}
probe_buf = io.StringIO()
probe.write(probe_buf)
probe_read = configparser.ConfigParser()
probe_read.read_string(probe_buf.getvalue())
if probe_read.get("db", "db_pass") != "p#ass=word with spaces":
    sys.exit("db.conf special-character round-trip failed")
PY
    then
        rm -f "$tmp_file"
        fatal "db.conf write failed"
    fi

    chmod 0640 "$tmp_file"
    chown root:"$GROUP_CRYPTO" "$tmp_file"
    mv "$tmp_file" "$DB_CONF"
}

# Read-only iRedMail vmail DB credentials for panel Maildir resolution (PROMPT-43).
provision_vmail_lookup_config() {
    local map_file="/etc/postfix/mysql/virtual_mailbox_maps.cf"
    local out_file="${CONFIG_DIR}/vmail-lookup.conf"

    if [[ ! -f "$map_file" ]]
    then
        log_info "iRedMail mailbox map not found; skipping vmail-lookup.conf"
        return 0
    fi

    if [[ -f "$out_file" ]]
    then
        log_info "vmail-lookup.conf already present"
        return 0
    fi

    log_info "Provisioning vmail-lookup.conf for referent Maildir resolution"

    python3 - "$map_file" "$out_file" <<'PY'
import configparser
import sys

map_file, out_file = sys.argv[1], sys.argv[2]
parsed = {}

with open(map_file, encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key.strip().lower()] = value.strip()

required = ("hosts", "user", "password", "dbname")
for key in required:
    if key not in parsed or not parsed[key]:
        raise SystemExit(f"Missing {key} in {map_file}")

host = parsed["hosts"]
port = "3306"
if ":" in host:
    host, port = host.split(":", 1)

cfg = configparser.ConfigParser()
cfg["vmail"] = {
    "db_host": host,
    "db_port": port,
    "db_user": parsed["user"],
    "db_pass": parsed["password"],
    "db_name": parsed["dbname"],
}

with open(out_file, "w", encoding="utf-8") as f:
    cfg.write(f)
PY

    chmod 0640 "$out_file"
    chown root:"$GROUP_CRYPTO" "$out_file"
    log_ok "vmail-lookup.conf provisioned"
}

read_db_pass_from_conf() {
    python3 - "$DB_CONF" <<'PY'
import configparser
import sys

cfg = configparser.ConfigParser()
cfg.read(sys.argv[1])
print(cfg.get("db", "db_pass"))
PY
}

# mail_proxy password for mysql CLI: PARAM_DB_PASS during fresh Database phase,
# else read from db.conf (validation-only re-runs, upgrades).
resolve_db_pass() {
    if [[ -n "${PARAM_DB_PASS}" ]]
    then
        printf '%s\n' "${PARAM_DB_PASS}"
        return 0
    fi
    if [[ -n "${DB_EXISTING_PASS}" ]]
    then
        printf '%s\n' "${DB_EXISTING_PASS}"
        return 0
    fi
    read_db_pass_from_conf
}

# Shared mail_proxy mysql CLI: password in chmod-600 option file only (never -p on argv).
_mysql_mail_proxy_client_with_pass() {
    local db_pass="$1"
    shift
    local cnf rc
    trap - RETURN
    cnf="$(mktemp)"
    register_tmpfile "$cnf"
    trap "rm -f $(printf '%q' "$cnf")" RETURN
    mysql_write_client_option_file "$cnf" "${DB_USER}" "$db_pass"
    mysql_client_with_defaults_file "${cnf}" "${DB_NAME}" "$@"
    rc=$?
    rm -f "$cnf"
    trap - RETURN
    return "$rc"
}

# Uses PARAM_DB_PASS when set (Database phase), else db.conf.
mysql_mail_proxy_client() {
    _mysql_mail_proxy_client_with_pass "$(resolve_db_pass)" "$@"
}

# Always db.conf — validation/audit must not trust PARAM_DB_PASS alone.
mysql_mail_proxy_client_from_conf() {
    _mysql_mail_proxy_client_with_pass "$(read_db_pass_from_conf)" "$@"
}

validate_db_connectivity() {
    mysql_mail_proxy_client_from_conf \
        -e "SELECT 1;" \
        >/dev/null
}

# Ciphertext columns used by Cryptor (schema.sql / daemon / panel).
# Count non-NULL AND non-empty values only. Ran solely when crypto.key is absent.
count_encrypted_ciphertext_rows() {
    mysql_mail_proxy_client -N -B <<'SQL'
SELECT
  (SELECT COUNT(*) FROM external_accounts WHERE password_enc IS NOT NULL AND password_enc <> ''),
  (SELECT COUNT(*) FROM external_accounts WHERE client_secret_enc IS NOT NULL AND client_secret_enc <> ''),
  (SELECT COUNT(*) FROM oauth_tokens WHERE access_token_enc IS NOT NULL AND access_token_enc <> ''),
  (SELECT COUNT(*) FROM oauth_tokens WHERE refresh_token_enc IS NOT NULL AND refresh_token_enc <> '');
SQL
}

warn_crypto_key_replace_ciphertext() {
    local n_password="$1"
    local n_client_secret="$2"
    local n_access="$3"
    local n_refresh="$4"
    log_warn "crypto.key is missing, but the database still holds encrypted values"
    cat >&2 <<EOF
  external_accounts.password_enc: ${n_password}
  external_accounts.client_secret_enc: ${n_client_secret}
  oauth_tokens.access_token_enc: ${n_access}
  oauth_tokens.refresh_token_enc: ${n_refresh}

A new key would make those secrets unreadable (SEC-5). Stored external-account
passwords and OAuth tokens would have to be re-entered.

To restore the previous key: copy the backup to ${CRYPTO_KEY}
(mode 0640, owner root:${GROUP_CRYPTO}) and re-run the installer.
Do not mint a replacement unless you intend to discard the existing ciphertext.
EOF
}

ask_crypto_key_replace_confirmation() {
    local word=""
    local prompt="Type REPLACE-KEY to create a new key (anything else aborts without creating a key): "
    printf '%s' "$prompt" >&2
    if ! IFS= read -r word
    then
        word=""
    fi
    word="${word%$'\r'}"
    if [[ "$word" != "REPLACE-KEY" ]]
    then
        fatal "Confirmation word not accepted; crypto.key was not created"
    fi
}

generate_crypto_key() {
    if [[ -f "$CRYPTO_KEY" ]]
    then
        chmod 0640 "$CRYPTO_KEY"
        chown root:"$GROUP_CRYPTO" "$CRYPTO_KEY"
        return 0
    fi

    local row n_password n_client_secret n_access n_refresh extra total
    if ! row="$(count_encrypted_ciphertext_rows)"
    then
        fatal "Cannot check encrypted values in the database; refusing to create crypto.key"
    fi
    extra=""
    n_password=""
    n_client_secret=""
    n_access=""
    n_refresh=""
    read -r n_password n_client_secret n_access n_refresh extra <<< "${row}" || true
    if [[ -n "${extra}" ]] \
        || [[ ! "${n_password}" =~ ^[0-9]+$ ]] \
        || [[ ! "${n_client_secret}" =~ ^[0-9]+$ ]] \
        || [[ ! "${n_access}" =~ ^[0-9]+$ ]] \
        || [[ ! "${n_refresh}" =~ ^[0-9]+$ ]]
    then
        fatal "Cannot check encrypted values in the database; refusing to create crypto.key"
    fi
    total=$((n_password + n_client_secret + n_access + n_refresh))
    if [[ "$total" -gt 0 ]]
    then
        warn_crypto_key_replace_ciphertext \
            "$n_password" "$n_client_secret" "$n_access" "$n_refresh"
        if ! installer_has_tty
        then
            fatal "Non-interactive run: refusing to create crypto.key while encrypted values exist. Restore the old key from backup and re-run."
        fi
        ask_crypto_key_replace_confirmation
    fi

    local tmp_key
    tmp_key="$(mktemp)"
    register_tmpfile "$tmp_key"

    python3 - <<'PY' > "$tmp_key"
import secrets
print(secrets.token_hex(32))
PY

    chmod 0640 "$tmp_key"
    chown root:"$GROUP_CRYPTO" "$tmp_key"
    mv "$tmp_key" "$CRYPTO_KEY"
}

write_install_secrets() {
    local tmp
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cat > "$tmp" <<EOF
DELTA-transit Installation Secrets

Database Name:
${DB_NAME}

Database User:
${DB_USER}

Crypto Key:
${CRYPTO_KEY}

Generated:
$(date -Is)

NOTE:
Database password stored in:
${DB_CONF}
EOF
    chmod 0600 "$tmp"
    chown root:root "$tmp"
    mv "$tmp" "$SECRETS_FILE"
}

validate_change_me() {
    if grep -q "CHANGE_ME" "$DB_CONF"
    then
        fatal "CHANGE_ME detected in db.conf"
    fi
}

phase_database() {

    log_info "Phase: Database"

    ensure_mariadb_running
    determine_database_install_state
    if [[ "$DB_INSTALL_STATE" == "fresh" ]]
    then
        generate_db_password
        create_database
        create_database_user
        write_db_config
    fi
    import_schema
    migrate_panel_auth
    generate_crypto_key
    write_install_secrets
    validate_db_connectivity
    validate_change_me

    PHASE_STATUS["Database"]="OK"
    log_ok "Database phase completed"
}

# =============================================================================
# ФАЗА 3: Users / Groups / Permissions
# =============================================================================

ensure_www_data_exists() {
    id www-data >/dev/null 2>&1 || fatal "Required user not found: www-data"
}

ensure_vmail_exists() {
    id vmail >/dev/null 2>&1 || fatal "Required user not found: vmail"
}

remove_www_data_from_vmail_group() {
    if ! getent group vmail >/dev/null 2>&1
    then
        return 0
    fi
    local members
    members="$(getent group vmail | cut -d: -f4)"
    if echo ",${members}," | grep -q ",www-data,"
    then
        log_warn "Removing www-data from vmail group"
        gpasswd -d www-data vmail >/dev/null 2>&1 || true
    fi
}

configure_security_groups() {
    ensure_group "$GROUP_LOGS"
    ensure_group "$GROUP_CRYPTO"
    ensure_user_in_group www-data "$GROUP_LOGS"
    ensure_user_in_group www-data "$GROUP_CRYPTO"
    ensure_user_in_group vmail    "$GROUP_CRYPTO"
}

secure_config_directory() {
    install -d -m 0750 -o root -g "$GROUP_CRYPTO" "$CONFIG_DIR"
}

secure_db_config() {
    [[ -f "$DB_CONF" ]] || return 0
    chmod 0640 "$DB_CONF"
    chown root:"$GROUP_CRYPTO" "$DB_CONF"
}

secure_crypto_key() {
    [[ -f "$CRYPTO_KEY" ]] || return 0
    chmod 0640 "$CRYPTO_KEY"
    chown root:"$GROUP_CRYPTO" "$CRYPTO_KEY"
}

secure_log_directory() {
    # setgid: new files inherit mail-proxy-logs (PROMPT-78).
    install -d -m 2750 -o vmail -g "$GROUP_LOGS" "$LOG_DIR"
}

secure_temp_directory() {
    install -d -m 0700 -o vmail -g vmail "$TEMP_DIR"
}

secure_install_root() {
    install -d -m 0750 -o root -g vmail "$INSTALL_ROOT"
}

secure_web_root() {
    if [[ ! -d "$WEB_ROOT" ]]
    then
        return 0
    fi
    chown -R root:root "$WEB_ROOT"
    find "$WEB_ROOT" -type d -exec chmod 0755 {} \;
    find "$WEB_ROOT" -type f -exec chmod 0644 {} \;
}

TMPFILES_SOURCE="./tmpfiles.d-mail-proxy.conf"
TMPFILES_TARGET="/etc/tmpfiles.d/mail-proxy.conf"

install_tmpfiles_config() {
    if [[ ! -f "$TMPFILES_SOURCE" ]]
    then
        log_warn "tmpfiles.d-mail-proxy.conf not found"
        return 0
    fi
    install -m 0644 -o root -g root "$TMPFILES_SOURCE" "$TMPFILES_TARGET"
}

apply_log_permissions() {
    secure_log_directory
    if [[ -f "$TMPFILES_TARGET" ]]
    then
        systemd-tmpfiles --create "$TMPFILES_TARGET"
        return 0
    fi
    ensure_log_file_legacy
}

ensure_log_file_legacy() {
    touch "$DAEMON_LOG"
    chown vmail:"$GROUP_LOGS" "$DAEMON_LOG"
    chmod 0640 "$DAEMON_LOG"
    touch "$WEB_ADMIN_LOG"
    chown vmail:"$GROUP_LOGS" "$WEB_ADMIN_LOG"
    chmod 0660 "$WEB_ADMIN_LOG"
}

ensure_log_file() {
    install_tmpfiles_config
    apply_log_permissions
}

# Issue #249: mail store detection (see scripts/mail-store-detect.sh).
# shellcheck source=scripts/mail-store-detect.sh disable=SC1091
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/mail-store-detect.sh"
# Issue #256: mail-store.conf provisioning and systemd path helpers.
# shellcheck source=scripts/mail-store-config.sh disable=SC1091
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/mail-store-config.sh"
# Issue #255: Preflight mail-store auto-detect / manual prompt / existing conf.
# shellcheck source=scripts/mail-store-preflight.sh disable=SC1091
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/mail-store-preflight.sh"

# Refuse chmod on detected store dir(s) unless owned by Dovecot mail user (#249).
verify_mail_store_ownership_before_harden() {
    local path expected actual mode
    expected="$(detect_dovecot_mail_store_owner)"

    for path in "${DETECTED_MAIL_STORE_DIRS[@]}"
    do
        actual="$(stat -c '%U:%G' "$path")"
        mode="$(stat -c '%a' "$path")"

        if [[ "$actual" == "$expected" ]]
        then
            log_info "Mail store ${path} ownership ${actual} (mode ${mode}) matches Dovecot mail user"
            continue
        fi

        cat >&2 <<EOF

[ERROR] ${path} ownership is ${actual}, but Dovecot mail delivery runs as ${expected}.

Applying chmod o-rwx on a mail store not owned by the mail user can break mailbox
traversal and silently stop mail delivery (see docs/reports/PROMPT-20.1-report.md).

Remediation (operator must fix ownership before re-running installer):
  1. Confirm the mail user:  doveconf -h mail_uid mail_gid
  2. Fix ownership of the detected store directory (${path}) per your iRedMail / host docs
     (this installer does NOT auto-chown an existing mail store).
  3. Re-run:  sudo ./delta-transit-install.sh

EOF
        fatal "Refusing to harden ${path} until ownership is ${expected} (found ${actual})"
    done
}

harden_maildir_permissions() {
    if [[ "${#DETECTED_MAIL_STORE_DIRS[@]}" -eq 0 ]]
    then
        if ! detect_mail_store_directories
        then
            return 1
        fi
    fi

    verify_mail_store_ownership_before_harden

    local path
    for path in "${DETECTED_MAIL_STORE_DIRS[@]}"
    do
        chmod o-rwx "$path"
        log_info "Hardened mail store permissions (chmod o-rwx): ${path}"
    done

    if [[ -d /var/mail ]]
    then
        chmod o-rwx /var/mail
        log_info "Hardened legacy mail spool permissions (chmod o-rwx): /var/mail"
    fi
}

validate_www_data_has_no_maildir_access() {
    local violations=0
    local path

    if [[ "${#DETECTED_MAIL_STORE_DIRS[@]}" -eq 0 ]]
    then
        detect_mail_store_directories || return 1
    fi

    for path in "${DETECTED_MAIL_STORE_DIRS[@]}" "${DETECTED_MAILBOX_HOMES[@]}"
    do
        [[ -n "$path" ]] || continue
        if runuser -u www-data -- test -r "$path" 2>/dev/null
        then
            log_warn "www-data can access: $path"
            violations=1
        fi
    done

    if [[ -d /var/mail ]]
    then
        if runuser -u www-data -- test -r /var/mail 2>/dev/null
        then
            log_warn "www-data can access: /var/mail"
            violations=1
        fi
    fi

    if [[ "$violations" -ne 0 ]]
    then
        fatal "www-data still has Maildir access"
    fi
}

validate_crypto_permissions() {
    [[ -f "$CRYPTO_KEY" ]] || fatal "crypto.key missing"

    local owner
    owner="$(stat -c '%U:%G' "$CRYPTO_KEY")"
    [[ "$owner" == "root:${GROUP_CRYPTO}" ]] || fatal "crypto.key ownership invalid"

    local mode
    mode="$(stat -c '%a' "$CRYPTO_KEY")"
    [[ "$mode" == "640" ]] || fatal "crypto.key permissions invalid"
}

validate_dbconf_permissions() {
    [[ -f "$DB_CONF" ]] || fatal "db.conf missing"

    local owner
    owner="$(stat -c '%U:%G' "$DB_CONF")"
    [[ "$owner" == "root:${GROUP_CRYPTO}" ]] || fatal "db.conf ownership invalid"

    local mode
    mode="$(stat -c '%a' "$DB_CONF")"
    [[ "$mode" == "640" ]] || fatal "db.conf permissions invalid"
}

phase_users_groups() {

    log_info "Phase: Users / Groups"

    ensure_www_data_exists
    ensure_vmail_exists
    remove_www_data_from_vmail_group
    configure_security_groups
    secure_install_root
    secure_config_directory
    secure_db_config
    secure_crypto_key
    secure_log_directory
    secure_temp_directory
    secure_web_root
    ensure_log_file
    harden_maildir_permissions
    write_mail_store_config
    validate_www_data_has_no_maildir_access
    validate_crypto_permissions
    validate_dbconf_permissions

    PHASE_STATUS["UsersGroups"]="OK"
    log_ok "Users / Groups phase completed"
}
# =============================================================================
# ФАЗА 4: Python Runtime / VENV / Daemon
# =============================================================================

DAEMON_TARGET="/usr/local/bin/mail-proxy-daemon.py"
PURGE_SCRIPT_SOURCE="./scripts/purge_mail_passage_journal.py"
PURGE_SCRIPT_TARGET="/usr/local/bin/purge_mail_passage_journal.py"
# Issue #249: verify-install-regression.sh sibling helpers (one list for check + install).
VERIFY_INSTALL_BIN_SOURCES=(
    "./scripts/verify-install-regression.sh"
    "./scripts/mail-store-detect.sh"
    "./scripts/php_fpm_intl_verify.sh"
)
VERIFY_INSTALL_BIN_TARGETS=(
    "/usr/local/bin/verify-install-regression.sh"
    "/usr/local/bin/mail-store-detect.sh"
    "/usr/local/bin/php_fpm_intl_verify.sh"
)

ensure_python_modules() {
    python3 - <<'PY'
import venv, ssl, sqlite3, hashlib, json
print("OK")
PY
}

create_virtual_environment() {
    if [[ -x "${VENV_PATH}/bin/python3" ]]
    then
        log_info "Existing virtual environment detected"
        return 0
    fi
    log_info "Creating virtual environment"
    python3 -m venv "$VENV_PATH"
}

upgrade_pip() {
    local mirror_arg=""
    if [[ -n "$PARAM_PIP_MIRROR" ]]; then
        mirror_arg="-i $PARAM_PIP_MIRROR"
    fi
    "${VENV_PATH}/bin/pip" install $mirror_arg --upgrade pip setuptools wheel || {
        log_warn "Upgrade with mirror failed, trying without mirror"
        "${VENV_PATH}/bin/pip" install --upgrade pip setuptools wheel
    }
}

# Проверка установленных модулей (возвращает 0/1)
verify_required_python_packages() {
    "${VENV_PATH}/bin/python3" - <<'PY' || return 1
import importlib, sys
modules = ["cryptography", "watchdog", "mysql.connector", "requests"]
missing = []
for m in modules:
    try:
        importlib.import_module(m)
    except ImportError:
        missing.append(m)
if missing:
    print("Missing modules:", ", ".join(missing), file=sys.stderr)
    sys.exit(1)
else:
    print("OK")
PY
}

install_python_dependencies() {
    [[ -f ./requirements.txt ]] || fatal "requirements.txt not found"
    log_info "Installing Python dependencies"

    local retry=1
    while [[ $retry -eq 1 ]]; do
        local mirror_arg=""
        if [[ -n "$PARAM_PIP_MIRROR" ]]; then
            mirror_arg="-i $PARAM_PIP_MIRROR"
        fi

        if "${VENV_PATH}/bin/pip" install $mirror_arg -r ./requirements.txt; then
            retry=0  # успех
        else
            # Ошибка. Предложим варианты
            echo ""
            log_error "Не удалось установить зависимости с текущим зеркалом${PARAM_PIP_MIRROR:+ ($PARAM_PIP_MIRROR)}"
            echo "Что вы хотите сделать?"
            echo "  1) Ввести другое зеркало и повторить попытку"
            echo "  2) Установить пакеты вручную (предполагается, что вы уже установили их)"
            echo "  3) Прервать установку"
            read -rp "Выберите вариант (1/2/3): " choice
            case $choice in
                1)
                    ask_pip_mirror
                    retry=1
                    ;;
                2)
                    log_info "Пользователь выбрал ручную установку. Проверяем наличие пакетов..."
                    if verify_required_python_packages; then
                        log_ok "Пакеты установлены корректно."
                        retry=0
                    else
                        log_error "Не удалось импортировать необходимые модули. Попробуйте установить их вручную или выберите другой вариант."
                        retry=1
                    fi
                    ;;
                3)
                    fatal "Установка прервана пользователем."
                    ;;
                *)
                    log_error "Неверный выбор, повторите."
                    retry=1
                    ;;
            esac
        fi
    done
}

install_daemon_binary() {
    local tmp dest_dir mod
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cp ./mail-proxy-daemon.py "$tmp"
    chmod 0755 "$tmp"
    chown root:root "$tmp"
    mv "$tmp" "$DAEMON_TARGET"

    dest_dir="$(dirname "$DAEMON_TARGET")"
    for mod in "${DAEMON_RUNTIME_MODULES[@]}"
    do
        tmp="$(mktemp)"
        register_tmpfile "$tmp"
        cp "$mod" "$tmp"
        chmod 0644 "$tmp"
        chown root:root "$tmp"
        mv "$tmp" "${dest_dir}/$(basename "$mod")"
    done
}

install_journal_purge_script() {
    [[ -f "$PURGE_SCRIPT_SOURCE" ]] || fatal "purge_mail_passage_journal.py not found"
    local tmp
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cp "$PURGE_SCRIPT_SOURCE" "$tmp"
    chmod 0755 "$tmp"
    chown root:root "$tmp"
    mv "$tmp" "$PURGE_SCRIPT_TARGET"
}

install_verify_regression_scripts() {
    local i src dest
    if [[ "${#VERIFY_INSTALL_BIN_SOURCES[@]}" -ne "${#VERIFY_INSTALL_BIN_TARGETS[@]}" ]]; then
        fatal "internal: VERIFY_INSTALL_BIN_SOURCES/TARGETS length mismatch"
    fi
    for i in "${!VERIFY_INSTALL_BIN_SOURCES[@]}"
    do
        src="${VERIFY_INSTALL_BIN_SOURCES[$i]}"
        dest="${VERIFY_INSTALL_BIN_TARGETS[$i]}"
        [[ -f "$src" ]] || fatal "Missing regression helper: ${src}"
        install -m 0755 -T "$src" "$dest"
    done
    log_ok "Installed verify regression helpers: ${VERIFY_INSTALL_BIN_TARGETS[*]}"
}

verify_daemon_syntax() {
    local dest_dir mod
    dest_dir="$(dirname "$DAEMON_TARGET")"
    "${VENV_PATH}/bin/python3" -m py_compile "$DAEMON_TARGET"
    "${VENV_PATH}/bin/python3" -m py_compile "$PURGE_SCRIPT_TARGET"
    for mod in "${DAEMON_RUNTIME_MODULES[@]}"
    do
        "${VENV_PATH}/bin/python3" -m py_compile "${dest_dir}/$(basename "$mod")"
    done
}

create_runtime_directories() {
    install -d -m 0750 -o root  -g vmail "$INSTALL_ROOT"
    install -d -m 0755 -o root  -g root  "$(dirname "$DAEMON_TARGET")"
    install -d -m 0700 -o vmail -g vmail "$TEMP_DIR"
}

verify_temp_dir_security() {
    local owner mode
    owner="$(stat -c '%U:%G' "$TEMP_DIR")"
    [[ "$owner" == "vmail:vmail" ]] || fatal "TEMP_DIR ownership invalid"
    mode="$(stat -c '%a' "$TEMP_DIR")"
    [[ "$mode" == "700" ]] || fatal "TEMP_DIR permissions invalid"
}

verify_crypto_access() {
    runuser -u www-data -- test -r "$CRYPTO_KEY" || fatal "www-data cannot read crypto.key"
    runuser -u vmail    -- test -r "$CRYPTO_KEY" || fatal "vmail cannot read crypto.key"
}

verify_dbconf_access() {
    runuser -u www-data -- test -r "$DB_CONF" || fatal "www-data cannot read db.conf"
    runuser -u vmail    -- test -r "$DB_CONF" || fatal "vmail cannot read db.conf"
}

write_runtime_info() {
    local file="${CONFIG_DIR}/runtime.info"
    local tmp
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cat > "$tmp" <<EOF
DELTA-transit Runtime

Version=${SCRIPT_VERSION}

Python=$("${VENV_PATH}/bin/python3" --version)

Installed=$(date -Is)

Venv=${VENV_PATH}

Daemon=${DAEMON_TARGET}
EOF
    chmod 0644 "$tmp"
    chown root:root "$tmp"
    mv "$tmp" "$file"
}

phase_python() {

    log_info "Phase: Python"

    ensure_python_modules
    create_runtime_directories
    create_virtual_environment
    upgrade_pip
    install_python_dependencies
    verify_required_python_packages || fatal "Не удалось проверить установленные пакеты."
    install_daemon_binary
    install_journal_purge_script
    install_verify_regression_scripts
    verify_daemon_syntax
    verify_temp_dir_security
    verify_crypto_access
    verify_dbconf_access
    write_runtime_info

    PHASE_STATUS["Python"]="OK"
    log_ok "Python phase completed"
}

# =============================================================================
# ФАЗА 5: Web Panel
# =============================================================================

WEB_FILES=(
    index.php
    config.php
    monitor.php
    includes/helpers.php
    includes/Cryptor.php
    includes/auth.php
    includes/panel_migration.php
    includes/panel_auth_ui.php
    includes/oauth2.php
    includes/providers_ui.php
    includes/maildir_resolver.php
)

validate_web_distribution() {
    local file
    for file in "${WEB_FILES[@]}"
    do
        if [[ ! -f "./web/${file}" ]]
        then
            fatal "Missing web component: web/${file}"
        fi
    done
}

create_web_root() {
    install -d -m 0755 -o root -g root "$WEB_ROOT"
}

deploy_web_files() {
    log_info "Deploying web panel"
    rsync -a --delete ./web/ "${WEB_ROOT}/"
}

validate_public_url() {
    [[ -n "$PARAM_APP_URL" ]]                          || fatal "APP_BASE_URL not configured"
    [[ "$PARAM_APP_URL" != "https://mail-proxy.local" ]] || fatal "Placeholder URL forbidden"
    [[ "$PARAM_APP_URL" =~ ^https://  ]]               || fatal "APP_BASE_URL must use HTTPS"
}

update_php_web_config() {
    local config_file="${WEB_ROOT}/config.php"
    [[ -f "$config_file" ]] || return 0

    local tmp
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cp "$config_file" "$tmp"

    python3 - "$tmp" "$PARAM_APP_URL" <<'PY'
import re
import sys

path = sys.argv[1]
url  = sys.argv[2]

url = url.replace("\\", "\\\\")

with open(path, "r", encoding="utf-8") as f:
    content = f.read()

pattern = (
    r"(define\(\s*['\"]APP_BASE_URL['\"]\s*,\s*['\"])"
    r"([^'\"]*)"
    r"(['\"]\s*\);)"
)

def repl(match):
    return match.group(1) + url + match.group(3)

new_content = re.sub(pattern, repl, content)

with open(path, "w", encoding="utf-8") as f:
    f.write(new_content)
PY

    chmod 0644 "$tmp"
    chown root:root "$tmp"
    mv "$tmp" "$config_file"
}

verify_app_base_url_written() {
    local config_file="${WEB_ROOT}/config.php"
    [[ -f "$config_file" ]] || return 0
    grep -F "$PARAM_APP_URL" "$config_file" >/dev/null \
        || fatal "APP_BASE_URL not written"
}

scan_for_placeholder_urls() {
    local config_file="${WEB_ROOT}/config.php"
    [[ -f "$config_file" ]] || return 0

    if grep -E "define\([[:space:]]*['\"]APP_BASE_URL['\"][[:space:]]*,[[:space:]]*['\"]https://mail-proxy\.local['\"]" "$config_file" >/dev/null 2>&1
    then
        fatal "Placeholder URL still present"
    fi
}

verify_php_syntax() {
    if ! command -v php >/dev/null 2>&1
    then
        log_warn "PHP CLI not installed"
        return 0
    fi
    local file
    while IFS= read -r file
    do
        php -l "$file" >/dev/null || fatal "PHP syntax error: $file"
    done < <(find "$WEB_ROOT" -type f -name "*.php")
}

secure_web_permissions() {
    chown -R root:root "$WEB_ROOT"
    find "$WEB_ROOT" -type d -exec chmod 0755 {} \;
    find "$WEB_ROOT" -type f -exec chmod 0644 {} \;
}

create_web_health_marker() {
    local marker="${WEB_ROOT}/.delta-transit-installed"
    cat > "$marker" <<EOF
installed=$(date -Is)
version=${SCRIPT_VERSION}
url=${PARAM_APP_URL}
EOF
    chmod 0644 "$marker"
    chown root:root "$marker"
}

phase_web() {

    log_info "Phase: Web"

    validate_public_url
    validate_web_distribution
    create_web_root
    deploy_web_files
    provision_vmail_lookup_config
    update_php_web_config
    verify_app_base_url_written
    verify_php_syntax
    secure_web_permissions
    create_web_health_marker

    PHASE_STATUS["Web"]="OK"
    log_ok "Web phase completed"
}

# =============================================================================
# ФАЗА 6: Postfix
# =============================================================================

POSTFIX_MESSAGE_LIMIT="209715200"
POSTFIX_MAILBOX_LIMIT="314572800"

ensure_postfix_installed() {
    command -v postconf >/dev/null 2>&1 || fatal "Postfix not installed"
}

set_postfix_parameter() {
    postconf -e "${1} = ${2}"
}

configure_postfix_limits() {
    log_info "Configuring Postfix limits"
    set_postfix_parameter message_size_limit   "$POSTFIX_MESSAGE_LIMIT"
    set_postfix_parameter mailbox_size_limit   "$POSTFIX_MAILBOX_LIMIT"
    set_postfix_parameter virtual_mailbox_limit "$POSTFIX_MAILBOX_LIMIT"
}

configure_postfix_tls_defaults() {
    set_postfix_parameter smtp_tls_security_level  may
    set_postfix_parameter smtpd_tls_security_level may
}

validate_postfix_configuration() {
    postfix check || fatal "Postfix configuration validation failed"
}

reload_postfix() {
    if systemctl is-active --quiet postfix
    then systemctl reload postfix
    else systemctl start  postfix
    fi
}

verify_postfix_value() {
    local key="$1" expected="$2" actual
    actual="$(postconf -h "$key")"
    [[ "$actual" == "$expected" ]] || fatal "Postfix parameter mismatch: $key"
}

verify_postfix_limits() {
    verify_postfix_value message_size_limit    "$POSTFIX_MESSAGE_LIMIT"
    verify_postfix_value mailbox_size_limit    "$POSTFIX_MAILBOX_LIMIT"
    verify_postfix_value virtual_mailbox_limit "$POSTFIX_MAILBOX_LIMIT"
}

phase_postfix() {

    log_info "Phase: Postfix"

    ensure_postfix_installed
    configure_postfix_limits
    configure_postfix_tls_defaults
    validate_postfix_configuration
    reload_postfix
    verify_postfix_limits

    PHASE_STATUS["Postfix"]="OK"
    log_ok "Postfix phase completed"
}

# =============================================================================
# ФАЗА 7: Dovecot
# =============================================================================

DOVECOT_MAIN_CONF="/etc/dovecot/dovecot.conf"
DOVECOT_MAIL_CONF="/etc/dovecot/conf.d/10-mail.conf"
DOVECOT_IMAP_CONF="/etc/dovecot/conf.d/20-imap.conf"

ensure_dovecot_installed() {
    command -v doveconf >/dev/null 2>&1 || fatal "Dovecot not installed"
}

ensure_dovecot_parameter() {
    local file="$1" key="$2" value="$3"
    [[ -f "$file" ]] || return 0
    if grep -Eq "^[[:space:]#]*${key}[[:space:]]*=" "$file"
    then
        sed -ri "s|^[[:space:]#]*${key}[[:space:]]*=.*|${key} = ${value}|g" "$file"
    else
        printf "\n%s = %s\n" "$key" "$value" >> "$file"
    fi
}

ensure_dovecot_protocol_parameter() {
    local file="$1" protocol="$2" key="$3" value="$4"
    [[ -f "$file" ]] || return 0
    grep -Eq "^[[:space:]]*protocol[[:space:]]+${protocol}[[:space:]]*\{" "$file" || return 0

    awk -v proto="$protocol" -v key="$key" -v val="$value" '
        BEGIN { in_block = 0; depth = 0 }
        {
            if (in_block == 0 && $0 ~ "^[[:space:]]*protocol[[:space:]]+" proto "[[:space:]]*\\{") {
                in_block = 1
                depth = 1
                print
                next
            }
            if (in_block == 1) {
                if ($0 ~ "^[[:space:]#]*" key "[[:space:]]*=") {
                    sub("^[[:space:]#]*" key "[[:space:]]*=.*", "    " key " = " val)
                    print
                    next
                }
                if ($0 ~ /\{/) depth++
                if ($0 ~ /\}/) {
                    depth--
                    if (depth == 0) in_block = 0
                }
            }
            print
        }
    ' "$file" > "${file}.tmp.$$" && mv "${file}.tmp.$$" "$file"
}

configure_dovecot_limits() {
    ensure_dovecot_parameter "$DOVECOT_MAIL_CONF" mail_max_userip_connections 50
    ensure_dovecot_parameter "$DOVECOT_IMAP_CONF" imap_max_line_length        262144

    ensure_dovecot_protocol_parameter "$DOVECOT_MAIN_CONF" imap mail_max_userip_connections 50
    ensure_dovecot_protocol_parameter "$DOVECOT_MAIN_CONF" pop3 mail_max_userip_connections 50

    ensure_dovecot_parameter "$DOVECOT_MAIN_CONF" imap_max_line_length 262144
}

validate_dovecot_configuration() {
    doveconf >/dev/null || fatal "Dovecot configuration validation failed"
}

reload_dovecot() {
    if systemctl is-active --quiet dovecot
    then
        if systemctl reload dovecot >/dev/null 2>&1
        then
            return 0
        fi
        systemctl restart dovecot
    else
        systemctl start dovecot
    fi
}

verify_dovecot_setting() {
    local key="$1" expected="$2"
    doveconf "$key" | grep -F "$expected" >/dev/null \
        || fatal "Dovecot setting mismatch: $key"
}

verify_dovecot_protocol_setting() {
    local protocol="$1" key="$2" expected="$3"
    doveconf -f "protocol=${protocol}" "$key" | grep -F "$expected" >/dev/null \
        || fatal "Dovecot setting mismatch: $key (protocol $protocol)"
}

verify_dovecot_limits() {
    verify_dovecot_protocol_setting imap mail_max_userip_connections 50
    verify_dovecot_protocol_setting pop3 mail_max_userip_connections 50
    verify_dovecot_setting imap_max_line_length "256 k"
}

phase_dovecot() {

    log_info "Phase: Dovecot"

    ensure_dovecot_installed
    configure_dovecot_limits
    validate_dovecot_configuration
    reload_dovecot
    verify_dovecot_limits

    PHASE_STATUS["Dovecot"]="OK"
    log_ok "Dovecot phase completed"
}

# =============================================================================
# ФАЗА 8: PHP
# =============================================================================

NGINX_BODY_LIMIT="2M"
PHP_UPLOAD_LIMIT="2M"
PHP_POST_LIMIT="2M"
PHP_MEMORY_LIMIT="256M"
PHP_MAX_EXECUTION_TIME="60"
PHP_MAX_INPUT_TIME="60"
PHP_FPM_MIN_VERSION="8.1"
PHP_FPM_MAX_CHILDREN="${PHP_FPM_MAX_CHILDREN:-10}"
PHP_FPM_VERSION=""
PHP_FPM_POOL_CONF=""
PHP_FPM_SERVICE=""

find_php_ini_files() {
    find /etc/php -type f -name php.ini 2>/dev/null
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
            PHP_FPM_POOL_CONF="/etc/php/${PHP_FPM_VERSION}/fpm/pool.d/www.conf"
        else
            log_error "PHP-FPM systemd unit not found for version ${PHP_FPM_VERSION}"
            return 1
        fi
    fi

    log_info "Detected PHP-FPM ${PHP_FPM_VERSION} (service=${PHP_FPM_SERVICE})"
    return 0
}

set_php_pool_parameter() {
    local file="$1" key="$2" value="$3"
    if grep -Eq "^[[:space:]]*;?[[:space:]]*${key}[[:space:]]*=" "$file"
    then
        sed -ri "s|^[[:space:]]*;?[[:space:]]*${key}[[:space:]]*=.*|${key} = ${value}|g" "$file"
    else
        printf "\n%s = %s\n" "$key" "$value" >> "$file"
    fi
}

configure_php_fpm_pool() {
    [[ -f "$PHP_FPM_POOL_CONF" ]] || fatal "PHP-FPM pool config not found: ${PHP_FPM_POOL_CONF}"
    set_php_pool_parameter "$PHP_FPM_POOL_CONF" pm.max_children "$PHP_FPM_MAX_CHILDREN"
    log_info "PHP-FPM pool: pm.max_children=${PHP_FPM_MAX_CHILDREN} (override: PHP_FPM_MAX_CHILDREN)"
}

set_php_parameter() {
    local file="$1" key="$2" value="$3"
    if grep -Eq "^[[:space:]]*${key}[[:space:]]*=" "$file"
    then
        sed -ri "s|^[[:space:]]*${key}[[:space:]]*=.*|${key} = ${value}|g" "$file"
    else
        printf "\n%s = %s\n" "$key" "$value" >> "$file"
    fi
}

configure_php_ini() {
    local file="$1"
    set_php_parameter "$file" upload_max_filesize  "$PHP_UPLOAD_LIMIT"
    set_php_parameter "$file" post_max_size        "$PHP_POST_LIMIT"
    set_php_parameter "$file" memory_limit         "$PHP_MEMORY_LIMIT"
    set_php_parameter "$file" max_execution_time   "$PHP_MAX_EXECUTION_TIME"
    set_php_parameter "$file" max_input_time       "$PHP_MAX_INPUT_TIME"
}

configure_all_php_ini() {
    local file
    while IFS= read -r file
    do
        configure_php_ini "$file"
    done < <(find_php_ini_files)
}

restart_php_fpm() {
    detect_php_fpm_environment || fatal "PHP-FPM not detected"
    systemctl restart "$PHP_FPM_SERVICE"
}

validate_php_intl_extensions() {
    # shellcheck source=scripts/php_fpm_intl_verify.sh disable=SC1091
    . "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/php_fpm_intl_verify.sh"

    if ! command -v php >/dev/null 2>&1
    then
        fatal "PHP CLI missing — install php-cli and php-intl before continuing"
    fi

    local mods=""
    mods="$(php -m 2>/dev/null || true)"
    if ! grep -qx intl <<<"$mods"
    then
        fatal "PHP CLI intl extension missing — install package php-intl (Normalizer required for panel login throttle)"
    fi

    if ! php_fpm_intl_detect_panel_environment
    then
        fatal "PHP-FPM panel pool not detected — cannot verify php-intl for FPM SAPI"
    fi

    if ! php_fpm_intl_wait_panel_ready
    then
        fatal "PHP-FPM panel pool not ready within ${PHP_FPM_INTL_READY_MAX_WAIT}s (systemd ${PHP_FPM_SERVICE} or pool socket — retry after php-fpm finishes starting)"
    fi

    if ! php_fpm_intl_fpm_sapi_has_intl
    then
        fatal "PHP FPM SAPI intl extension missing — install php-intl for PHP-FPM ${PHP_FPM_VERSION} (panel pool FPM php.ini at ${PHP_FPM_INI}, not CLI php -m)"
    fi
}

verify_php_limit() {
    local file="$1" key="$2" expected="$3"
    grep -Eq "^[[:space:]]*${key}[[:space:]]*=[[:space:]]*${expected}" "$file" \
        || fatal "PHP setting mismatch: ${key}"
}

verify_php_configuration() {
    validate_php_intl_extensions

    local file
    while IFS= read -r file
    do
        verify_php_limit "$file" upload_max_filesize "$PHP_UPLOAD_LIMIT"
        verify_php_limit "$file" post_max_size       "$PHP_POST_LIMIT"
    done < <(find_php_ini_files)

    [[ -f "$PHP_FPM_POOL_CONF" ]] || fatal "PHP-FPM pool config not found: ${PHP_FPM_POOL_CONF}"
    grep -Eq "^[[:space:]]*;?[[:space:]]*pm\\.max_children[[:space:]]*=[[:space:]]*${PHP_FPM_MAX_CHILDREN}" \
        "$PHP_FPM_POOL_CONF" \
        || fatal "PHP-FPM pm.max_children mismatch"
}

phase_php() {

    log_info "Phase: PHP"

    if ! command -v php >/dev/null 2>&1
    then
        log_warn "PHP not installed"
        PHASE_STATUS["PHP"]="SKIPPED"
        return 0
    fi

    detect_php_fpm_environment || fatal "PHP-FPM not detected"

    configure_all_php_ini
    configure_php_fpm_pool
    restart_php_fpm
    verify_php_configuration

    PHASE_STATUS["PHP"]="OK"
    log_ok "PHP phase completed"
}

# -----------------------------------------------------------------------------
# Проверка инфраструктуры Nginx
# -----------------------------------------------------------------------------

verify_nginx_directories() {

    local dirs=(
        /etc/nginx
        /etc/nginx/conf.d
        /etc/nginx/sites-available
        /etc/nginx/sites-enabled
    )

    local d

    for d in "${dirs[@]}"
    do
        [[ -d "$d" ]] || fatal "Nginx directory missing: $d"
        [[ -r "$d" ]] || fatal "Nginx directory not readable: $d"
        [[ -w "$d" ]] || fatal "Nginx directory not writable: $d"
    done
}

verify_nginx_binary() {

    command -v nginx >/dev/null 2>&1 \
        || fatal "nginx binary not found"

    nginx -v >/dev/null 2>&1 \
        || fatal "nginx executable validation failed"
}

# -----------------------------------------------------------------------------
# Извлечение FQDN из PARAM_APP_URL
# -----------------------------------------------------------------------------

extract_app_hostname() {

    NGINX_SERVER_NAME="$(
        printf '%s\n' "$PARAM_APP_URL" \
            | sed -E 's#^https://##' \
            | sed -E 's#/.*$##'
    )"

    [[ -n "$NGINX_SERVER_NAME" ]] \
        || fatal "Unable to extract hostname from PARAM_APP_URL"
}

# APP_BASE_URL from deployed config.php (validation-only / re-run when PARAM_APP_URL unset).
read_app_base_url_from_config() {
    local config_file="${WEB_ROOT}/config.php"

    [[ -f "$config_file" ]] \
        || fatal "config.php missing — cannot resolve APP_BASE_URL for validation"

    python3 - "$config_file" <<'PY'
import re
import sys

path = sys.argv[1]
with open(path, encoding="utf-8") as f:
    content = f.read()

match = re.search(
    r"define\(\s*['\"]APP_BASE_URL['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\);",
    content,
)
if not match:
    raise SystemExit("APP_BASE_URL not found in config.php")

print(match.group(1))
PY
}

# Interactive install sets PARAM_APP_URL in Preflight; validation-only reads config.php.
resolve_param_app_url() {
    if [[ -n "${PARAM_APP_URL}" ]]
    then
        printf '%s\n' "${PARAM_APP_URL}"
        return 0
    fi
    read_app_base_url_from_config
}

# DELTA_VALIDATION_ONLY=1 skips Nginx phase — hydrate hostname from existing config.
ensure_validation_app_hostname() {
    if [[ -n "${NGINX_SERVER_NAME}" ]]
    then
        return 0
    fi

    PARAM_APP_URL="$(resolve_param_app_url)"
    extract_app_hostname
    log_info "Resolved panel hostname for validation: ${NGINX_SERVER_NAME} (from APP URL)"
}

# DELTA_VALIDATION_ONLY=1 skips Nginx phase — read fastcgi_pass from deployed vhost.
detect_php_fpm_socket_from_vhost() {
    local line pass

    [[ -f "$NGINX_SITE_AVAILABLE" ]] || return 1

    line="$(grep -E '^\s*fastcgi_pass\s+' "$NGINX_SITE_AVAILABLE" | head -1)" || return 1
    pass="$(printf '%s\n' "$line" | sed -E 's/^\s*fastcgi_pass\s+([^;]+);.*$/\1/' | tr -d '[:space:]')"
    [[ -n "$pass" ]] || return 1

    if [[ "$pass" =~ ^unix:(.+)$ ]]
    then
        PHP_FPM_SOCKET_DETECTED="${BASH_REMATCH[1]}"
    else
        PHP_FPM_SOCKET_DETECTED="$pass"
    fi
}

ensure_php_fpm_socket_detected() {
    if [[ -n "${PHP_FPM_SOCKET_DETECTED}" ]]
    then
        return 0
    fi

    detect_php_fpm_socket_from_vhost \
        || fatal "Validation failed: cannot detect PHP-FPM socket from nginx vhost"

    log_info "PHP-FPM endpoint resolved from nginx vhost: ${PHP_FPM_SOCKET_DETECTED}"
}

# -----------------------------------------------------------------------------
# Проверка конфликта с iRedMail/Postfix
# -----------------------------------------------------------------------------

check_iredmail_hostname_conflict() {

    local postfix_hostname=""

    postfix_hostname="$(
        postconf -h myhostname 2>/dev/null || true
    )"

    if [[ -n "$postfix_hostname" ]]
    then
        if [[ "$postfix_hostname" == "$NGINX_SERVER_NAME" ]]
        then
            fatal "Conflict detected: mail-proxy hostname equals Postfix hostname (${postfix_hostname})"
        fi
    fi
}

# -----------------------------------------------------------------------------
# Проверка конфликта server_name
# -----------------------------------------------------------------------------

check_nginx_server_name_conflict() {

    local conflicts=""
    local scan_rc=0
    local own_realpath
    own_realpath="$(realpath "${NGINX_SITE_AVAILABLE}" 2>/dev/null || echo "")"

    # Under set -o pipefail, grep exit 1 ("no matches") would abort the
    # installer. Capture it: 0 = matches, 1 = none, >1 = real scan failure.
    conflicts="$(
        grep -Rnw \
            /etc/nginx/sites-available \
            /etc/nginx/sites-enabled \
            -e "server_name[[:space:]].*${NGINX_SERVER_NAME}" \
            2>/dev/null \
        | while IFS=: read -r file line rest; do
            if [[ "$file" == *.bak_* ]]; then
                continue
            fi
            if [[ -n "$own_realpath" ]] \
                && [[ "$(realpath "$file" 2>/dev/null || echo "")" == "$own_realpath" ]]
            then
                continue
            fi
            echo "$file:$line:$rest"
          done
    )" || scan_rc=$?

    if [[ "$scan_rc" -gt 1 ]]; then
        fatal "Failed to scan nginx configs for server_name conflicts (exit ${scan_rc})"
    fi

    if [[ -n "$conflicts" ]]
    then
        echo
        echo "$conflicts"
        echo

        fatal "Nginx server_name conflict detected: ${NGINX_SERVER_NAME}"
    fi

    NGINX_CONFLICTS="none"
}

# -----------------------------------------------------------------------------
# Автоопределение PHP-FPM сокета (улучшено для TCP)
# -----------------------------------------------------------------------------

detect_php_fpm_socket() {

    # 1. Попытка найти UNIX-сокет в стандартных местах
    local found_socket=""
    found_socket="$(find /run/php /var/run/php /etc/php -maxdepth 2 -type s -name "php*-fpm.sock" 2>/dev/null | head -n1)"
    if [[ -n "$found_socket" ]]; then
        PHP_FPM_SOCKET_DETECTED="$found_socket"
        log_info "PHP-FPM UNIX socket detected: $PHP_FPM_SOCKET_DETECTED"
        return 0
    fi

    # 2. Попытка найти TCP-сокет через конфигурацию www.conf
    local www_conf
    www_conf="$(find /etc/php -name www.conf 2>/dev/null | head -n1)"
    if [[ -n "$www_conf" ]]; then
        local listen_value=""
        # Under set -o pipefail, grep exit 1 (no listen= line) would abort;
        # empty listen_value is already handled below.
        listen_value="$(grep -E '^listen\s*=' "$www_conf" | head -n1 | sed -E 's/^listen\s*=\s*//' | tr -d ' ')" || true
        if [[ -n "$listen_value" ]]; then
            if [[ "$listen_value" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+:[0-9]+$ ]] || [[ "$listen_value" =~ ^[0-9]+$ ]]; then
                # Это TCP-адрес или порт
                if [[ "$listen_value" =~ ^[0-9]+$ ]]; then
                    # только порт — предполагаем localhost
                    listen_value="127.0.0.1:${listen_value}"
                fi
                PHP_FPM_SOCKET_DETECTED="$listen_value"
                log_info "PHP-FPM TCP endpoint detected: $PHP_FPM_SOCKET_DETECTED (from $www_conf)"
                return 0
            elif [[ "$listen_value" =~ ^/ ]] || [[ "$listen_value" =~ ^unix: ]]; then
                # Это UNIX-сокет (но мы его уже искали, но возможно другой путь)
                PHP_FPM_SOCKET_DETECTED="${listen_value#unix:}"
                log_info "PHP-FPM UNIX socket detected: $PHP_FPM_SOCKET_DETECTED (from $www_conf)"
                return 0
            fi
        fi
    fi

    # 3. Если ничего не нашли — запрашиваем вручную
    log_warn "PHP-FPM socket not found automatically."
    echo "Укажите путь к UNIX-сокету (например, /run/php/php8.3-fpm.sock) или TCP-адрес (например, 127.0.0.1:9999)"
    echo "Если вы не знаете, оставьте пустым и мы попробуем продолжить без веб-панели."
    read -rp "Путь к сокету или TCP-адрес: " user_input

    if [[ -n "$user_input" ]]; then
        # Проверяем, является ли введённое сокетом
        if [[ -S "$user_input" ]]; then
            PHP_FPM_SOCKET_DETECTED="$user_input"
            log_info "Using user-provided UNIX socket: $PHP_FPM_SOCKET_DETECTED"
            return 0
        elif [[ "$user_input" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+:[0-9]+$ ]] || [[ "$user_input" =~ ^[0-9]+$ ]]; then
            # TCP-адрес или порт
            if [[ "$user_input" =~ ^[0-9]+$ ]]; then
                user_input="127.0.0.1:${user_input}"
            fi
            PHP_FPM_SOCKET_DETECTED="$user_input"
            log_info "Using user-provided TCP endpoint: $PHP_FPM_SOCKET_DETECTED"
            return 0
        else
            fatal "Provided input is neither a valid socket nor TCP address: $user_input"
        fi
    else
        fatal "PHP-FPM socket is required for web panel. Please install PHP-FPM and ensure it's running."
    fi
}

# -----------------------------------------------------------------------------
# TLS certificate (self-signed / existing paths / certbot) — PROMPT-31
# -----------------------------------------------------------------------------

# True if $1 looks like a publicly routable IPv4 (not RFC1918 / loopback / link-local).
is_public_ipv4() {
    local ip="$1"
    [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
    [[ "$ip" =~ ^127\. ]] && return 1
    [[ "$ip" =~ ^10\. ]] && return 1
    [[ "$ip" =~ ^192\.168\. ]] && return 1
    [[ "$ip" =~ ^169\.254\. ]] && return 1
    [[ "$ip" =~ ^172\.(1[6-9]|2[0-9]|3[0-1])\. ]] && return 1
    return 0
}

# Heuristic: NGINX_SERVER_NAME has at least one A record that is a public IPv4.
# No DNS-challenge tunneling or other network workarounds.
hostname_resolves_publicly() {
    local host="$1"
    local ip=""

    [[ -n "$host" ]] || return 1

    if command -v getent >/dev/null 2>&1
    then
        ip="$(getent ahostsv4 "$host" 2>/dev/null | awk '{print $1; exit}')"
    fi

    if [[ -z "$ip" ]] && command -v dig >/dev/null 2>&1
    then
        ip="$(dig +short A "$host" 2>/dev/null | awk '/^[0-9]+\./ {print; exit}')"
    fi

    if [[ -z "$ip" ]]
    then
        ip="$(
            python3 - "$host" <<'PY' 2>/dev/null || true
import socket, sys
host = sys.argv[1]
try:
    for info in socket.getaddrinfo(host, None, socket.AF_INET):
        print(info[4][0])
        break
except OSError:
    pass
PY
        )"
    fi

    [[ -n "$ip" ]] || return 1
    is_public_ipv4 "$ip"
}

ask_existing_certificate_paths() {
    local cert_path key_path
    while true
    do
        read -rp "TLS certificate file path (fullchain/PEM): " cert_path
        read -rp "TLS private key file path: " key_path
        cert_path="${cert_path#"${cert_path%%[![:space:]]*}"}"
        cert_path="${cert_path%"${cert_path##*[![:space:]]}"}"
        key_path="${key_path#"${key_path%%[![:space:]]*}"}"
        key_path="${key_path%"${key_path##*[![:space:]]}"}"
        if [[ -z "$cert_path" || -z "$key_path" ]]
        then
            log_warn "Both certificate and key paths are required"
            continue
        fi
        if [[ ! -f "$cert_path" || ! -r "$cert_path" ]]
        then
            log_warn "Certificate not found or not readable: ${cert_path}"
            continue
        fi
        if [[ ! -f "$key_path" || ! -r "$key_path" ]]
        then
            log_warn "Private key not found or not readable: ${key_path}"
            continue
        fi
        NGINX_SSL_CERT="$cert_path"
        NGINX_SSL_KEY="$key_path"
        SSL_MODE="existing"
        log_info "Using existing certificate: ${NGINX_SSL_CERT}"
        return 0
    done
}

# Ensure certbot is on PATH; offer apt install if missing (not assumed on Epic A baseline).
ensure_certbot_available() {
    if command -v certbot >/dev/null 2>&1
    then
        log_info "certbot already installed: $(command -v certbot)"
        return 0
    fi

    log_warn "certbot is not installed"
    local yn=""
    read -rp "Install certbot via apt now? [Y/n]: " yn
    yn="${yn:-Y}"
    if [[ ! "$yn" =~ ^[Yy]$ ]]
    then
        return 1
    fi

    ensure_package certbot
    if command -v certbot >/dev/null 2>&1
    then
        log_ok "certbot installed"
        return 0
    fi
    log_warn "certbot still not available after apt install"
    return 1
}

run_certbot_for_panel_hostname() {
    local live_dir="/etc/letsencrypt/live/${NGINX_SERVER_NAME}"
    local fullchain="${live_dir}/fullchain.pem"
    local privkey="${live_dir}/privkey.pem"

    if [[ -f "$fullchain" && -f "$privkey" ]]
    then
        log_info "Reusing existing Let's Encrypt material under ${live_dir}"
        NGINX_SSL_CERT="$fullchain"
        NGINX_SSL_KEY="$privkey"
        SSL_MODE="certbot"
        return 0
    fi

    local le_email=""
    local -a email_args=()
    read -rp "Let's Encrypt registration email (Enter to register without email): " le_email
    le_email="${le_email#"${le_email%%[![:space:]]*}"}"
    le_email="${le_email%"${le_email##*[![:space:]]}"}"
    if [[ -n "$le_email" ]]
    then
        email_args=(--email "$le_email")
    else
        email_args=(--register-unsafely-without-email)
    fi

    # Standalone HTTP-01: does not require changing the panel allow-list.
    # Briefly stop nginx if it holds :80 (typical on iRedMail hosts).
    local nginx_was_active=0
    if systemctl is-active --quiet nginx 2>/dev/null
    then
        nginx_was_active=1
        log_info "Temporarily stopping nginx for certbot standalone HTTP-01"
        systemctl stop nginx
    fi

    local ec=0
    set +e
    certbot certonly \
        --standalone \
        --preferred-challenges http \
        -d "$NGINX_SERVER_NAME" \
        --non-interactive \
        --agree-tos \
        "${email_args[@]}"
    ec=$?
    set -e

    if [[ "$nginx_was_active" -eq 1 ]]
    then
        log_info "Restarting nginx after certbot"
        systemctl start nginx || log_warn "nginx start failed after certbot; will retry later in Nginx phase"
    fi

    if [[ "$ec" -ne 0 || ! -f "$fullchain" || ! -f "$privkey" ]]
    then
        log_warn "certbot did not produce certificates for ${NGINX_SERVER_NAME} (exit=${ec})"
        return 1
    fi

    NGINX_SSL_CERT="$fullchain"
    NGINX_SSL_KEY="$privkey"
    SSL_MODE="certbot"
    log_ok "Let's Encrypt certificate issued for ${NGINX_SERVER_NAME}"
    return 0
}

# subjectAltName for self-signed certs: browsers validate SAN, not CN alone (since ~2017).
# PARAM_APP_URL / extract_app_hostname() may yield a hostname or a literal IPv4; pick SAN type.
self_signed_subject_alt_name() {
    local name="$1"

    if [[ "$name" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
    then
        echo "IP:${name}"
        return 0
    fi

    echo "DNS:${name}"
}

generate_self_signed_certificate() {

    if [[ -f "$NGINX_SSL_CERT" && -f "$NGINX_SSL_KEY" ]]
    then
        SSL_MODE="existing"
        log_info "Reusing certificate files already at default paths"
        return 0
    fi

    log_info "Generating self-signed certificate"

    install -d \
        -m 0755 \
        -o root \
        -g root \
        /etc/ssl/certs

    install -d \
        -m 0700 \
        -o root \
        -g root \
        /etc/ssl/private

    local san_ext=""
    san_ext="$(self_signed_subject_alt_name "$NGINX_SERVER_NAME")"

    # -addext requires OpenSSL >= 1.1.1 (Debian 11 / Ubuntu 20.04+ ship 1.1.1+ or 3.x).
    openssl req \
        -x509 \
        -nodes \
        -days 3650 \
        -newkey rsa:4096 \
        -keyout "$NGINX_SSL_KEY" \
        -out "$NGINX_SSL_CERT" \
        -subj "/CN=${NGINX_SERVER_NAME}" \
        -addext "subjectAltName=${san_ext}"

    chmod 0600 "$NGINX_SSL_KEY"
    chmod 0644 "$NGINX_SSL_CERT"

    chown root:root "$NGINX_SSL_KEY"
    chown root:root "$NGINX_SSL_CERT"

    SSL_MODE="self-signed"
}

# Interactive TLS source selection (PROMPT-31). Default remains self-signed.
ask_tls_certificate_source() {
    local choice=""
    local certbot_ok=0

    echo
    echo "TLS certificate source:"
    echo "  1) self-signed (default, test/lab only)"
    echo "  2) existing certificate files (prompt for paths)"
    if hostname_resolves_publicly "$NGINX_SERVER_NAME"
    then
        echo "  3) certbot / Let's Encrypt (${NGINX_SERVER_NAME} resolves to a public IP)"
        certbot_ok=1
    else
        log_info "Option 3 (certbot) omitted: ${NGINX_SERVER_NAME} does not resolve to a public IPv4"
    fi

    while true
    do
        if [[ "$certbot_ok" -eq 1 ]]
        then
            read -rp "Choose TLS source [1/2/3] (default 1): " choice
        else
            read -rp "Choose TLS source [1/2] (default 1): " choice
        fi
        choice="${choice:-1}"
        case "$choice" in
            1|2)
                break
                ;;
            3)
                if [[ "$certbot_ok" -eq 1 ]]
                then
                    break
                fi
                log_warn "certbot is not offered for this hostname; choose 1 or 2"
                ;;
            *)
                log_warn "Invalid choice; enter 1, 2${certbot_ok:+, or 3}"
                ;;
        esac
    done

    case "$choice" in
        1)
            generate_self_signed_certificate
            ;;
        2)
            ask_existing_certificate_paths
            ;;
        3)
            if ensure_certbot_available && run_certbot_for_panel_hostname
            then
                return 0
            fi
            log_warn "certbot path unavailable or failed — falling back to existing-file prompt"
            echo "Provide certificate paths, or leave blank after canceling to use self-signed."
            local fallback=""
            read -rp "Use existing certificate files now? [Y/n]: " fallback
            fallback="${fallback:-Y}"
            if [[ "$fallback" =~ ^[Yy]$ ]]
            then
                ask_existing_certificate_paths
            else
                log_info "Falling back to self-signed certificate"
                generate_self_signed_certificate
            fi
            ;;
    esac
}

configure_tls_certificate() {
    # Bare / non-interactive installs must not hard-block on TLS (Epic A test VPS).
    if ! installer_has_tty
    then
        log_info "No TTY: applying self-signed/existing certificate defaults (no TLS prompt)"
        generate_self_signed_certificate
        return 0
    fi
    ask_tls_certificate_source
}

read_panel_hsts_intent_from_file() {
    PANEL_HSTS_INTENT="disabled"
    if [[ -f "$PANEL_HSTS_CONF" ]]
    then
        local line=""
        line="$(head -n1 "$PANEL_HSTS_CONF" 2>/dev/null | tr -d '[:space:]' || true)"
        case "$line" in
            enabled|disabled)
                PANEL_HSTS_INTENT="$line"
                ;;
            *)
                log_warn "Ignoring invalid panel HSTS intent file (expected enabled or disabled on one line)"
                ;;
        esac
    fi
}

write_panel_hsts_intent_file() {
    local value="${1:?}"
    case "$value" in
        enabled|disabled) ;;
        *)
            fatal "internal: invalid panel HSTS intent"
            ;;
    esac
    local tmp_file
    tmp_file="$(mktemp)"
    register_tmpfile "$tmp_file"
    printf '%s\n' "$value" > "$tmp_file"
    chmod 0640 "$tmp_file"
    chown root:"$GROUP_CRYPTO" "$tmp_file"
    mv "$tmp_file" "$PANEL_HSTS_CONF"
    PANEL_HSTS_INTENT="$value"
}

# System CA bundle for HSTS chain checks (NFR-15: Ubuntu 24.04). Prefer the
# concatenated trust store from ca-certificates — never the hashed CApath
# (/etc/ssl/certs), where an ad-hoc panel leaf can become a trust anchor after
# openssl rehash (issue #180).
panel_tls_system_ca_bundle() {
    local candidate=""
    for candidate in \
        /etc/ssl/certs/ca-certificates.crt \
        /etc/ssl/cert.pem
    do
        if [[ -f "$candidate" && -r "$candidate" ]]
        then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

# Populate openssl verify trust flags for HSTS. Returns 1 (fail closed) when no
# usable trust source is available. Explicit DELTA_TLS_CA_FILE / DELTA_TLS_CA_PATH
# override the system bundle (tests and private PKI).
# Always pass -no-CAstore (OpenSSL 3 / Ubuntu 24.04). When trust is a file, also
# pass -no-CApath so a hashed leaf under the default certs dir cannot self-anchor.
# When trust is an explicit CApath, pass -no-CAfile instead (do not pass -no-CApath).
panel_tls_ca_verify_args() {
    local -n _out_ref=$1
    _out_ref=()
    if [[ -n "${DELTA_TLS_CA_FILE:-}" ]]
    then
        if [[ ! -f "$DELTA_TLS_CA_FILE" || ! -r "$DELTA_TLS_CA_FILE" ]]
        then
            return 1
        fi
        _out_ref=(-CAfile "$DELTA_TLS_CA_FILE" -no-CApath -no-CAstore)
        return 0
    fi
    if [[ -n "${DELTA_TLS_CA_PATH:-}" ]]
    then
        if [[ ! -d "$DELTA_TLS_CA_PATH" ]]
        then
            return 1
        fi
        _out_ref=(-CApath "$DELTA_TLS_CA_PATH" -no-CAfile -no-CAstore)
        return 0
    fi
    local bundle=""
    if ! bundle="$(panel_tls_system_ca_bundle)"
    then
        return 1
    fi
    _out_ref=(-CAfile "$bundle" -no-CApath -no-CAstore)
    return 0
}

panel_tls_untrusted_bundle() {
    if [[ -n "${DELTA_TLS_UNTRUSTED_FILE:-}" ]]
    then
        echo "$DELTA_TLS_UNTRUSTED_FILE"
    else
        echo "$NGINX_SSL_CERT"
    fi
}

panel_certificate_is_valid_for_hsts() {
    PANEL_HSTS_INVALID_REASON=""
    case "$SSL_MODE" in
        certbot)
            return 0
            ;;
        none|self-signed)
            PANEL_HSTS_INVALID_REASON="self-signed or missing certificate"
            return 1
            ;;
        existing)
            # openssl x509 reads the first PEM certificate in the file (nginx panel leaf).
            if ! openssl x509 -checkend 0 -noout -in "$NGINX_SSL_CERT" 2>/dev/null
            then
                PANEL_HSTS_INVALID_REASON="certificate is expired or not yet valid"
                return 1
            fi
            local checkhost_out=""
            checkhost_out="$(openssl x509 -noout -checkhost "$NGINX_SERVER_NAME" -in "$NGINX_SSL_CERT" 2>&1 || true)"
            if [[ "$checkhost_out" != *"does match certificate"* ]]
            then
                PANEL_HSTS_INVALID_REASON="certificate name does not match panel hostname (${NGINX_SERVER_NAME})"
                return 1
            fi
            local ca_args=()
            local untrusted_bundle=""
            if ! panel_tls_ca_verify_args ca_args
            then
                if [[ -n "${DELTA_TLS_CA_FILE:-}" || -n "${DELTA_TLS_CA_PATH:-}" ]]
                then
                    PANEL_HSTS_INVALID_REASON="configured TLS CA trust source is missing or unreadable"
                else
                    PANEL_HSTS_INVALID_REASON="system CA bundle not found for trust verification"
                fi
                return 1
            fi
            untrusted_bundle="$(panel_tls_untrusted_bundle)"
            # Leaf to verify is the first cert in NGINX_SSL_CERT; intermediates from the same PEM
            # (or DELTA_TLS_UNTRUSTED_FILE) are passed as -untrusted, matching openssl fullchain usage.
            # Trust comes only from ca_args (explicit CAfile/CApath); never from the default hashed
            # CApath where a panel self-signed leaf may have been rehashed (issue #180).
            if ! openssl verify "${ca_args[@]}" -untrusted "$untrusted_bundle" "$NGINX_SSL_CERT" >/dev/null 2>&1
            then
                PANEL_HSTS_INVALID_REASON="certificate chain is not trusted by the system CA store"
                return 1
            fi
            return 0
            ;;
        *)
            PANEL_HSTS_INVALID_REASON="unknown TLS mode (${SSL_MODE})"
            return 1
            ;;
    esac
}

evaluate_panel_hsts_apply() {
    PANEL_HSTS_APPLY="no"
    if [[ "$PANEL_HSTS_INTENT" != "enabled" ]]
    then
        return 0
    fi
    if panel_certificate_is_valid_for_hsts
    then
        PANEL_HSTS_APPLY="yes"
        return 0
    fi
    if [[ "$SSL_MODE" == "self-signed" || "$SSL_MODE" == "none" ]]
    then
        log_info "HSTS: operator chose to enable it, but the panel uses a self-signed certificate — the header will not be added"
    else
        log_info "HSTS: operator chose to enable it, but the certificate is not valid for HSTS (${PANEL_HSTS_INVALID_REASON}) — the header will not be added"
    fi
}

ask_panel_hsts() {
    local stored="disabled"
    local default_letter="n"
    read_panel_hsts_intent_from_file
    stored="$PANEL_HSTS_INTENT"
    if [[ "$stored" == "enabled" ]]
    then
        default_letter="y"
    fi
    echo
    echo "HTTP Strict Transport Security (HSTS) for the panel:"
    echo "  Browsers cache HSTS for up to one year (max-age=31536000)."
    echo "  Use only with a certificate issued by a trusted CA."
    echo "  With a self-signed certificate your choice is ignored and the header is not added."
    local choice=""
    local answer=""
    while true
    do
        read -rp "Enable HSTS on the panel vhost? [y/N] (stored: ${stored}; Enter = ${default_letter}): " choice
        if [[ -z "$choice" ]]
        then
            choice="$default_letter"
        fi
        case "$choice" in
            [yY]|[yY][eE][sS])
                answer="enabled"
                break
                ;;
            [nN]|[nN][oO])
                answer="disabled"
                break
                ;;
            *)
                log_warn "Invalid choice; enter y or n"
                ;;
        esac
    done
    write_panel_hsts_intent_file "$answer"
}

configure_panel_hsts() {
    if installer_has_tty
    then
        ask_panel_hsts
    else
        read_panel_hsts_intent_from_file
    fi
    evaluate_panel_hsts_apply
}

# -----------------------------------------------------------------------------
# Создание полноценного Virtual Host для DELTA-Транзит
# -----------------------------------------------------------------------------

create_mail_proxy_virtual_host() {

    log_info "Creating Nginx virtual host"

    local hsts_header=""
    if [[ "$PANEL_HSTS_APPLY" == "yes" ]]
    then
        hsts_header=$'\n    add_header Strict-Transport-Security "max-age=31536000" always;'
    fi

    # Определяем, как использовать fastcgi_pass
    local fastcgi_pass_value
    if [[ "$PHP_FPM_SOCKET_DETECTED" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+:[0-9]+$ ]] || [[ "$PHP_FPM_SOCKET_DETECTED" =~ ^[0-9]+$ ]]; then
        # TCP-адрес или порт
        if [[ "$PHP_FPM_SOCKET_DETECTED" =~ ^[0-9]+$ ]]; then
            fastcgi_pass_value="127.0.0.1:${PHP_FPM_SOCKET_DETECTED}"
        else
            fastcgi_pass_value="${PHP_FPM_SOCKET_DETECTED}"
        fi
    else
        # UNIX-сокет (путь)
        fastcgi_pass_value="unix:${PHP_FPM_SOCKET_DETECTED}"
    fi

    cat > "$NGINX_SITE_AVAILABLE" <<EOF
# =============================================================================
# DELTA-Транзит
# Автоматически создано установщиком
# =============================================================================

server {

    listen 443 ssl;
    listen [::]:443 ssl;

    server_name ${NGINX_SERVER_NAME};

    ssl_certificate     ${NGINX_SSL_CERT};
    ssl_certificate_key ${NGINX_SSL_KEY};

    root ${WEB_ROOT};
    index index.php index.html;

    # -------------------------------------------------------------------------
    # Ограничение доступа согласно руководству
    # -------------------------------------------------------------------------

    allow 10.0.0.0/8;
    allow 172.16.0.0/12;
    allow 192.168.0.0/16;
    allow 127.0.0.1;
    allow ::1;

    deny all;

    # -------------------------------------------------------------------------
    # Требование руководства
    # -------------------------------------------------------------------------

    client_max_body_size ${NGINX_BODY_LIMIT};

    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Referrer-Policy "same-origin" always;${hsts_header}

    access_log /var/log/nginx/mail-proxy-access.log;
    error_log  /var/log/nginx/mail-proxy-error.log;

    location / {

        try_files \$uri \$uri/ /index.php?\$query_string;
    }

    location ~ \.php\$ {

        include snippets/fastcgi-php.conf;

        fastcgi_pass ${fastcgi_pass_value};

        fastcgi_param SCRIPT_FILENAME \$document_root\$fastcgi_script_name;

        include fastcgi_params;

        fastcgi_param HTTP_X_REAL_IP \$remote_addr;
        fastcgi_param HTTP_X_FORWARDED_FOR \$proxy_add_x_forwarded_for;
    }

    location ~ /\. {

        deny all;
    }
}
EOF

    chmod 0644 "$NGINX_SITE_AVAILABLE"

    chown root:root "$NGINX_SITE_AVAILABLE"

    [[ -f "$NGINX_SITE_AVAILABLE" ]] \
        || fatal "Virtual host creation failed"

    NGINX_VHOST_CREATED="yes"
}

# -----------------------------------------------------------------------------
# Включение Virtual Host
# -----------------------------------------------------------------------------

enable_mail_proxy_virtual_host() {

    if [[ -L "$NGINX_SITE_ENABLED" ]]
    then
        NGINX_VHOST_ENABLED="yes"
        return 0
    fi

    ln -s \
        "$NGINX_SITE_AVAILABLE" \
        "$NGINX_SITE_ENABLED"

    if [[ -L "$NGINX_SITE_ENABLED" ]]
    then
        NGINX_VHOST_ENABLED="yes"
    else
        log_warn "Virtual host created but not enabled"
        NGINX_VHOST_ENABLED="no"
    fi
}

# -----------------------------------------------------------------------------
# Проверка итоговой конфигурации Nginx
# -----------------------------------------------------------------------------

validate_nginx_configuration() {

    nginx -t >/tmp/nginx-validation.log 2>&1 \
        || fatal "nginx configuration validation failed"

    rm -f /tmp/nginx-validation.log
}

# =============================================================================
# ФАЗА 9: Nginx
# =============================================================================

install_nginx_delta_profile() {

    log_info "Installing DELTA Nginx profile"

    cat > "$NGINX_INCLUDE_CONF" <<EOF
# =============================================================================
# DELTA-Транзит
# Лимит тела HTTP-запроса веб-панели (LIM-5)
# =============================================================================

client_max_body_size ${NGINX_BODY_LIMIT};
EOF

    chmod 0644 "$NGINX_INCLUDE_CONF"

    chown root:root "$NGINX_INCLUDE_CONF"

    grep -q "^client_max_body_size ${NGINX_BODY_LIMIT};" "$NGINX_INCLUDE_CONF" \
        || fatal "Required upload limit not configured"
}

phase_nginx() {

    log_info "Phase: Nginx"
    verify_nginx_directories
    verify_nginx_binary
    extract_app_hostname
    check_iredmail_hostname_conflict
    check_nginx_server_name_conflict
    detect_php_fpm_socket
    install_nginx_delta_profile
    configure_tls_certificate
    configure_panel_hsts
    create_mail_proxy_virtual_host
    enable_mail_proxy_virtual_host
    validate_nginx_configuration
    if systemctl is-active --quiet nginx; then systemctl reload nginx; else systemctl start nginx; fi
    PHASE_STATUS["Nginx"]="OK"
}
# =============================================================================
# ФАЗА 10: systemd
# =============================================================================

SERVICE_FILE="./mail-proxy.service"
SYSTEMD_TARGET="/etc/systemd/system/mail-proxy.service"
JOURNAL_PURGE_SERVICE_FILE="./mail-proxy-journal-purge.service"
JOURNAL_PURGE_TIMER_FILE="./mail-proxy-journal-purge.timer"
JOURNAL_PURGE_SERVICE_TARGET="/etc/systemd/system/mail-proxy-journal-purge.service"
JOURNAL_PURGE_TIMER_TARGET="/etc/systemd/system/mail-proxy-journal-purge.timer"

validate_service_source() {
    [[ -f "$SERVICE_FILE" ]] || fatal "mail-proxy.service not found"
    [[ -f "$JOURNAL_PURGE_SERVICE_FILE" ]] || fatal "mail-proxy-journal-purge.service not found"
    [[ -f "$JOURNAL_PURGE_TIMER_FILE" ]] || fatal "mail-proxy-journal-purge.timer not found"
    [[ -f "$PURGE_SCRIPT_SOURCE" ]] || fatal "purge_mail_passage_journal.py not found"
}

install_systemd_unit() {
    local tmp mail_store_path
    mail_store_path="$(read_configured_mail_store_path)"
    reject_mail_store_path_for_unit "$mail_store_path"

    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cp "$SERVICE_FILE" "$tmp"
    chmod 0644 "$tmp"
    chown root:root "$tmp"

    sed -i '/^+[^+]/d' "$tmp"

    sed -i "s|/usr/bin/python3|${VENV_PATH}/bin/python3|g" "$tmp"
    sed -i "s|__MAIL_PROXY_MAIL_STORE_PATH__|${mail_store_path}|g" "$tmp"

    mv "$tmp" "$SYSTEMD_TARGET"
}

install_journal_purge_systemd_unit() {
    local tmp
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cp "$JOURNAL_PURGE_SERVICE_FILE" "$tmp"
    chmod 0644 "$tmp"
    chown root:root "$tmp"
    sed -i '/^+[^+]/d' "$tmp"
    sed -i "s|/usr/bin/python3|${VENV_PATH}/bin/python3|g" "$tmp"
    mv "$tmp" "$JOURNAL_PURGE_SERVICE_TARGET"
}

install_journal_purge_timer() {
    local tmp
    tmp="$(mktemp)"
    register_tmpfile "$tmp"
    cp "$JOURNAL_PURGE_TIMER_FILE" "$tmp"
    chmod 0644 "$tmp"
    chown root:root "$tmp"
    sed -i '/^+[^+]/d' "$tmp"
    mv "$tmp" "$JOURNAL_PURGE_TIMER_TARGET"
}

verify_systemd_unit() {
    if command -v systemd-analyze >/dev/null 2>&1
    then
        systemd-analyze verify "$SYSTEMD_TARGET" >/dev/null
    else
        log_warn "systemd-analyze not available, skipping verify"
    fi
}

reload_systemd() { systemctl daemon-reload; }

install_routing_dropin() {
    local src="./mail-proxy.service.d/routing.conf"
    local target="/etc/systemd/system/mail-proxy.service.d/routing.conf"
    if [[ ! -f "$src" ]]
    then
        log_warn "mail-proxy.service.d/routing.conf not found — skipping routing drop-in"
        return 0
    fi
    install -d -m 0755 /etc/systemd/system/mail-proxy.service.d
    install -m 0644 -o root -g root "$src" "$target"
    log_ok "Installed routing drop-in: $target"
}

enable_service() { systemctl enable mail-proxy.service; }

verify_unit_paths() {
    local mail_store_path
    mail_store_path="$(read_configured_mail_store_path)"
    reject_mail_store_path_for_unit "$mail_store_path"

    grep -F "${VENV_PATH}/bin/python3" "$SYSTEMD_TARGET" >/dev/null \
        || fatal "VENV python not found in unit"
    grep -F 'Wants=mariadb.service' "$SYSTEMD_TARGET" >/dev/null \
        || fatal "Wants=mariadb.service missing from unit"
    grep -F "ReadWritePaths=/var/log/mail-proxy ${mail_store_path} /var/spool/mail-proxy" "$SYSTEMD_TARGET" >/dev/null \
        || fatal "ReadWritePaths mail store path mismatch in unit (expected ${mail_store_path})"
    if grep -E '^Requires=mariadb\.service' "$SYSTEMD_TARGET" >/dev/null
    then
        fatal "Requires=mariadb.service must not be in unit (NFR-7 / ACC-103)"
    fi
}

verify_journal_purge_unit_paths() {
    grep -F "${VENV_PATH}/bin/python3" "$JOURNAL_PURGE_SERVICE_TARGET" >/dev/null \
        || fatal "VENV python not found in journal purge unit"
    grep -F '/usr/local/bin/purge_mail_passage_journal.py' "$JOURNAL_PURGE_SERVICE_TARGET" >/dev/null \
        || fatal "purge script path missing from journal purge unit"
    grep -F -- '--db-conf /etc/mail-proxy/db.conf' "$JOURNAL_PURGE_SERVICE_TARGET" >/dev/null \
        || fatal "--db-conf /etc/mail-proxy/db.conf missing from journal purge unit"
    grep -F 'User=vmail' "$JOURNAL_PURGE_SERVICE_TARGET" >/dev/null \
        || fatal "User=vmail missing from journal purge unit"
    if grep -E '^Requires=mariadb\.service' "$JOURNAL_PURGE_SERVICE_TARGET" >/dev/null
    then
        fatal "Requires=mariadb.service must not be in journal purge unit"
    fi
    grep -F 'After=mariadb.service' "$JOURNAL_PURGE_SERVICE_TARGET" >/dev/null \
        || fatal "After=mariadb.service missing from journal purge unit"
    grep -F 'OnCalendar=*-*-* 03:15:00' "$JOURNAL_PURGE_TIMER_TARGET" >/dev/null \
        || fatal "OnCalendar 03:15 missing from journal purge timer"
}

verify_journal_purge_systemd_unit() {
    if command -v systemd-analyze >/dev/null 2>&1
    then
        systemd-analyze verify "$JOURNAL_PURGE_SERVICE_TARGET" "$JOURNAL_PURGE_TIMER_TARGET" >/dev/null
    else
        log_warn "systemd-analyze not available, skipping journal purge verify"
    fi
}

enable_journal_purge_timer() { systemctl enable --now mail-proxy-journal-purge.timer; }

install_logrotate() {
    if [[ ! -f ./logrotate-mail-proxy ]]
    then
        log_warn "logrotate-mail-proxy not found"
        return 0
    fi
    install -m 0644 -o root -g root \
        ./logrotate-mail-proxy /etc/logrotate.d/mail-proxy
}

install_tmpfiles() {
    install_tmpfiles_config
    apply_log_permissions
}

phase_systemd() {

    log_info "Phase: systemd"

    # Re-run / upgrade: always replace the unit and daemon-reload.
    # This phase does not write db.conf or rotate the DB password (DEV-43)
    # and does not create crypto.key (DEV-49; that is phase_database).

    validate_service_source
    install_tmpfiles
    install_systemd_unit
    install_journal_purge_systemd_unit
    install_journal_purge_timer
    install_routing_dropin
    verify_unit_paths
    verify_journal_purge_unit_paths
    verify_systemd_unit
    verify_journal_purge_systemd_unit
    install_logrotate
    reload_systemd
    enable_service
    enable_journal_purge_timer

    PHASE_STATUS["Systemd"]="OK"
    log_ok "systemd phase completed"
}

# =============================================================================
# ФАЗА 11: Service Validation
# =============================================================================

wait_for_service() {
    local i
    for ((i=0; i<20; i++))
    do
        if systemctl is-active --quiet mail-proxy.service
        then
            return 0
        fi
        sleep 1
    done
    return 1
}

VALIDATION_LOG_SINCE_EPOCH=""

start_mail_proxy() {
    systemctl restart mail-proxy.service
}

capture_validation_log_boundary() {
    local active_enter_ts

    active_enter_ts="$(
        systemctl show mail-proxy.service -p ActiveEnterTimestamp --value 2>/dev/null || true
    )"

    if [[ -z "$active_enter_ts" || "$active_enter_ts" == "n/a" ]]
    then
        fatal "Unable to determine mail-proxy ActiveEnterTimestamp for log validation"
    fi

    VALIDATION_LOG_SINCE_EPOCH="$(date -d "$active_enter_ts" +%s 2>/dev/null || echo 0)"
    if [[ "$VALIDATION_LOG_SINCE_EPOCH" -le 0 ]]
    then
        fatal "Unable to parse mail-proxy ActiveEnterTimestamp: ${active_enter_ts}"
    fi

    log_info "Validation log boundary: ${active_enter_ts} (epoch ${VALIDATION_LOG_SINCE_EPOCH})"
}

runtime_log_line_epoch() {
    local line_ts="$1"
    date -d "$line_ts" +%s 2>/dev/null || echo 0
}

runtime_log_line_is_error() {
    local line="$1"
    echo "$line" | grep -qE '\[(CRITICAL|ERROR)\]' \
        || echo "$line" | grep -qE 'Traceback \(most recent call last\):'
}

verify_runtime_log() {
    local errors=""
    local line line_ts line_epoch

    [[ -n "$VALIDATION_LOG_SINCE_EPOCH" ]] \
        || fatal "Validation log boundary not recorded"

    while IFS= read -r line
    do
        [[ -n "$line" ]] || continue

        line_ts="$(
            echo "$line" | grep -oE '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}' || true
        )"
        [[ -n "$line_ts" ]] || continue

        line_epoch="$(runtime_log_line_epoch "$line_ts")"
        [[ "$line_epoch" -ge "$VALIDATION_LOG_SINCE_EPOCH" ]] || continue

        if runtime_log_line_is_error "$line"
        then
            errors+="${line}"$'\n'
        fi
    done < <(tail -n 500 "$DAEMON_LOG")

    if [[ -n "$errors" ]]
    then
        echo
        echo "$errors"
        echo
        fatal "Runtime errors detected since current service start"
    fi
}

verify_service_active() {
    wait_for_service || fatal "mail-proxy failed to start"
}

verify_log_exists() {
    [[ -f "$DAEMON_LOG" ]] || fatal "Daemon log not found"
}

verify_no_change_me() {
    grep -R "CHANGE_ME" "$CONFIG_DIR" >/dev/null 2>&1 \
        && fatal "CHANGE_ME found in configuration"
    return 0
}

verify_no_placeholder_url() {
    local config_file="${WEB_ROOT}/config.php"
    [[ -f "$config_file" ]] || return 0

    if grep -E "define\([[:space:]]*['\"]APP_BASE_URL['\"][[:space:]]*,[[:space:]]*['\"]https://mail-proxy\.local['\"]" "$config_file" >/dev/null 2>&1
    then
        fatal "Placeholder APP_BASE_URL found"
    fi
    return 0
}

verify_process_running() {
    local i
    for ((i=0; i<10; i++))
    do
        if pgrep -f mail-proxy-daemon.py >/dev/null
        then
            return 0
        fi
        sleep 1
    done
    fatal "Daemon process not found"
}

verify_database_login() {
    validate_db_connectivity
}

# -----------------------------------------------------------------------------
# Проверка существования Virtual Host
# -----------------------------------------------------------------------------

validate_nginx_virtual_host() {

    [[ -f "$NGINX_SITE_AVAILABLE" ]] \
        || fatal "Validation failed: Nginx virtual host missing"

    [[ -L "$NGINX_SITE_ENABLED" ]] \
        || fatal "Validation failed: Nginx virtual host not enabled"

    log_info "Nginx virtual host exists"
}

# -----------------------------------------------------------------------------
# Проверка server_name
# -----------------------------------------------------------------------------

validate_nginx_server_name() {

    ensure_validation_app_hostname

    log_info "server_name validation: expected '${NGINX_SERVER_NAME}' from APP URL"

    if grep -q \
        "server_name ${NGINX_SERVER_NAME};" \
        "$NGINX_SITE_AVAILABLE"
    then
        log_info "server_name matches APP_URL"
        return 0
    fi

    local actual=""
    actual="$(
        grep -E '^\s*server_name\s+' "$NGINX_SITE_AVAILABLE" \
            | head -1 \
            | sed -E 's/^\s*server_name\s+([^;]+);.*/\1/' \
            | tr -d '[:space:]'
    )"

    fatal "Validation failed: server_name mismatch (expected '${NGINX_SERVER_NAME}', nginx has '${actual:-unknown}')"
}

# -----------------------------------------------------------------------------
# Проверка сертификатов
# -----------------------------------------------------------------------------

validate_nginx_ssl() {

    [[ -f "$NGINX_SSL_CERT" ]] \
        || fatal "Validation failed: SSL certificate missing"

    [[ -f "$NGINX_SSL_KEY" ]] \
        || fatal "Validation failed: SSL key missing"

    log_info "SSL certificate present"
}

# -----------------------------------------------------------------------------
# Проверка PHP-FPM сокета
# -----------------------------------------------------------------------------

validate_php_fpm_socket() {

    ensure_php_fpm_socket_detected

    # Проверяем, доступен ли сокет/TCP-адрес
    if [[ "$PHP_FPM_SOCKET_DETECTED" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+:[0-9]+$ ]]; then
        # TCP-адрес — проверяем, слушает ли порт
        local host="${PHP_FPM_SOCKET_DETECTED%:*}"
        local port="${PHP_FPM_SOCKET_DETECTED#*:}"
        if ! nc -z "$host" "$port" 2>/dev/null; then
            log_warn "TCP port $port on $host does not seem to be listening"
            # Не фатально, так как может не работать netcat
        fi
    else
        # UNIX-сокет
        [[ -S "$PHP_FPM_SOCKET_DETECTED" ]] \
            || fatal "Validation failed: PHP-FPM socket missing: $PHP_FPM_SOCKET_DETECTED"
    fi

    log_info "PHP-FPM endpoint validated"
}

# -----------------------------------------------------------------------------
# Проверка обязательного лимита загрузки
# -----------------------------------------------------------------------------

validate_upload_limit() {

    grep -q \
        "^client_max_body_size ${NGINX_BODY_LIMIT};" \
        "$NGINX_INCLUDE_CONF" \
        || fatal "Validation failed: upload limit missing"

    grep -q \
        "client_max_body_size ${NGINX_BODY_LIMIT};" \
        "$NGINX_SITE_AVAILABLE" \
        || fatal "Validation failed: upload limit missing in virtual host"

    log_info "Upload limit configured"

    grep -q 'fastcgi_param HTTP_X_REAL_IP' "$NGINX_SITE_AVAILABLE" \
        || fatal "Validation failed: HTTP_X_REAL_IP fastcgi param missing in virtual host"
}

# -----------------------------------------------------------------------------
# Повторная проверка конфликтов
# -----------------------------------------------------------------------------

validate_nginx_conflicts() {

    ensure_validation_app_hostname

    local conflicts=""
    local scan_rc=0
    local own_realpath
    own_realpath="$(realpath "${NGINX_SITE_AVAILABLE}" 2>/dev/null || echo "")"

    # Under set -o pipefail, grep exit 1 ("no matches") would abort the
    # installer. Capture it: 0 = matches, 1 = none, >1 = real scan failure.
    # Ищем все файлы с server_name, исключая наш собственный (по реальному пути)
    conflicts="$(
        grep -Rnw \
            /etc/nginx/sites-enabled \
            /etc/nginx/sites-available \
            -e "server_name[[:space:]].*${NGINX_SERVER_NAME}" \
            2>/dev/null \
        | while IFS=: read -r file line rest; do
            if [[ "$file" == *.bak_* ]]; then
                continue
            fi
            if [[ -n "$own_realpath" ]] && [[ "$(realpath "$file" 2>/dev/null || echo "")" != "$own_realpath" ]]; then
                echo "$file:$line:$rest"
            fi
          done
    )" || scan_rc=$?

    if [[ "$scan_rc" -gt 1 ]]; then
        fatal "Failed to scan nginx configs for server_name conflicts (exit ${scan_rc})"
    fi

    if [[ -n "$conflicts" ]]; then
        echo
        echo "$conflicts"
        echo
        fatal "Validation failed: conflicting server_name detected"
    fi

    log_info "No conflicting server_name found"
}

# -----------------------------------------------------------------------------
# Проверка итоговой конфигурации
# -----------------------------------------------------------------------------

validate_nginx_test() {

    nginx -t >/dev/null 2>&1 \
        || fatal "Validation failed: nginx configuration test failed"

    log_info "Nginx configuration test passed"
}


phase_validation() {

    log_info "Phase: Validation"

    start_mail_proxy
    verify_service_active
    capture_validation_log_boundary
    verify_process_running
    verify_log_exists
    verify_database_login
    validate_panel_auth
    validate_php_intl_extensions
    verify_no_change_me
    verify_no_placeholder_url
    verify_runtime_log
    validate_nginx_virtual_host
    validate_nginx_server_name
    validate_php_fpm_socket
    validate_upload_limit
    validate_nginx_conflicts
    validate_nginx_ssl
    validate_nginx_test
    PHASE_STATUS["Validation"]="OK"
    log_ok "Validation phase completed"
}

# =============================================================================
# ФАЗА 12: Production Audit
# =============================================================================

audit_maildir_protection() {
    if id -nG www-data | tr ' ' '\n' | grep -qx vmail
    then
        fatal "www-data still member of vmail group"
    fi
}

audit_crypto_permissions() {
    [[ -f "$CRYPTO_KEY" ]] || fatal "crypto.key missing"
    [[ "$(stat -c '%a'    "$CRYPTO_KEY")" == "640"                ]] || fatal "crypto.key permissions invalid"
    [[ "$(stat -c '%U:%G' "$CRYPTO_KEY")" == "root:${GROUP_CRYPTO}" ]] || fatal "crypto.key ownership invalid"
}

audit_dbconf_permissions() {
    [[ -f "$DB_CONF" ]] || fatal "db.conf missing"
    [[ "$(stat -c '%a'    "$DB_CONF")" == "640"                ]] || fatal "db.conf permissions invalid"
    [[ "$(stat -c '%U:%G' "$DB_CONF")" == "root:${GROUP_CRYPTO}" ]] || fatal "db.conf ownership invalid"
}

audit_database_contents() {
    local tables_out
    tables_out="$(mktemp)"
    register_tmpfile "$tables_out"
    mysql_mail_proxy_client_from_conf \
        -e "SHOW TABLES;" \
        > "$tables_out"
    grep -q . "$tables_out" || fatal "Database schema appears empty"
}

audit_required_files() {
    local files=(
        "$CRYPTO_KEY"
        "$DB_CONF"
        "$SYSTEMD_TARGET"
        "$DAEMON_TARGET"
    )
    local file dest_dir mod
    dest_dir="$(dirname "$DAEMON_TARGET")"
    for mod in "${DAEMON_RUNTIME_MODULES[@]}"
    do
        files+=("${dest_dir}/$(basename "$mod")")
    done
    for file in "${files[@]}"
    do
        [[ -f "$file" ]] || fatal "Required file missing: $file"
    done
}

production_audit() {
    audit_maildir_protection
    audit_crypto_permissions
    audit_dbconf_permissions
    audit_database_contents
    audit_required_files
}

write_install_report() {
    local report="/root/delta-transit-install-report.txt"
    cat > "$report" <<EOF
DELTA-transit Installation Report

Date:
$(date -Is)

Version:
${SCRIPT_VERSION}

Database:
${DB_NAME}

Database User:
${DB_USER}

Application URL:
${PARAM_APP_URL}

Daemon:
${DAEMON_TARGET}

Systemd:
${SYSTEMD_TARGET}

Status:
SUCCESS
EOF
    chmod 0600 "$report"
    chown root:root "$report"
}

phase_audit() {

    log_info "Phase: Production audit"

    production_audit
    write_install_report

    PHASE_STATUS["Audit"]="OK"
    log_ok "Production audit completed"
}

# =============================================================================
# Main
# =============================================================================

initialize_phase_status() {
    PHASE_STATUS["Preflight"]="PENDING"
    PHASE_STATUS["Packages"]="PENDING"
    PHASE_STATUS["Database"]="PENDING"
    PHASE_STATUS["UsersGroups"]="PENDING"
    PHASE_STATUS["Python"]="PENDING"
    PHASE_STATUS["Web"]="PENDING"
    PHASE_STATUS["Postfix"]="PENDING"
    PHASE_STATUS["Dovecot"]="PENDING"
    PHASE_STATUS["PHP"]="PENDING"
    PHASE_STATUS["Nginx"]="PENDING"
    PHASE_STATUS["Systemd"]="PENDING"
    PHASE_STATUS["Validation"]="PENDING"
    PHASE_STATUS["Audit"]="PENDING"
}

run_all_phases() {
    phase_preflight
    phase_packages
    phase_database
    phase_users_groups
    phase_python
    phase_web
    phase_postfix
    phase_dovecot
    phase_php
    phase_nginx
    phase_systemd
    phase_validation
    phase_audit
}

main() {
    install_traps

    if [[ "${DELTA_VALIDATION_LOG_ONLY:-}" == "1" ]]
    then
        require_root
        verify_log_exists
        capture_validation_log_boundary
        verify_runtime_log
        log_ok "Runtime log validation passed"
        exit 0
    fi

    if [[ "${DELTA_VALIDATION_ONLY:-}" == "1" ]]
    then
        require_root
        initialize_phase_status
        phase_validation
        render_report
        log_ok "Validation-only run completed"
        exit 0
    fi

    initialize_phase_status
    run_all_phases
    render_report

    echo
    log_ok "DELTA-transit installation completed"
    echo
    echo "Secrets file:"
    echo "$SECRETS_FILE"
    echo
    echo "Report file:"
    echo "/root/delta-transit-install-report.txt"
    echo
    # -----------------------------------------------------------------------------
    # NGINX Virtual Host
    # -----------------------------------------------------------------------------

    echo "NGINX_VHOST_CREATED=${NGINX_VHOST_CREATED}"

    echo "NGINX_VHOST_ENABLED=${NGINX_VHOST_ENABLED}"

    echo "NGINX_SERVER_NAME=${NGINX_SERVER_NAME}"

    echo "NGINX_CONFLICTS=${NGINX_CONFLICTS}"

    echo "NGINX_UPLOAD_LIMIT=${NGINX_BODY_LIMIT}"

    echo "PHP_FPM_SOCKET=${PHP_FPM_SOCKET_DETECTED}"

    echo "SSL_MODE=${SSL_MODE}"

    echo "SSL_CERTIFICATE=${NGINX_SSL_CERT}"

    echo "SSL_KEY=${NGINX_SSL_KEY}"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
