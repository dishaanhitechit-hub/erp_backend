#!/bin/bash
# Request limits for the ERP API in Nginx, against floods and scripts. Only the ERP: the limits are
# used inside its own "location /api/" block; the other apps on this server are not touched.
#
#   sudo bash erp-limits.sh test     count only: nobody is blocked, "would have blocked" goes to the log
#   sudo bash erp-limits.sh report   who went over a limit, how often
#   sudo bash erp-limits.sh block    really refuse (HTTP 429) what is over a limit
#   sudo bash erp-limits.sh off      remove everything again
#
# Every change is checked with "nginx -t" first. If that fails, all files are put back.
set -euo pipefail

NGINX_DIR="${NGINX_DIR:-/etc/nginx}"
LOG_DIR="${LOG_DIR:-/var/log/nginx}"
BACKUP_ROOT="${BACKUP_ROOT:-/root}"
ZONES="$NGINX_DIR/conf.d/erp-limits-zones.conf"
RULES="$NGINX_DIR/snippets/erp-limits.conf"
INCLUDE="include snippets/erp-limits.conf;"
ERP_PROXY='^[[:space:]]*proxy_pass http://(localhost|127[.]0[.]0[.]1):5000/;'

fail() { echo "STOPPED: $*" >&2; exit 1; }

site_file() {
    local f files="" n=0
    for f in "$NGINX_DIR"/sites-enabled/* "$NGINX_DIR"/conf.d/*.conf; do
        if [ -f "$f" ] && grep -qE "$ERP_PROXY" "$f"; then files="$f"; n=$((n + 1)); fi
    done
    [ "$n" -ne 0 ] || fail "the ERP's /api/ block was not found. Nothing was changed."
    [ "$n" -eq 1 ] || fail "the ERP's /api/ block is in several files. Nothing was changed."
    [ "$(grep -cE "$ERP_PROXY" "$files")" -eq 1 ] || fail "the ERP's /api/ block appears more than once. Nothing was changed."
    readlink -f "$files"            # the real file, not the shortcut in sites-enabled
}

write_files() {     # $1 = on (count only) | off (block)
    mkdir -p "$NGINX_DIR/conf.d" "$NGINX_DIR/snippets"
    cat > "$ZONES" <<'CONF'
# Written by erp-limits.sh. Defines the counters; they do nothing until a location uses them.

# one logged-in user = the signature at the end of their login token (empty: not counted here)
map $http_authorization $erp_limit_user {
    default "";
    "~\.(?<erp_token_end>[A-Za-z0-9_-]{43})$" $erp_token_end;
}
# requests without a login (login page, QR / print pages, scripts), per internet address
map $http_authorization $erp_limit_guest {
    default "";
    ""      $binary_remote_addr;
}
# login, OTP and reset requests, per internet address
map $uri $erp_limit_login {
    default "";
    "~^/api/auth/(login|forgot-password|verify-otp|reset-password)$" $binary_remote_addr;
}
# Sized for 50 busy people behind one address; people with a login count on their own as well.
limit_req_zone  $erp_limit_user     zone=erp_user:10m    rate=50r/s;
limit_req_zone  $binary_remote_addr zone=erp_address:10m rate=500r/s;
limit_req_zone  $erp_limit_guest    zone=erp_guest:10m   rate=30r/s;
limit_req_zone  $erp_limit_login    zone=erp_login:10m   rate=120r/m;
limit_conn_zone $binary_remote_addr zone=erp_open:10m;
CONF
    cat > "$RULES" <<CONF
# Written by erp-limits.sh. "burst" = how many may come at once before the rate counts.
limit_req zone=erp_user    burst=300  nodelay;
limit_req zone=erp_address burst=4000 nodelay;
limit_req zone=erp_guest   burst=300  nodelay;
limit_req zone=erp_login   burst=150  nodelay;
limit_req_status 429;
limit_req_dry_run $1;
limit_conn erp_open 1000;
limit_conn_status 429;
limit_conn_dry_run $1;
CONF
}

change() {          # $1 = test | block | off
    local site backup
    [ -n "${NGINX_TEST_RUN:-}" ] || [ "$(id -u)" -eq 0 ] || fail "run it with sudo"
    site=$(site_file)
    backup="$BACKUP_ROOT/erp-limits-backup-$(date +%Y%m%d-%H%M%S)-$$"
    mkdir -p "$backup"
    cp -p "$site" "$backup/site"
    [ -f "$ZONES" ] && cp -p "$ZONES" "$backup/zones"
    [ -f "$RULES" ] && cp -p "$RULES" "$backup/rules"

    # the line may be there from an earlier run: take it out, then put it back once if needed.
    # "cat >" keeps the file's owner and rights.
    grep -vF "$INCLUDE" "$backup/site" > "$backup/new"
    if [ "$1" = off ]; then
        rm -f "$ZONES" "$RULES"
    else
        write_files "$([ "$1" = test ] && echo on || echo off)"
        awk -v re="$ERP_PROXY" -v line="$INCLUDE" '$0 ~ re { match($0, /^[[:space:]]*/); print substr($0, 1, RLENGTH) line } { print }' \
            "$backup/new" > "$backup/new2"
        mv "$backup/new2" "$backup/new"
    fi
    cat "$backup/new" > "$site"

    if nginx -t 2> "$backup/check"; then
        systemctl reload nginx
        echo "Done: $1. The old files are in $backup"
    else
        cat "$backup/site" > "$site"
        if [ -f "$backup/zones" ]; then cp -p "$backup/zones" "$ZONES"; else rm -f "$ZONES"; fi
        if [ -f "$backup/rules" ]; then cp -p "$backup/rules" "$RULES"; else rm -f "$RULES"; fi
        cat "$backup/check" >&2
        fail "Nginx did not accept the change. Everything was put back; Nginx was not reloaded."
    fi
}

report() {
    local lines
    lines=$(for f in "$LOG_DIR"/error.log*; do zcat -f "$f" 2>/dev/null || true; done \
        | grep -E 'limiting (requests|connections)' | grep -E 'zone "erp_' || true)
    [ -n "$lines" ] || { echo "Nobody went over a limit."; return; }
    echo "times  limit         address"
    echo "$lines" | sed -E 's/.*zone "(erp_[a-z]+)".*client: ([^,]+),.*/\1 \2/' | sort | uniq -c | sort -rn | head -20
}

case "${1:-}" in
    test|block|off) change "$1" ;;
    report) report ;;
    *) sed -n '2,11p' "$0"; exit 1 ;;
esac
