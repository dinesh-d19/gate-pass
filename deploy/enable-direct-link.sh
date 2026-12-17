#!/usr/bin/env bash
# Give every public app a second, fast public address that does not go
# through Tailscale's entry point in Tokyo.
#
#   sudo deploy/enable-direct-link.sh          # set up / repair (safe to re-run)
#   sudo deploy/enable-direct-link.sh --off    # take it away again
#   deploy/enable-office-link.sh --status      # check it (and everything else)
#
# WHY
# ---------------------------------------------------------------------------
# The Tailscale links (gatepass/fz-service.<tailnet>.ts.net) reach this
# server through Tailscale's Funnel entry point in Tokyo. Since 17-10-2026 the
# office line's route there has been failing: on 26-10-2026 every click took
# 12-15s from anywhere in the world while the server answered in 3ms, and the
# office router's DNS — which would have kept the office off that route —
# cannot be changed.
#
# The office line has a real public IP, and the router forwards ports when
# asked to (NAT-PMP). So the apps can be reached on that IP directly:
#   0.04s from Mumbai, 0.04s from inside the office, ~0.3s from Europe.
#
# WHAT IT SETS UP
#   * a free DuckDNS name, <name>.duckdns.org, kept pointing at the office IP;
#     each Tailscale name gets a direct twin under it:
#         gatepass.<tailnet>.ts.net    ->  gatepass.<name>.duckdns.org
#         fz-service.<tailnet>.ts.net  ->  fz-service.<name>.duckdns.org
#     on the same ports (Gate Pass 443, FanIQ 8443, MailStream 10000, ...)
#   * the router forwarding those ports (and 80, for the certificate) here,
#     renewed every 2 minutes by gate-pass-direct-link.timer, which also
#     tells DuckDNS if the office IP ever changes
#   * a Let's Encrypt certificate for the names (certbot renews it itself)
#   * the apps told to accept the new names
#
# The Tailscale links keep working exactly as before, as a fallback.
#
# NEEDS, once: a DuckDNS account (free — https://www.duckdns.org, sign in with
# Google), one name added there, and its token. The script asks for both the
# first time and keeps them in /etc/gate-pass/duckdns.env (root only).

set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONF=/etc/gate-pass
ENVF="$CONF/duckdns.env"
TLS_DIR="$CONF/tailnet-tls"
ACME_ROOT=/var/www/gate-pass-acme
CERT_NAME=gate-pass-direct
MODE="${1:-}"

say()  { printf "\n\033[1m==> %s\033[0m\n" "$*"; }
note() { printf "    %s\n" "$*"; }
die()  { printf "\n\033[31mERROR: %s\033[0m\n" "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run with sudo"
case "$MODE" in ""|--off) ;; *) die "unknown option: $MODE" ;; esac
[ -f "$TLS_DIR/name" ] || die "the office path is not set up — run sudo $APP_DIR/deploy/enable-office-link.sh first"

if [ "$MODE" = "--off" ]; then
    say "Removing the direct link"
    python3 "$APP_DIR/deploy/direct-link-keepalive.py" --remove
    systemctl disable --now gate-pass-direct-link.timer >/dev/null 2>&1
    rm -f /etc/systemd/system/gate-pass-direct-link.service /etc/systemd/system/gate-pass-direct-link.timer
    systemctl daemon-reload
    rm -f "$CONF/direct-name" "$CONF/direct-names" "$CONF/direct-ports"
    "$APP_DIR/deploy/enable-office-link.sh" --renew >/dev/null || die "could not re-render nginx"
    note "off. The DuckDNS name, its token and the certificate are kept, so"
    note "re-running this script turns it straight back on."
    exit 0
fi

# Adds VALUE to the comma-separated KEY=... line of an env file, if that line
# exists and does not have it yet. Returns 0 only when the file changed.
add_to_list() {
    local file="$1" key="$2" value="$3"
    [ -f "$file" ] && grep -qE "^$key=" "$file" || return 1
    python3 - "$file" "$key" "$value" <<'PY'
import sys
path, key, value = sys.argv[1:]
lines = open(path).read().split("\n")
for i, line in enumerate(lines):
    if line.startswith(key + "="):
        raw = line[len(key) + 1:]
        quote = raw[:1] if raw[:1] in "\"'" and raw.endswith(raw[:1]) and len(raw) > 1 else ""
        inner = raw[1:-1] if quote else raw
        items = [x.strip() for x in inner.split(",") if x.strip()]
        if value in items:
            sys.exit(1)
        items.append(value)
        lines[i] = f"{key}={quote}{','.join(items)}{quote}"
        break
else:
    sys.exit(1)
open(path, "w").write("\n".join(lines))
PY
}

# ----------------------------------------------------------------- DuckDNS --
say "DuckDNS"
if [ ! -s "$ENVF" ]; then
    cat <<'HOW'
    Needed once. On any computer or phone:
      1. Open https://www.duckdns.org and sign in (Google is fine).
      2. Under "domains", type a name (e.g. acme-office) and press "add domain".
      3. Copy the "token" shown at the top of that page.
HOW
    read -r -p "    The name you added (the part before .duckdns.org): " sub
    read -r -s -p "    The token (it will not be shown): " tok; echo
    sub="$(echo "$sub" | tr 'A-Z' 'a-z' | sed 's/\.duckdns\.org$//' | tr -d '[:space:]')"
    tok="$(echo "$tok" | tr -d '[:space:]')"
    [[ "$sub" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || die "'$sub' is not a DuckDNS name"
    [[ "$tok" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] \
        || die "that does not look like a DuckDNS token (8-4-4-4-12 letters and digits)"
    mkdir -p "$CONF"
    (umask 077; printf 'DUCKDNS_NAME=%s\nDUCKDNS_TOKEN=%s\n' "$sub" "$tok" > "$ENVF")
fi
chmod 600 "$ENVF"
SUB="$(sed -n 's/^DUCKDNS_NAME=//p' "$ENVF")"
BASE="$SUB.duckdns.org"
printf '%s\n' "$BASE" > "$CONF/direct-name"
note "$BASE (token kept in $ENVF, root only)"

# ------------------------------------------------- port 80 + names to use --
say "nginx: the certificate check on port 80"
mkdir -p "$ACME_ROOT" && chmod 755 "$ACME_ROOT"
"$APP_DIR/deploy/enable-office-link.sh" --renew >/dev/null || die "enable-office-link.sh --renew failed"
[ -s "$CONF/direct-names" ] || die "no public names were found to give a direct address to"
NAMES="$(cat "$CONF/direct-names")"
note "names: $(echo $NAMES)"
note "ports: $(cat "$CONF/direct-ports")"

# ----------------------------------------------------- router + DuckDNS --
say "Router ports and DuckDNS"
for unit in gate-pass-direct-link.service gate-pass-direct-link.timer; do
    sed "s|__APP_DIR__|$APP_DIR|g" "$APP_DIR/deploy/$unit" > "/etc/systemd/system/$unit" \
        || die "could not write $unit"
done
systemctl daemon-reload
python3 "$APP_DIR/deploy/direct-link-keepalive.py" || die "the router or DuckDNS refused — see above"
systemctl enable --now gate-pass-direct-link.timer >/dev/null 2>&1 || die "could not start the keepalive timer"
PUB="$(python3 -c "import json;print(json.load(open('$CONF/direct-link.state.json'))['ip'])")"
for alias in $NAMES; do
    for _ in $(seq 1 24); do
        [ "$(dig +short @1.1.1.1 "$alias" A 2>/dev/null | head -1)" = "$PUB" ] && break
        sleep 5
    done
    [ "$(dig +short @1.1.1.1 "$alias" A 2>/dev/null | head -1)" = "$PUB" ] \
        || die "$alias does not resolve to $PUB yet — wait a minute and re-run"
    note "$alias -> $PUB"
done

# ------------------------------------------------------------ certificate --
say "Let's Encrypt certificate"
if ! command -v certbot >/dev/null 2>&1; then
    apt-get install -y -qq certbot >/dev/null || die "could not install certbot"
fi
args=()
for alias in $NAMES; do args+=(-d "$alias"); done
certbot certonly --webroot -w "$ACME_ROOT" --cert-name "$CERT_NAME" "${args[@]}" \
    --non-interactive --agree-tos --register-unsafely-without-email \
    --expand --keep-until-expiring --deploy-hook "systemctl reload nginx" \
    || die "Let's Encrypt could not issue the certificate — see above.
       Most often: port 80 is not reaching this server from outside."
note "issued; certbot renews it by itself (systemctl list-timers certbot)"

say "nginx: the direct names"
"$APP_DIR/deploy/enable-office-link.sh" --renew >/dev/null || die "enable-office-link.sh --renew failed"
note "done"

# ----------------------------------------------------------------- apps ----
say "The apps: accept the new names"
OWN="$(cat "$TLS_DIR/name")"
GP_ALIAS="${OWN%%.*}.$BASE"
if add_to_list /opt/gate-pass/.env GATE_PASS_MAILSTREAM_HOSTS "$GP_ALIAS"; then
    systemctl restart gate-pass && note "Gate Pass: MailStream link follows $GP_ALIAS"
fi
if add_to_list /opt/mailstream/.env MAILSTREAM_ALLOWED_HOSTS "$GP_ALIAS"; then
    systemctl restart mailstream && note "MailStream: sign-in goes back to $GP_ALIAS"
fi
# Apps in Docker with their own Tailscale node (the service app): Django
# refuses a Host it was not told about, and a form posted from an origin it
# does not trust.
while read -r name c sock project; do
    [ -n "$name" ] || continue
    alias="${name%%.*}.$BASE"
    wd="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$c" 2>/dev/null)"
    [ -n "$wd" ] && [ -f "$wd/.env" ] || continue
    changed=0
    add_to_list "$wd/.env" DJANGO_ALLOWED_HOSTS "$alias" && changed=1
    add_to_list "$wd/.env" DJANGO_CSRF_TRUSTED_ORIGINS "https://$alias" && changed=1
    if [ "$changed" = 1 ]; then
        owner="$(stat -c %U "$wd")"
        (cd "$wd" && sudo -u "$owner" docker compose up -d >/dev/null 2>&1) \
            && note "$project: accepts $alias (containers refreshed)" \
            || note "WARNING: $project did not restart cleanly — cd $wd && docker compose up -d"
    fi
done < "$TLS_DIR/nodes"
sleep 5

# --------------------------------------------------------------- firewall --
say "Firewall: the same ports"
# The router forwarding a port is no use if this server then drops it. Allowed
# whether ufw is on or off — a rule added while it is off is kept. On
# 30-10-2026 ufw was switched on with 80/443 only and MailStream (:10000) and
# FanIQ (:8443) went dark here and on the office address alike.
if command -v ufw >/dev/null 2>&1; then
    for port in $(cat "$CONF/direct-ports"); do
        ufw allow "$port/tcp" comment 'Gate Pass direct link' >/dev/null || die "ufw would not allow port $port"
    done
    note "allowed: $(cat "$CONF/direct-ports") ($(ufw status | head -1 | sed 's/Status: //'))"
else
    note "ufw is not installed — nothing to change"
fi

# --------------------------------------------------------------- checking --
say "Checking, through the office's public IP as the internet sees it"
bad=0
while read -r alias port; do
    [ -n "$alias" ] || continue
    r="$(curl -s -o /dev/null --max-time 15 -w '%{http_code} %{time_total}' \
              --resolve "$alias:$port:$PUB" "https://$alias:$port/")"
    read -r code total <<< "$r"
    case "$code" in
        2*|3*|401|403|404) note "OK    https://$alias$([ "$port" = 443 ] || echo ":$port") -> $code in ${total}s" ;;
        *) note "FAIL  https://$alias:$port -> '${code:-no answer}'"; bad=1 ;;
    esac
done <<< "$(awk '/^[ \t]*listen /{split($2,a,":"); p=a[2]+0} /^[ \t]*server_name /{n=$2; sub(";","",n); if (p) print n, p}' \
              /etc/nginx/sites-available/zz-gate-pass-office-link | grep -F -f "$CONF/direct-names")"

cat <<DONE

    ------------------------------------------------------------------
    The fast links — same apps, same accounts, no Tokyo:

$(for alias in $NAMES; do echo "        https://$alias"; done)
    (MailStream and FanIQ on the same ports as before: :10000, :8443)

    They work everywhere: in the office, at home, on phones.
    The ts.net links still work as a fallback.

    Check any time:  $APP_DIR/deploy/enable-office-link.sh --status
    ------------------------------------------------------------------

DONE
[ "$bad" = 0 ]
