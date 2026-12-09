#!/usr/bin/env bash
# Mail store detection for delta-transit-install.sh and verify-install-regression.sh (issue #249).
# Sourced, not executed.

# Dovecot mail delivery user:group (numeric or name from doveconf; fallback vmail:vmail).
detect_dovecot_mail_store_owner() {
    local uid="" gid="" user="" group=""

    if command -v doveconf >/dev/null 2>&1
    then
        uid="$(doveconf -h mail_uid 2>/dev/null || true)"
        gid="$(doveconf -h mail_gid 2>/dev/null || true)"
    fi

    if [[ -n "$uid" ]]
    then
        if [[ "$uid" =~ ^[0-9]+$ ]]
        then
            user="$(id -nu "$uid" 2>/dev/null || echo "$uid")"
        else
            user="$uid"
        fi
    else
        user="vmail"
    fi

    if [[ -n "$gid" ]]
    then
        if [[ "$gid" =~ ^[0-9]+$ ]]
        then
            group="$(id -ng "$gid" 2>/dev/null || echo "$gid")"
        else
            group="$gid"
        fi
    else
        group="vmail"
    fi

    printf '%s:%s' "$user" "$group"
}

MAIL_STORE_DOVEADM_SAMPLE_LIMIT="${MAIL_STORE_DOVEADM_SAMPLE_LIMIT:-5}"
DETECTED_MAIL_STORE_DIRS=()
DETECTED_MAILBOX_HOMES=()

normalize_mail_path() {
    local p="$1"
    p="${p%/}"
    printf '%s' "$p"
}

_mail_store_detection_fail() {
    local msg="$1"
    log_error "$msg"
    if [[ "${MAIL_STORE_DETECT_NO_FATAL:-}" != "1" ]]
    then
        fatal "$msg"
    fi
    return 1
}

# MySQL client helpers: use installer functions when sourced from delta-transit-install.sh.
_ms_detect_mysql_write_client_option_file() {
    local cnf="$1"
    local user="$2"
    local pass="$3"

    if declare -F mysql_write_client_option_file >/dev/null 2>&1
    then
        mysql_write_client_option_file "$cnf" "$user" "$pass"
        return $?
    fi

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
        return 1
    fi
    return 0
}

_ms_detect_mysql_client_with_defaults_file() {
    local cnf="$1"
    shift

    if declare -F mysql_client_with_defaults_file >/dev/null 2>&1
    then
        mysql_client_with_defaults_file "$cnf" "$@"
        return $?
    fi

    mysql --defaults-file="${cnf}" "$@"
}

# Parse iRedMail postfix MySQL map (same keys as provision_vmail_lookup_config).
_read_iredmail_mailbox_map_credentials() {
    local map_file="${DELTA_MAIL_STORE_MAP_FILE:-/etc/postfix/mysql/virtual_mailbox_maps.cf}"
    [[ -f "$map_file" ]] || return 1

    IREDMAIL_VMAIL_DB_HOST=""
    IREDMAIL_VMAIL_DB_PORT="3306"
    IREDMAIL_VMAIL_DB_USER=""
    IREDMAIL_VMAIL_DB_PASS=""
    IREDMAIL_VMAIL_DB_NAME=""

    while IFS= read -r line
    do
        line="${line%%#*}"
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line%"${line##*[![:space:]]}"}"
        [[ -n "$line" && "$line" == *=* ]] || continue
        local key="${line%%=*}"
        local val="${line#*=}"
        key="${key,,}"
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key%"${key##*[![:space:]]}"}"
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%"${val##*[![:space:]]}"}"
        case "$key" in
            hosts)
                if [[ "$val" == *:* ]]
                then
                    IREDMAIL_VMAIL_DB_HOST="${val%%:*}"
                    IREDMAIL_VMAIL_DB_PORT="${val#*:}"
                else
                    IREDMAIL_VMAIL_DB_HOST="$val"
                fi
                ;;
            user) IREDMAIL_VMAIL_DB_USER="$val" ;;
            password) IREDMAIL_VMAIL_DB_PASS="$val" ;;
            dbname) IREDMAIL_VMAIL_DB_NAME="$val" ;;
        esac
    done < "$map_file"

    [[ -n "$IREDMAIL_VMAIL_DB_HOST" && -n "$IREDMAIL_VMAIL_DB_USER" && -n "$IREDMAIL_VMAIL_DB_PASS" && -n "$IREDMAIL_VMAIL_DB_NAME" ]]
}

_iredmail_vmail_mysql() {
    local cnf rc old_umask

    old_umask="$(umask)"
    umask 077
    cnf="$(mktemp)"
    umask "$old_umask"

    _ms_detect_mysql_cleanup_cnf() {
        rm -f -- "$cnf"
    }
    trap '_ms_detect_mysql_cleanup_cnf' RETURN

    if declare -F register_tmpfile >/dev/null 2>&1
    then
        register_tmpfile "$cnf"
    fi

    if ! _ms_detect_mysql_write_client_option_file \
        "$cnf" "$IREDMAIL_VMAIL_DB_USER" "$IREDMAIL_VMAIL_DB_PASS"
    then
        _ms_detect_mysql_cleanup_cnf
        trap - RETURN
        return 1
    fi

    rc=0
    _ms_detect_mysql_client_with_defaults_file \
        "$cnf" -N -B -h "$IREDMAIL_VMAIL_DB_HOST" -P "$IREDMAIL_VMAIL_DB_PORT" \
        "$IREDMAIL_VMAIL_DB_NAME" "$@" || rc=$?

    _ms_detect_mysql_cleanup_cnf
    trap - RETURN
    return "$rc"
}

_collect_mail_store_nodes_from_iredmail_db() {
    local -a store_nodes=()
    local line
    while IFS= read -r line
    do
        [[ -n "$line" ]] || continue
        store_nodes+=("$(normalize_mail_path "$line")")
    done < <(_iredmail_vmail_mysql -e "
SELECT DISTINCT CONCAT(
  TRIM(TRAILING '/' FROM storagebasedirectory),
  '/',
  TRIM(BOTH '/' FROM storagenode)
)
FROM mailbox
WHERE storagebasedirectory IS NOT NULL AND storagebasedirectory <> ''
  AND storagenode IS NOT NULL AND storagenode <> '';
" 2>/dev/null)

    if [[ "${#store_nodes[@]}" -eq 0 ]]
    then
        return 1
    fi
    MAIL_STORE_DB_NODES=("${store_nodes[@]}")
    return 0
}

_collect_sample_mailbox_usernames_from_db() {
    local -a users=()
    local line
    while IFS= read -r line
    do
        [[ -n "$line" ]] || continue
        users+=("$line")
    done < <(_iredmail_vmail_mysql -e "
SELECT username FROM mailbox
WHERE username IS NOT NULL AND username <> ''
LIMIT ${MAIL_STORE_DOVEADM_SAMPLE_LIMIT};
" 2>/dev/null)

    if [[ "${#users[@]}" -eq 0 ]]
    then
        return 1
    fi
    MAIL_STORE_SAMPLE_USERS=("${users[@]}")
    return 0
}

_collect_mailbox_homes_from_dovecot() {
    local -a homes=()
    local user home

    if ! command -v doveadm >/dev/null 2>&1
    then
        return 1
    fi

    for user in "${MAIL_STORE_SAMPLE_USERS[@]}"
    do
        home="$(doveadm user -f home "$user" 2>/dev/null || true)"
        home="${home//$'\r'/}"
        home="${home//$'\n'/}"
        [[ -n "$home" ]] || continue
        homes+=("$(normalize_mail_path "$home")")
    done

    if [[ "${#homes[@]}" -eq 0 ]]
    then
        return 1
    fi
    MAIL_STORE_DOVECOT_HOMES=("${homes[@]}")
    return 0
}

_home_matches_store_node() {
    local home="$1"
    local store_node="$2"
    [[ "$home" == "$store_node" || "$home" == "$store_node/"* ]]
}

# Detect mail store directory(ies); sets DETECTED_MAIL_STORE_DIRS and DETECTED_MAILBOX_HOMES.
detect_mail_store_directories() {
    local map_file="${DELTA_MAIL_STORE_MAP_FILE:-/etc/postfix/mysql/virtual_mailbox_maps.cf}"
    local tried=()
    local -a db_nodes=() dove_homes=() final_nodes=()
    local home store_node matched_node mismatch=0

    DETECTED_MAIL_STORE_DIRS=()
    DETECTED_MAILBOX_HOMES=()
    MAIL_STORE_DB_NODES=()
    MAIL_STORE_DOVECOT_HOMES=()
    MAIL_STORE_SAMPLE_USERS=()

    tried+=("iRedMail map ${map_file}")

    if ! _read_iredmail_mailbox_map_credentials
    then
        cat >&2 <<EOF

[ERROR] Cannot read iRedMail vmail database credentials from ${map_file}.
Tried: parse hosts/user/password/dbname from the Postfix virtual_mailbox_maps map.

EOF
        _mail_store_detection_fail "Mail store detection failed: missing iRedMail DB credentials (${map_file})" || return 1
    fi

    tried+=("MySQL DISTINCT storagebasedirectory/storagenode from vmail.mailbox")
    if ! _collect_mail_store_nodes_from_iredmail_db
    then
        cat >&2 <<EOF

[ERROR] No mail storage nodes found in iRedMail vmail.mailbox (storagebasedirectory/storagenode).
Tried: ${tried[*]}; doveadm cross-check not reached.

EOF
        _mail_store_detection_fail "Mail store detection failed: no storage nodes in iRedMail database" || return 1
    fi
    db_nodes=("${MAIL_STORE_DB_NODES[@]}")

    tried+=("MySQL sample mailbox usernames (limit ${MAIL_STORE_DOVEADM_SAMPLE_LIMIT})")
    if ! _collect_sample_mailbox_usernames_from_db
    then
        cat >&2 <<EOF

[ERROR] No mailbox usernames in iRedMail vmail.mailbox for Dovecot home lookup.
Tried: ${tried[*]}.

EOF
        _mail_store_detection_fail "Mail store detection failed: no mailbox users in database" || return 1
    fi

    tried+=("doveadm user -f home for sample mailboxes")
    if ! _collect_mailbox_homes_from_dovecot
    then
        cat >&2 <<EOF

[ERROR] Dovecot did not return mail home directories (doveadm user -f home).
Tried: ${tried[*]}.
Confirm Dovecot is running and userdb matches iRedMail.

EOF
        _mail_store_detection_fail "Mail store detection failed: doveadm home lookup failed" || return 1
    fi
    dove_homes=("${MAIL_STORE_DOVECOT_HOMES[@]}")
    DETECTED_MAILBOX_HOMES=("${dove_homes[@]}")

    for home in "${dove_homes[@]}"
    do
        matched_node=""
        for store_node in "${db_nodes[@]}"
        do
            if _home_matches_store_node "$home" "$store_node"
            then
                if [[ -z "$matched_node" || "${#store_node}" -gt "${#matched_node}" ]]
                then
                    matched_node="$store_node"
                fi
            fi
        done
        if [[ -z "$matched_node" ]]
        then
            mismatch=1
            log_error "Dovecot home ${home} is not under any iRedMail storage node: ${db_nodes[*]}"
        fi
    done

    if [[ "$mismatch" -ne 0 ]]
    then
        cat >&2 <<EOF

[ERROR] Dovecot mail homes and iRedMail storage nodes disagree.
Tried: ${tried[*]}.
Homes from doveadm: ${dove_homes[*]}
Storage nodes from DB: ${db_nodes[*]}

EOF
        _mail_store_detection_fail "Mail store detection failed: Dovecot homes do not match iRedMail storage nodes" || return 1
    fi

    for store_node in "${db_nodes[@]}"
    do
        [[ -d "$store_node" ]] || {
            cat >&2 <<EOF

[ERROR] Detected mail store directory does not exist: ${store_node}
Tried: ${tried[*]}.

EOF
            _mail_store_detection_fail "Mail store detection failed: directory missing (${store_node})" || return 1
        }
        local dup=0
        local r
        for r in "${final_nodes[@]}"
        do
            [[ "$r" == "$store_node" ]] && dup=1 && break
        done
        [[ "$dup" -eq 0 ]] && final_nodes+=("$store_node")
        local mode owner
        mode="$(stat -c '%a' "$store_node")"
        owner="$(stat -c '%U:%G' "$store_node")"
        log_info "Detected mail store ${store_node} (${owner}, mode ${mode})"
    done

    DETECTED_MAIL_STORE_DIRS=("${final_nodes[@]}")
    return 0
}

# Cross-check Dovecot mailbox homes against a store node directory (issue #255).
# 0 — at least one sampled home is under base; 1 — homes seen but none under base;
# 2 — cross-check impossible (no doveadm, no DB users, or no homes returned).
mail_store_cross_check_doveadm_under_node() {
    local base="$1"
    local normalized_base home user had_homes=0 matched=0

    normalized_base="$(normalize_mail_path "$base")"

    if ! command -v doveadm >/dev/null 2>&1
    then
        return 2
    fi

    if ! _read_iredmail_mailbox_map_credentials \
        || ! _collect_sample_mailbox_usernames_from_db
    then
        return 2
    fi

    for user in "${MAIL_STORE_SAMPLE_USERS[@]}"
    do
        home="$(doveadm user -f home "$user" 2>/dev/null || true)"
        home="${home//$'\r'/}"
        home="${home//$'\n'/}"
        [[ -n "$home" ]] || continue
        had_homes=1
        home="$(normalize_mail_path "$home")"
        if _home_matches_store_node "$home" "$normalized_base"
        then
            matched=1
        fi
    done

    if [[ "$had_homes" -eq 0 ]]
    then
        return 2
    fi
    if [[ "$matched" -eq 1 ]]
    then
        return 0
    fi
    return 1
}
