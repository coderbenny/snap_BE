#!/usr/bin/env bash
# Install nginx/nginx.conf (a template) as the API's nginx site. Run by the
# deploy workflow with API_DOMAIN set; safe to run by hand on the server.
#
# It only ever writes the one file in sites-enabled that serves that domain.
#
# It replaces the live file only if that file is the one it installed last time,
# so a config edited on the server is never silently overwritten. Once, after
# comparing the two files yourself:
#
#   ./scripts/apply-nginx.sh --replace
#
# A config that fails `nginx -t` or will not reload is rolled back.
# Deploy logs can be public: print no file contents, server paths or nginx
# output (which can name other sites).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TEMPLATE="$ROOT/nginx/nginx.conf"
SRC="$ROOT/nginx/.rendered.conf"
STATE="$ROOT/nginx/.installed.sha256"
# Never inside /etc/nginx: a copy in sites-enabled would load as a second site.
BACKUPS="$ROOT/nginx/backups"
SITES="${NGINX_SITES:-/etc/nginx/sites-enabled}"

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo -n"

fail() { echo "ERROR: nginx config NOT updated: $*" >&2; exit 1; }
sha() { sha256sum "$1" | cut -d' ' -f1; }

[ -f "$TEMPLATE" ] || fail "nginx/nginx.conf is missing"

# Remembered on the server so a run by hand does not need the variable.
DOMAIN="${API_DOMAIN:-$(cat "$ROOT/nginx/.domain" 2>/dev/null || true)}"
[[ "$DOMAIN" =~ ^[A-Za-z0-9.-]+$ ]] || fail "API_DOMAIN is not set or is not a domain name"
echo "$DOMAIN" > "$ROOT/nginx/.domain"
sed "s/__API_DOMAIN__/$DOMAIN/g" "$TEMPLATE" > "$SRC"

found=()
for f in "$SITES"/*; do
  [ -f "$f" ] || continue
  if awk -v d="$DOMAIN" '$1 == "server_name" { for (i = 2; i <= NF; i++) { n = $i; sub(/;$/, "", n); if (n == d) hit = 1 } } END { exit !hit }' "$f"; then
    found+=("$f")
  fi
done
[ "${#found[@]}" -eq 1 ] || fail "expected one enabled site serving the API domain, found ${#found[@]}"
LIVE="$(readlink -f "${found[0]}")"
echo "$LIVE" > "$ROOT/nginx/.live-path"

if cmp -s "$SRC" "$LIVE"; then
  sha "$SRC" > "$STATE"
  echo "nginx config unchanged"
  exit 0
fi

if [ "${1:-}" != "--replace" ]; then
  if [ ! -f "$STATE" ] || [ "$(sha "$LIVE")" != "$(cat "$STATE")" ]; then
    fail "the live site file was not installed by this script (first run, or edited on the server).
  On the server, from the deploy folder:  diff \"\$(cat nginx/.live-path)\" nginx/.rendered.conf
  Move anything you want to keep into the repo, then:  ./scripts/apply-nginx.sh --replace"
  fi
fi

$SUDO true 2>/dev/null || fail "this user needs passwordless sudo (or run as root)"

mkdir -p "$BACKUPS"
BACKUP="$BACKUPS/$(basename "$LIVE").$(date -u +%Y%m%d%H%M%S)"
cp "$LIVE" "$BACKUP"
restore() { $SUDO cp "$BACKUP" "$LIVE"; }

$SUDO cp "$SRC" "$LIVE"
if ! $SUDO nginx -t >/dev/null 2>&1; then
  restore
  fail "nginx -t rejected the new config; previous one restored (run nginx -t on the server)"
fi
if ! $SUDO nginx -s reload >/dev/null 2>&1; then
  restore
  fail "nginx would not reload; previous config restored"
fi

sha "$SRC" > "$STATE"
echo "nginx config updated and reloaded (previous copy kept in nginx/backups)"
