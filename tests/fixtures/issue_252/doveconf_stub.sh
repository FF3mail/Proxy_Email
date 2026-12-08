#!/usr/bin/env bash
# Minimal doveconf emulator for issue #252 unit tests (LIM-3 effective values).
set -euo pipefail

CONF=""
PROTOCOL=""

usage() {
    echo "doveconf_stub: unsupported invocation" >&2
    exit 2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -c)
            CONF="${2:-}"
            shift 2
            ;;
        -h)
            shift
            ;;
        -f)
            PROTOCOL="${2#protocol=}"
            shift 2
            ;;
        -*)
            usage
            ;;
        *)
            break
            ;;
    esac
done

[[ $# -eq 1 ]] || usage
KEY="$1"

if [[ -n "${DELTA_TEST_DOVECONF_TRIAL_SLEEP:-0}" && "${DELTA_TEST_DOVECONF_TRIAL_SLEEP:-0}" != 0 \
    && -n "$CONF" && "$CONF" == *dovecot-lim3-trial.* ]]; then
    sleep "$DELTA_TEST_DOVECONF_TRIAL_SLEEP"
fi

if [[ -z "$CONF" ]]; then
    if [[ -n "${DELTA_TEST_DOVECOT_CONF:-}" ]]; then
        CONF="$DELTA_TEST_DOVECOT_CONF"
    elif [[ -f /etc/dovecot/dovecot.conf ]]; then
        CONF="/etc/dovecot/dovecot.conf"
    else
        echo "doveconf_stub: no configuration file" >&2
        exit 2
    fi
fi

cfg_dir="$(dirname "$CONF")"
dovecot_etc="${DELTA_TEST_DOVECOT_ETC:-$cfg_dir}"

_collect_files() {
    local tree_base="$1"
    local -a files=()
    local main="${tree_base}/dovecot.conf"
    [[ -f "$main" ]] || return 1
    files+=("$main")
    if _conf_d_included "$main" "$tree_base"; then
        local f
        for f in "${tree_base}/conf.d/"*.conf; do
            [[ -f "$f" ]] || continue
            files+=("$f")
        done
    fi
    printf '%s\n' "${files[@]}"
}

_conf_d_included() {
    local main="$1"
    local tree_base="$2"
    local etc="${DELTA_TEST_DOVECOT_ETC:-$tree_base}"
    grep -qE '^[[:space:]]*!include(_try)?[[:space:]]+conf\.d/\*\.conf' "$main" 2>/dev/null && return 0
    grep -qF "!include ${etc}/conf.d/*.conf" "$main" 2>/dev/null && return 0
    grep -qF "!include_try ${etc}/conf.d/*.conf" "$main" 2>/dev/null
}

_lookup_protocol() {
    local file="$1"
    local protocol="$2"
    local key="$3"
    awk -v proto="$protocol" -v key="$key" '
        BEGIN { in_block = 0; depth = 0; val = "" }
        {
            if (in_block == 0 && $0 ~ ("^[[:space:]]*protocol[[:space:]]+" proto "[[:space:]]*\\{")) {
                in_block = 1
                depth = 1
                next
            }
            if (in_block == 1) {
                if ($0 !~ /^[[:space:]]*#/ && match($0, "^[[:space:]]*" key "[[:space:]]*=")) {
                    line = $0
                    sub("^[[:space:]]*" key "[[:space:]]*=[[:space:]]*", "", line)
                    gsub(/[[:space:]]+$/, "", line)
                    val = line
                }
                if ($0 ~ /\{/) depth++
                if ($0 ~ /\}/) {
                    depth--
                    if (depth == 0) in_block = 0
                }
            }
        }
        END { if (val != "") print val }
    ' "$file"
}

_lookup_global() {
    local file="$1"
    local key="$2"
    awk -v key="$key" '
        $0 !~ /^[[:space:]]*#/ && match($0, "^[[:space:]]*" key "[[:space:]]*=") {
            line = $0
            sub("^[[:space:]]*" key "[[:space:]]*=[[:space:]]*", "", line)
            gsub(/[[:space:]]+$/, "", line)
            val = line
        }
        END { if (val != "") print val }
    ' "$file"
}

resolve_value() {
    local key="$1"
    local file val last="" file_eff
    while IFS= read -r file; do
        [[ -n "$file" ]] || continue
        if [[ -n "$PROTOCOL" ]]; then
            val="$(_lookup_protocol "$file" "$PROTOCOL" "$key")"
            file_eff="$val"
            if [[ -z "$file_eff" ]]; then
                file_eff="$(_lookup_global "$file" "$key")"
            fi
            [[ -n "$file_eff" ]] && last="$file_eff"
        else
            val="$(_lookup_global "$file" "$key")"
            [[ -n "$val" ]] && last="$val"
        fi
    done < <(_collect_files "$cfg_dir")

    if [[ -z "$last" && "$KEY" == "quota_full_tempfail" && -n "$PROTOCOL" ]]; then
        last="no"
    fi

    if [[ -n "$last" ]]; then
        if [[ "$KEY" == "imap_max_line_length" && "$last" == "262144" ]]; then
            printf '%s' "256 k"
        else
            printf '%s' "$last"
        fi
        return 0
    fi
    return 1
}

val="$(resolve_value "$KEY" || true)"
if [[ -z "$val" ]]; then
    exit 1
fi
printf '%s\n' "$val"
exit 0