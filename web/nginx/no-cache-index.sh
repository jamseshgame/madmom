#!/usr/bin/env bash
# no-cache-index.sh — one-time fix for a box that is already provisioned.
#
# Adds the `location = /index.html` rule from beatmap.jamsesh.co.conf to the
# live nginx site, so browsers re-check the Studio page on every load and a
# redeploy shows up without a hard refresh. The live file is edited in place
# (not replaced by the repo's copy) because certbot has changed it since
# deploy.sh installed it. Fresh boxes get the rule from deploy.sh.
#
# Run it ON the droplet, as root:
#
#     bash /opt/madmom/web/nginx/no-cache-index.sh
#
# Safe to run twice. Keeps a backup in /root and puts it back if nginx
# rejects the result.
set -euo pipefail

DOMAIN="${1:-beatmap.jamsesh.co}"
CONF="/etc/nginx/sites-available/$DOMAIN"

[ -f "$CONF" ] || { echo "!! $CONF not found" >&2; exit 1; }
if grep -q 'location = /index.html' "$CONF"; then
    echo "Already applied — nothing to do."
    exit 0
fi
if ! grep -qE '^[ 	]*location / \{' "$CONF"; then
    echo "!! No 'location / {' block in $CONF — add the rule by hand." >&2
    exit 1
fi

BACKUP="/root/$DOMAIN.nginx.$(date +%Y%m%d%H%M%S).bak"
cp -p "$CONF" "$BACKUP"
NEW=$(mktemp)
trap 'rm -f "$NEW"' EXIT

# Insert the rule in front of every `location / {` (the HTTP→HTTPS server has none).
awk '
/^[ \t]*location \/ \{/ {
    indent = $0
    sub(/location.*$/, "", indent)
    print indent "# Re-check the page on every load, so a redeploy shows up without a hard refresh."
    print indent "location = /index.html {"
    print indent "    add_header Cache-Control \"no-cache\";"
    print indent "}"
    print ""
}
{ print }
' "$BACKUP" > "$NEW"
# Built in full first, so a failure above leaves the live file untouched.
cat "$NEW" > "$CONF"

if ! nginx -t; then
    cp -p "$BACKUP" "$CONF"
    echo "!! nginx rejected the change — restored $CONF from $BACKUP." >&2
    exit 1
fi
systemctl reload nginx

echo "Applied. Backup: $BACKUP"
# nginx drops add_header lines inherited from the server block once a location has its own.
if grep -v 'Cache-Control "no-cache"' "$CONF" | grep -qE '^[^#]*add_header'; then
    echo "Note: $CONF has other add_header lines. If any sit at server level (e.g. HSTS),"
    echo "      repeat them inside the new 'location = /index.html' block:"
    grep -nE '^[^#]*add_header' "$CONF" | grep -v 'Cache-Control "no-cache"' | sed 's/^/      /'
fi
printf 'Check:   '
curl -sI -m 10 "https://$DOMAIN/" | grep -i '^cache-control' || echo "<no Cache-Control header — check $CONF>"
