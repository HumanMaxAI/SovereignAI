#!/bin/sh
set -eu

: "${MINIO_ROOT_USER:?}" "${MINIO_ROOT_PASSWORD:?}" "${LF_S3_APP_USER:?}" "${LF_S3_APP_PASSWORD:?}"
export MC_CONFIG_DIR="${MC_CONFIG_DIR:-/tmp/mc}"
mkdir -p "$MC_CONFIG_DIR"

# Idempotently prepare the Langfuse bucket, restricted user and bucket policy.
# Root credentials are passed to mc only via the MC_HOST_local environment
# variable, and the application secret is fed over stdin, so neither password
# appears in mc command-line arguments, process lists or logs.
mc_local() {
    MC_HOST_local="http://${MINIO_ROOT_USER}:${MINIO_ROOT_PASSWORD}@lf-minio:9000" mc "$@"
}

# Work directory for decoded JSON values (which may contain newlines, spaces or
# shell metacharacters). It lives on /tmp tmpfs in the read-only init container.
WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/lf-minio-init.XXXXXX")
trap 'rm -rf -- "$WORK_DIR"' EXIT INT TERM HUP
PARSE_DIR=$WORK_DIR

# --- Minimal POSIX-shell JSON parser -------------------------------------
# The pinned MinIO image only ships coreutils, so `mc admin ... --json` output is
# parsed by this tokenizer instead of human-readable text. Strings are
# unescaped (including \uXXXX, surrogate pairs and UTF-8) into OUT, and array
# entries are stored as files so names containing newlines or other special
# characters are compared exactly and never split by shell word splitting.
TAB=$(printf '\tx'); TAB=${TAB%x}
LF=$(printf '\nx'); LF=${LF%x}
CR=$(printf '\rx'); CR=${CR%x}
BS=$(printf '\bx'); BS=${BS%x}
FF=$(printf '\fx'); FF=${FF%x}

j_fail() {
    printf 'Invalid MinIO JSON output: %s\n' "$1" >&2
    exit 1
}

j_skip_ws() {
    while [ -n "$J" ]; do
        CH=${J%"${J#?}"}
        case $CH in
            ' '|"$TAB"|"$LF"|"$CR") J=${J#?} ;;
            *) return 0 ;;
        esac
    done
}

j_hex4() {
    HEXVAL=0
    _i=0
    while [ "$_i" -lt 4 ]; do
        [ -n "$J" ] || j_fail "truncated unicode escape"
        _c=${J%"${J#?}"}
        J=${J#?}
        case $_c in
            0) _d=0 ;; 1) _d=1 ;; 2) _d=2 ;; 3) _d=3 ;; 4) _d=4 ;;
            5) _d=5 ;; 6) _d=6 ;; 7) _d=7 ;; 8) _d=8 ;; 9) _d=9 ;;
            a|A) _d=10 ;; b|B) _d=11 ;; c|C) _d=12 ;;
            d|D) _d=13 ;; e|E) _d=14 ;; f|F) _d=15 ;;
            *) j_fail "invalid unicode escape" ;;
        esac
        HEXVAL=$((HEXVAL * 16 + _d))
        _i=$((_i + 1))
    done
}

j_append_cp() {
    _cp=$1
    if [ "$_cp" -eq 0 ]; then
        j_fail "NUL character in JSON string"
    elif [ "$_cp" -lt 128 ]; then
        _oct=$(printf '%03o' "$_cp")
        _tmp=$(printf "\\$_oct"x)
        OUT=$OUT${_tmp%x}
    elif [ "$_cp" -lt 2048 ]; then
        _o1=$(printf '%03o' "$((192 + _cp / 64))")
        _o2=$(printf '%03o' "$((128 + _cp % 64))")
        _tmp=$(printf "\\$_o1\\$_o2"x)
        OUT=$OUT${_tmp%x}
    elif [ "$_cp" -lt 65536 ]; then
        _o1=$(printf '%03o' "$((224 + _cp / 4096))")
        _o2=$(printf '%03o' "$((128 + (_cp / 64) % 64))")
        _o3=$(printf '%03o' "$((128 + _cp % 64))")
        _tmp=$(printf "\\$_o1\\$_o2\\$_o3"x)
        OUT=$OUT${_tmp%x}
    else
        _o1=$(printf '%03o' "$((240 + _cp / 262144))")
        _o2=$(printf '%03o' "$((128 + (_cp / 4096) % 64))")
        _o3=$(printf '%03o' "$((128 + (_cp / 64) % 64))")
        _o4=$(printf '%03o' "$((128 + _cp % 64))")
        _tmp=$(printf "\\$_o1\\$_o2\\$_o3\\$_o4"x)
        OUT=$OUT${_tmp%x}
    fi
}

j_string() {
    case $J in
        '"'*) J=${J#?} ;;
        *) j_fail "expected string" ;;
    esac
    OUT=
    while :; do
        [ -n "$J" ] || j_fail "unterminated string"
        CH=${J%"${J#?}"}
        J=${J#?}
        case $CH in
            '"') return 0 ;;
            '\')
                [ -n "$J" ] || j_fail "truncated escape"
                _e=${J%"${J#?}"}
                J=${J#?}
                case $_e in
                    '"') OUT=$OUT'"' ;;
                    '\') OUT=$OUT'\' ;;
                    '/') OUT=$OUT'/' ;;
                    b) OUT=$OUT$BS ;;
                    f) OUT=$OUT$FF ;;
                    n) OUT=$OUT$LF ;;
                    r) OUT=$OUT$CR ;;
                    t) OUT=$OUT$TAB ;;
                    u)
                        j_hex4
                        _cp=$HEXVAL
                        if [ "$_cp" -ge 55296 ] && [ "$_cp" -le 56319 ]; then
                            case $J in
                                '\\u'*) J=${J#?}; J=${J#?} ;;
                                *) j_fail "unpaired high surrogate" ;;
                            esac
                            j_hex4
                            _lo=$HEXVAL
                            if [ "$_lo" -lt 56320 ] || [ "$_lo" -gt 57343 ]; then
                                j_fail "invalid low surrogate"
                            fi
                            _cp=$((65536 + (_cp - 55296) * 1024 + (_lo - 56320)))
                        elif [ "$_cp" -ge 56320 ] && [ "$_cp" -le 57343 ]; then
                            j_fail "unpaired low surrogate"
                        fi
                        j_append_cp "$_cp"
                        ;;
                    *) j_fail "invalid escape" ;;
                esac
                ;;
            *) OUT=$OUT$CH ;;
        esac
    done
}

j_skip_number() {
    while [ -n "$J" ]; do
        CH=${J%"${J#?}"}
        case $CH in
            [0-9]|.|e|E|+|-) J=${J#?} ;;
            *) return 0 ;;
        esac
    done
}

j_skip_value() {
    j_skip_ws
    [ -n "$J" ] || j_fail "unexpected end of input"
    _c=${J%"${J#?}"}
    case $_c in
        '"') j_string ;;
        '{') j_skip_object ;;
        '[') j_skip_array ;;
        t) case $J in true*) J=${J#true} ;; *) j_fail "invalid literal" ;; esac ;;
        f) case $J in false*) J=${J#false} ;; *) j_fail "invalid literal" ;; esac ;;
        n) case $J in null*) J=${J#null} ;; *) j_fail "invalid literal" ;; esac ;;
        -|[0-9]) j_skip_number ;;
        *) j_fail "unexpected value" ;;
    esac
}

j_skip_object() {
    J=${J#?}
    j_skip_ws
    case $J in
        '}'*) J=${J#?}; return 0 ;;
    esac
    while :; do
        j_skip_ws
        j_string
        j_skip_ws
        case $J in ':'*) J=${J#?} ;; *) j_fail "expected colon" ;; esac
        j_skip_value
        j_skip_ws
        _c=${J%"${J#?}"}
        case $_c in
            ',') J=${J#?} ;;
            '}') J=${J#?}; return 0 ;;
            *) j_fail "expected comma or brace" ;;
        esac
    done
}

j_skip_array() {
    J=${J#?}
    j_skip_ws
    case $J in
        ']'*) J=${J#?}; return 0 ;;
    esac
    while :; do
        j_skip_value
        j_skip_ws
        _c=${J%"${J#?}"}
        case $_c in
            ',') J=${J#?} ;;
            ']') J=${J#?}; return 0 ;;
            *) j_fail "expected comma or bracket" ;;
        esac
    done
}

j_store_item() {
    printf '%s' "$3" > "$PARSE_DIR/$1.$2"
}

load_item() {
    ITEM=$(cat "$1"; printf x)
    ITEM=${ITEM%x}
}

j_parse_string_array() {
    _field=$1
    case $J in '['*) J=${J#?} ;; *) j_fail "expected array" ;; esac
    _n=0
    j_skip_ws
    case $J in
        ']'*) J=${J#?} ;;
        *)
            while :; do
                j_skip_ws
                j_string
                _n=$((_n + 1))
                j_store_item "$_field" "$_n" "$OUT"
                j_skip_ws
                _c=${J%"${J#?}"}
                case $_c in
                    ',') J=${J#?} ;;
                    ']') J=${J#?}; break ;;
                    *) j_fail "expected comma or bracket" ;;
                esac
            done
            ;;
    esac
    case $_field in
        groups) GROUPS_N=$_n ;;
        members) MEMBERS_N=$_n ;;
    esac
}

j_parse_memberof() {
    case $J in '['*) J=${J#?} ;; *) j_fail "expected array" ;; esac
    _n=0
    j_skip_ws
    case $J in
        ']'*) J=${J#?} ;;
        *)
            while :; do
                j_skip_ws
                case $J in
                    '"'*)
                        j_string
                        _name=$OUT
                        ;;
                    '{'*)
                        J=${J#?}
                        _name=
                        _have_name=0
                        j_skip_ws
                        case $J in
                            '}'*) J=${J#?} ;;
                            *)
                                while :; do
                                    j_skip_ws
                                    j_string
                                    _key=$OUT
                                    j_skip_ws
                                    case $J in ':'*) J=${J#?} ;; *) j_fail "expected colon" ;; esac
                                    j_skip_ws
                                    case $_key in
                                        name)
                                            case $J in
                                                '"'*) j_string; _name=$OUT; _have_name=1 ;;
                                                *) j_skip_value; _have_name=0 ;;
                                            esac
                                            ;;
                                        *) j_skip_value ;;
                                    esac
                                    j_skip_ws
                                    _c=${J%"${J#?}"}
                                    case $_c in
                                        ',') J=${J#?} ;;
                                        '}') J=${J#?}; break ;;
                                        *) j_fail "expected comma or brace" ;;
                                    esac
                                done
                                ;;
                        esac
                        [ "$_have_name" = 1 ] || j_fail "memberOf entry without name"
                        ;;
                    *) j_fail "invalid memberOf entry" ;;
                esac
                _n=$((_n + 1))
                j_store_item memberof "$_n" "$_name"
                j_skip_ws
                _c=${J%"${J#?}"}
                case $_c in
                    ',') J=${J#?} ;;
                    ']') J=${J#?}; break ;;
                    *) j_fail "expected comma or bracket" ;;
                esac
            done
            ;;
    esac
    MEMBEROF_N=$_n
}

j_parse_root() {
    JSON_STATUS=
    JSON_POLICY_NAME=
    JSON_POLICY_SEEN=0
    JSON_GROUP_NAME=
    GROUPS_N=0
    MEMBERS_N=0
    MEMBEROF_N=0
    j_skip_ws
    case $J in '{'*) J=${J#?} ;; *) j_fail "expected object" ;; esac
    j_skip_ws
    case $J in
        '}'*) J=${J#?} ;;
        *)
            while :; do
                j_skip_ws
                j_string
                _key=$OUT
                j_skip_ws
                case $J in ':'*) J=${J#?} ;; *) j_fail "expected colon" ;; esac
                j_skip_ws
                case $_key in
                    status)
                        case $J in
                            '"'*) j_string; JSON_STATUS=$OUT ;;
                            *) j_skip_value; JSON_STATUS=INVALID ;;
                        esac
                        ;;
                    policyName)
                        case $J in
                            '"'*) j_string; JSON_POLICY_NAME=$OUT; JSON_POLICY_SEEN=1 ;;
                            null*) J=${J#null}; JSON_POLICY_NAME=; JSON_POLICY_SEEN=1 ;;
                            *) j_skip_value ;;
                        esac
                        ;;
                    groupName)
                        case $J in
                            '"'*) j_string; JSON_GROUP_NAME=$OUT ;;
                            *) j_skip_value ;;
                        esac
                        ;;
                    groups) j_parse_string_array groups ;;
                    members) j_parse_string_array members ;;
                    memberOf) j_parse_memberof ;;
                    *) j_skip_value ;;
                esac
                j_skip_ws
                _c=${J%"${J#?}"}
                case $_c in
                    ',') J=${J#?} ;;
                    '}') J=${J#?}; break ;;
                    *) j_fail "expected comma or brace" ;;
                esac
            done
            ;;
    esac
    j_skip_ws
    [ -z "$J" ] || j_fail "trailing data"
}
# --- End JSON parser -----------------------------------------------------

check_status() {
    case $JSON_STATUS in
        ''|success) ;;
        *) echo "MinIO admin API reported failure: $1" >&2; exit 1 ;;
    esac
}

fetch_user_info() {
    if ! _user_json=$(mc_local admin user info local "$LF_S3_APP_USER" --json); then
        echo "Failed to inspect MinIO user: $LF_S3_APP_USER" >&2
        exit 1
    fi
    J=$_user_json
    j_parse_root
    check_status "inspect user $LF_S3_APP_USER"
}

fetch_group_info() {
    if ! _group_json=$(mc_local admin group info local "$1" --json); then
        echo "Failed to inspect MinIO group: $1" >&2
        exit 1
    fi
    J=$_group_json
    j_parse_root
    check_status "inspect group $1"
}

group_contains_app_user() {
    _m=1
    while [ "$_m" -le "$MEMBERS_N" ]; do
        load_item "$PARSE_DIR/members.$_m"
        if [ "$ITEM" = "$LF_S3_APP_USER" ]; then
            return 0
        fi
        _m=$((_m + 1))
    done
    return 1
}

mc_local mb --ignore-existing local/langfuse >/dev/null
mc_local admin policy create local langfuse-rw /etc/sovereignai/lf-minio-policy.json >/dev/null
mc_local admin user add local >/dev/null <<EOF
${LF_S3_APP_USER}
${LF_S3_APP_PASSWORD}
EOF
mc_local admin policy attach local langfuse-rw --user "$LF_S3_APP_USER" >/dev/null

# AWS STS temporary credentials created through AssumeRole are not listed as
# ordinary access keys and survive a password update; `accesskey remove`
# cannot delete them. Revoke all of them on every run (the pinned mc version
# exits 0 when the user has no STS accounts).
mc_local admin accesskey sts-revoke local "$LF_S3_APP_USER" --all >/dev/null

# Direct policies on the application user must be exactly langfuse-rw. A former
# root could have attached consoleAdmin (or another policy) directly; detach
# every unexpected policy, keep/re-attach langfuse-rw, and fail if the final
# JSON state is not exactly {"policyName":"langfuse-rw"}.
_policy_round=0
while :; do
    _policy_round=$((_policy_round + 1))
    if [ "$_policy_round" -gt 6 ]; then
        echo "Unable to reduce direct MinIO policies for $LF_S3_APP_USER to langfuse-rw." >&2
        exit 1
    fi
    fetch_user_info
    _extra_policy=0
    _remaining=$JSON_POLICY_NAME
    while [ -n "$_remaining" ]; do
        case $_remaining in
            *,*) _policy=${_remaining%%,*}; _remaining=${_remaining#*,} ;;
            *) _policy=$_remaining; _remaining= ;;
        esac
        case $_policy in
            ''|langfuse-rw) ;;
            *)
                if ! mc_local admin policy detach local "$_policy" --user "$LF_S3_APP_USER" >/dev/null; then
                    echo "Failed to detach unexpected MinIO policy from $LF_S3_APP_USER: $_policy" >&2
                    exit 1
                fi
                echo "Detached unexpected MinIO policy from ${LF_S3_APP_USER}: ${_policy}" >&2
                _extra_policy=1
                ;;
        esac
    done
    if [ "$_extra_policy" = 0 ]; then
        if [ "$JSON_POLICY_NAME" = langfuse-rw ]; then
            break
        fi
        if ! mc_local admin policy attach local langfuse-rw --user "$LF_S3_APP_USER" >/dev/null; then
            echo "Failed to attach MinIO policy langfuse-rw to $LF_S3_APP_USER." >&2
            exit 1
        fi
        fetch_user_info
        if [ "$JSON_POLICY_NAME" != langfuse-rw ]; then
            echo "MinIO user $LF_S3_APP_USER direct policies are not exactly langfuse-rw." >&2
            exit 1
        fi
        break
    fi
done

# The restricted application user must not belong to any group. A former root
# could have added it to a group with consoleAdmin (or another policy); inspect
# group membership from JSON, remove every unexpected membership idempotently,
# and report the group names on stderr without credentials. Any failure to
# inspect or remove (including unknown/special group names) exits non-zero.
if ! _groups_json=$(mc_local admin group ls local --json); then
    echo "Failed to list MinIO groups." >&2
    exit 1
fi
J=$_groups_json
j_parse_root
check_status "list groups"
_groups_count=$GROUPS_N
_group_index=1
while [ "$_group_index" -le "$_groups_count" ]; do
    load_item "$PARSE_DIR/groups.$_group_index"
    _group=$ITEM
    _group_index=$((_group_index + 1))
    fetch_group_info "$_group"
    if group_contains_app_user; then
        if ! mc_local admin group rm local "$_group" "$LF_S3_APP_USER" >/dev/null; then
            echo "Failed to remove ${LF_S3_APP_USER} from unexpected MinIO group: ${_group}" >&2
            exit 1
        fi
        echo "Removed ${LF_S3_APP_USER} from unexpected MinIO group: ${_group}" >&2
        fetch_group_info "$_group"
        if group_contains_app_user; then
            echo "MinIO user ${LF_S3_APP_USER} still belongs to group: ${_group}" >&2
            exit 1
        fi
    fi
done

# Final assertion: exact direct policy set and no group memberships.
fetch_user_info
if [ "$JSON_POLICY_NAME" != langfuse-rw ]; then
    echo "MinIO user $LF_S3_APP_USER direct policies are not exactly langfuse-rw." >&2
    exit 1
fi
if [ "$MEMBEROF_N" -ne 0 ]; then
    echo "MinIO user $LF_S3_APP_USER still belongs to an unexpected MinIO group." >&2
    exit 1
fi
