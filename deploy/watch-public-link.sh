#!/usr/bin/env bash
# Is the public link actually reachable BY SOMEBODY WITHOUT TAILSCALE, and put
# it back if it is not.
#
#   sudo deploy/watch-public-link.sh           # check once, repair if broken
#   sudo deploy/watch-public-link.sh --check   # check only, change nothing
#   sudo deploy/watch-public-link.sh --report   # how slow has it been, in numbers
#   sudo deploy/watch-public-link.sh --install # run it every minute for ever
#
# WHY THIS EXISTS
# ---------------------------------------------------------------------------
# The link has gone down twice, and both times it looked perfectly healthy from
# the office. That is not bad luck, it is the shape of the problem:
#
#   * `tailscale serve status` prints the entry, correct and marked public,
#     while the ingress is refusing to serve it.
#   * Opening the URL from any machine on the tailnet WORKS, because MagicDNS
#     resolves the name to the tailnet address and never touches the public
#     path at all.
#
# So the only check worth running is the one this does: resolve the name on
# PUBLIC DNS, force curl at that address, and see what a laptop in a warehouse
# with no Tailscale would actually get. Checking it any other way is how a dead
# link stays up on the board for a week.
#
# WHAT IT REPAIRS
# The failure mode seen both times is a serve config carrying entries for
# hostnames this node no longer answers to, which the ingress cannot make sense
# of. clean-tailnet-serve.sh --fix rebuilds it from the current name; this
# calls that, then re-checks from the outside before claiming success.

set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FRONT_DOOR="http://127.0.0.1:8091"
MODE="${1:-}"

log()  { printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
die()  { log "ERROR: $*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run with sudo"

# ---------------------------------------------------------------- install ----
if [ "$MODE" = "--install" ]; then
    # Rendered from template files beside this script, not written inline.
    # A systemd unit body sitting in a shell heredoc is what broke install.sh:
    # one careless edit matched the delimiter on the opening line, and thirty
    # lines of unit file became shell commands. Keeping the bodies in their own
    # files means there is nothing here to orphan.
    for unit in gate-pass-linkwatch.service gate-pass-linkwatch.timer; do
        [ -f "$APP_DIR/deploy/$unit" ] || die "missing $APP_DIR/deploy/$unit"
        sed "s|__APP_DIR__|$APP_DIR|g" "$APP_DIR/deploy/$unit" \
            > "/etc/systemd/system/$unit" || die "could not write $unit"
    done

    # The measurement log grows at ~3000 lines a day, so it rotates.
    if [ -d /etc/logrotate.d ]; then
        cp "$APP_DIR/deploy/gate-pass-linkwatch.logrotate" \
           /etc/logrotate.d/gate-pass-linkwatch 2>/dev/null \
          && log "log rotation installed"
    fi

    systemctl daemon-reload
    systemctl enable --now gate-pass-linkwatch.timer
    log "installed — checking every minute"
    log "  sudo $0 --report          how slow it has actually been"
    log "  journalctl -u gate-pass-linkwatch -f     to watch it"
    log "  systemctl list-timers gate-pass-linkwatch"
    exit 0
fi

# ------------------------------------------------------------------ report ---
if [ "$MODE" = "--report" ]; then
    LOG="/var/log/gate-pass-linkwatch.tsv"
    [ -f "$LOG" ] || die "no measurements yet at $LOG"
    printf "\n  Public link, as a browser would experience it\n"
    printf "  %s\n\n" "------------------------------------------------------"
    awk -F'\t' '
        { n++; total += $6; if ($6 > max) { max = $6; when = $1 }
          if ($3 !~ /^(200|301|302|401|403)$/) { failed++; if ($4 + 0 == 0) noroute++ }
          else if ($6 > 3) slow++
          if ($1 >= start) {} }
        END {
            if (n == 0) { print "  nothing recorded yet"; exit }
            printf "  probes            %d\n", n
            printf "  timed out         %d  (%.1f%%)\n", failed, failed * 100 / n
            printf "    of which no connection to the relay at all  %d\n", noroute
            printf "    (that is the route from this line, not the server)\n"
            printf "  slow, over 3s     %d  (%.1f%%)\n", slow, slow * 100 / n
            printf "  average           %.2fs\n", total / n
            printf "  worst             %.2fs  at %s\n", max, when
        }' "$LOG"
    printf "\n  Slowest 8 probes:\n"
    sort -t"$(printf '\t')" -k6 -rn "$LOG" 2>/dev/null | head -8 \
      | awk -F'\t' '{printf "    %s  %-16s %s  %ss (TLS %ss)\n", $1, $2, $3, $6, $5}'
    printf "\n"
    exit 0
fi

# ------------------------------------------------------------------ check ----
read_name() {
    tailscale status --json 2>/dev/null \
      | python3 -c 'import json,sys; print((json.load(sys.stdin).get("Self") or {}).get("DNSName","").rstrip("."))' 2>/dev/null
}

NAME="$(read_name)"
if [ -z "$NAME" ]; then
    # tailscaled itself is not answering. Worth one restart before giving up:
    # it is a daemon like any other, it can die, and when it does the public
    # link is gone with it. Giving up here would mean the watchdog goes quiet
    # in exactly the situation it exists for.
    log "tailscaled is not answering — restarting it"
    systemctl restart tailscaled >/dev/null 2>&1
    sleep 10
    NAME="$(read_name)"
fi
[ -n "$NAME" ] || die "tailscaled is still not answering after a restart — this needs a person"

# The slow fuse, checked before anything else because it is the one failure
# here that nothing on this machine can repair.
#
# A Tailscale node key expires — 180 days by default. When it does, this
# machine drops off the tailnet, Funnel stops, and the public link dies. There
# is no warning, it happens months after anyone last touched the setup, and the
# repair below cannot fix it: re-authenticating needs a person and the admin
# console. So it gets said loudly, and early, while there is still time to do
# the one-click fix:
#
#   Tailscale admin console -> Machines -> this machine -> ... -> Disable key expiry
#
# That is the correct setting for a server that is meant to stay reachable.
EXPIRY_DAYS="$(tailscale status --json 2>/dev/null | python3 -c '
import json, sys
from datetime import datetime, timezone
self_ = (json.load(sys.stdin).get("Self") or {})
raw = self_.get("KeyExpiry")
if not raw:
    print("never")                      # expiry disabled, which is what we want
else:
    when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    print((when - datetime.now(timezone.utc)).days)
' 2>/dev/null)"

case "$EXPIRY_DAYS" in
    never|"")   [ "$EXPIRY_DAYS" = "never" ] && log "key expiry is disabled — good, the link cannot die that way" ;;
    *)
        if [ "$EXPIRY_DAYS" -lt 0 ] 2>/dev/null; then
            log "THE NODE KEY HAS EXPIRED. The link is down and no script can fix it."
            log "  Tailscale admin console -> Machines -> $NAME -> Disable key expiry,"
            log "  then on this server:  sudo tailscale up"
        elif [ "$EXPIRY_DAYS" -lt 90 ] 2>/dev/null; then
            log "WARNING: the node key expires in ${EXPIRY_DAYS} days. When it does, the"
            log "  public link stops and this watchdog CANNOT repair it. Fix it now:"
            log "  admin console -> Machines -> $NAME -> ... -> Disable key expiry"
        fi
        ;;
esac

# PUBLIC dns, deliberately. The system resolver here is MagicDNS, which would
# hand back the tailnet address and make a dead public link look alive.
ADDRS="$(dig +short @1.1.1.1 "$NAME" A 2>/dev/null | grep -E '^[0-9.]+$' | head -4)"
[ -n "$ADDRS" ] || die "$NAME does not resolve on public DNS — Funnel is not published at all"

# How long a person actually waits. Chrome gives up well before the 20 seconds
# this used to allow, so a request that took twelve was recorded as "OK" while
# the operator was looking at ERR_TIMED_OUT. A check that is more patient than
# the browser it is standing in for reports health that nobody experiences.
BROWSER_PATIENCE=8
# Past this it still completes, but the page feels broken and people reload —
# worth recording, because the pattern over days is the evidence for whether
# this is getting worse.
SLOW_SECONDS=3
LATENCY_LOG="/var/log/gate-pass-linkwatch.tsv"

probe() {
    # code<TAB>connect<TAB>tls<TAB>total, so a stall can be attributed. A slow
    # TLS handshake with a fast connect means the ingress path is the problem,
    # not the network reaching it — which is the distinction that says whether
    # anything on this machine could possibly help.
    local ip="$1"
    curl -s -o /dev/null --max-time "$BROWSER_PATIENCE" \
         -w '%{http_code}\t%{time_connect}\t%{time_appconnect}\t%{time_total}' \
         --resolve "$NAME:443:$ip" "https://$NAME/login" 2>/dev/null
}

reachable=0
connected=0     # did ANY probe get as far as a TCP connection to the relay?
for ip in $ADDRS; do
    IFS=$'\t' read -r code conn tls total <<< "$(probe "$ip")"
    total="${total:-0}"
    awk "BEGIN{exit !(${conn:-0} > 0)}" 2>/dev/null && connected=1

    # One line per probe, kept so "it was slow again this afternoon" can be
    # answered with numbers instead of an impression.
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$(date -Iseconds)" "$ip" \
        "${code:-0}" "${conn:-0}" "${tls:-0}" "$total" >> "$LATENCY_LOG" 2>/dev/null

    case "$code" in
        200|301|302|401|403)
            reachable=1
            if awk "BEGIN{exit !($total > $SLOW_SECONDS)}" 2>/dev/null; then
                log "SLOW via $ip -> $code in ${total}s (connect ${conn}s, TLS ${tls}s)"
                log "  a browser may already have given up; the TLS handshake crosses"
                log "  to the Funnel ingress and back on every new connection"
            else
                log "OK   via $ip -> $code in ${total}s"
            fi
            ;;
        *)  log "DOWN via $ip -> ${code:-no answer within ${BROWSER_PATIENCE}s} (connect ${conn:-?}s, TLS ${tls:-?}s)" ;;
    esac
done

if [ "$reachable" = "1" ]; then
    log "the public link is reachable without Tailscale"
    exit 0
fi

# Every probe failed. The relay is out on the internet, so a probe that fails
# is as likely to be about the road from here (this server sits on the office
# line, which on 17-10-2026 stopped reaching the relay while the link worked
# everywhere else) as about anything this machine publishes.
#
# Rebuilding the serve config is the repair for ONE fault: a config that is
# missing or wrong. It is not a repair for a slow or unreachable relay — and
# it is far from harmless: every rebuild switches Funnel off and on, and
# tailscaled then drops ALL traffic ("invalid packet filter ... rejecting all
# packets") until the new config settles. On 26-10-2026 a relay that the
# office line half-reached (one probe connected, then stalled) made this
# rebuild 18 times in a morning, cutting off every phone and remote PC each
# time, which is what "the server is very slow / site can't be reached" was.
#
# So: if the funnel is published as expected and the front door answers,
# the config is fine and is NEVER touched, whatever the probes say.
published=0
tailscale funnel status 2>/dev/null | grep -q "https://$NAME (Funnel on)" \
    && tailscale funnel status 2>/dev/null | grep -q "proxy $FRONT_DOOR" \
    && published=1
door="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$FRONT_DOOR/login" 2>/dev/null)"
if [ "$published" = "1" ] && [ "$door" = "200" ]; then
    if [ "$connected" = "0" ]; then
        log "CANNOT TEST FROM HERE — not a fault on this server, nothing repaired."
        log "  This server's internet line cannot open a connection to Tailscale's"
        log "  relay ($(echo $ADDRS | tr ' ' ',')). That is the office ISP's route to the"
        log "  relay; office PCs using this server for DNS are not affected."
    else
        log "SLOW / FAILING via the relay — not a fault on this server, nothing repaired."
        log "  The funnel is published and the front door answers, so the config is"
        log "  fine. Rebuilding it would cut everyone off for nothing."
    fi
    exit 2
fi
[ "$published" = "1" ] || log "the funnel for $NAME is not published as expected"
[ "$door" = "200" ]    || log "the front door $FRONT_DOOR/login answered '${door:-nothing}'"

log "NOT reachable from outside — every public address failed"
[ "$MODE" = "--check" ] && { log "--check given, nothing repaired"; exit 1; }

# ----------------------------------------------------------------- repair ----
# At most once per half hour. A repair that does not help will not help a
# minute later either, and each one interrupts the link for everyone.
STAMP="${GATE_PASS_LINKWATCH_STAMP:-/run/gate-pass-linkwatch.last-repair}"
if [ -f "$STAMP" ] && [ $(( $(date +%s) - $(stat -c %Y "$STAMP") )) -lt 1800 ]; then
    log "a repair already ran in the last 30 minutes — not repeating it yet"
    exit 1
fi
touch "$STAMP" 2>/dev/null
log "repairing: rebuilding the serve config for $NAME"
"$APP_DIR/deploy/clean-tailnet-serve.sh" --fix >/dev/null 2>&1 \
    || log "the rebuild reported a problem, re-checking anyway"

# Re-publish explicitly, in case there was nothing left to rebuild from.
tailscale funnel --bg --https=443 "$FRONT_DOOR" >/dev/null 2>&1 \
    || log "could not re-publish the funnel"

sleep 10
ADDRS="$(dig +short @1.1.1.1 "$NAME" A 2>/dev/null | grep -E '^[0-9.]+$' | head -4)"
for ip in $ADDRS; do
    # probe prints code<TAB>connect<TAB>tls<TAB>total. Matching the whole line
    # against 200 never succeeded, so a repair that worked was still reported
    # as STILL DOWN.
    IFS=$'\t' read -r code _ <<< "$(probe "$ip")"
    case "$code" in
        200|301|302|401|403) log "REPAIRED — $ip now answers $code"; exit 0 ;;
    esac
done

log "STILL DOWN after repair. This needs a person:"
log "  sudo $APP_DIR/deploy/diagnose-network.sh"
exit 1
