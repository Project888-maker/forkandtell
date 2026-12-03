#!/usr/bin/env bash
# Install or update Fork & Tell on the server that already runs Hermes. Run as root from the repository:
#   bash deploy/install.sh
# It is safe to run again: it updates the code's dependencies and restarts the service.
# It reuses the model key and the Vercel token Hermes already has, and asks for nothing but a password.
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
HERMES_ENV="${HERMES_ENV:-/srv/hermes/.env}"
from_hermes() { grep -E "^$1=" "$HERMES_ENV" 2>/dev/null | tail -1 | cut -d= -f2- | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//'; }

echo "== Fork & Tell: installing in $DIR"
id forkandtell >/dev/null 2>&1 || useradd --system --home "$DIR" --shell /usr/sbin/nologin forkandtell

[ -x "$DIR/venv/bin/python" ] || python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"

if [ ! -f "$DIR/.env" ]; then
  PASSWORD="$(head -c 12 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 14)"
  umask 077
  cat > "$DIR/.env" <<ENV
APP_PASSWORD=$PASSWORD
ANYMODEL_API_KEY=$(from_hermes ANYMODEL_API_KEY)
VERCEL_TOKEN=$(from_hermes VERCEL_TOKEN)
BUILDS_PER_HOUR=40
DEPLOYS_PER_DAY=20
DATA_DIR=$DIR/data
HOST=127.0.0.1
PORT=8100
ENV
  echo "== Wrote $DIR/.env"
  NEW_PASSWORD="$PASSWORD"
fi
grep -q '^ANYMODEL_API_KEY=.\+' "$DIR/.env" || echo "!! ANYMODEL_API_KEY is empty in $DIR/.env: building will not work until you add it."
grep -q '^VERCEL_TOKEN=.\+' "$DIR/.env" || echo "!! VERCEL_TOKEN is empty in $DIR/.env: the Deploy button will be switched off until you add it."

mkdir -p "$DIR/data"
chown -R forkandtell:forkandtell "$DIR/data"
chown root:forkandtell "$DIR/.env" && chmod 640 "$DIR/.env"

sed "s#/srv/forkandtell#$DIR#g" "$DIR/deploy/forkandtell.service" > /etc/systemd/system/forkandtell.service
systemctl daemon-reload
systemctl enable -q forkandtell
systemctl restart forkandtell
sleep 2
curl -fsS http://127.0.0.1:8100/healthz >/dev/null && echo "== The service is running" || { echo "!! The service did not start. See: journalctl -u forkandtell -n 40"; exit 1; }

# nginx: add the /build/ location to the site that serves Hermes, once, and only if the result is valid.
SITE="$(grep -rlE 'proxy_pass +http://127\.0\.0\.1:8000' /etc/nginx/sites-enabled /etc/nginx/conf.d 2>/dev/null | head -1 || true)"
DOMAIN=""
if [ -n "$SITE" ]; then
  SITE="$(readlink -f "$SITE")"
  DOMAIN="$(grep -m1 -E '^\s*server_name' "$SITE" | awk '{print $2}' | tr -d ';')"
  cp "$DIR/deploy/nginx-forkandtell.conf" /etc/nginx/snippets/forkandtell.conf
  if ! grep -q 'snippets/forkandtell.conf' "$SITE"; then
    cp "$SITE" "$SITE.before-forkandtell"
    # Put the include just above the first "location / {" of the site.
    awk '!done && /^[[:space:]]*location[[:space:]]+\/[[:space:]]*\{/ { print "    include snippets/forkandtell.conf;"; done=1 } { print }' "$SITE.before-forkandtell" > "$SITE"
    if nginx -t 2>/dev/null; then systemctl reload nginx; echo "== nginx now serves it at /build/"
    else cp "$SITE.before-forkandtell" "$SITE"; echo "!! nginx refused the change, so it was undone. Add 'include snippets/forkandtell.conf;' to $SITE by hand."; fi
  else
    nginx -t 2>/dev/null && systemctl reload nginx
  fi
else
  echo "!! Could not find the nginx site that serves Hermes. Add deploy/nginx-forkandtell.conf to your site by hand."
fi

echo
echo "Done."
[ -n "$DOMAIN" ] && echo "Open:      https://$DOMAIN/build/"
[ -n "${NEW_PASSWORD:-}" ] && echo "Password:  $NEW_PASSWORD   (kept in $DIR/.env as APP_PASSWORD; change it there and restart)"
exit 0
