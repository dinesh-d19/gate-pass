#!/usr/bin/env python3
"""Keep the direct link up: router ports open, DuckDNS name on the right IP.

Run by gate-pass-direct-link.timer every 2 minutes (as root, though nothing
here needs root except reading the token file).

WHY
The Tailscale links reach this server through Tailscale's entry point in
Tokyo, and the office line's route there has been failing since 17-10-2026:
every click took 12-15s from anywhere in the world, while the server answered
in 3ms. The direct link skips Tokyo: <app>.<name>.duckdns.org points at the
office's own public IP, and the router forwards the ports to this server.
Measured: 0.04s from Mumbai, 0.04s from inside the office (the router loops
it back), 0.3s from Europe.

WHAT IT DOES, each run
1. Asks the router for the ports in /etc/gate-pass/direct-ports to be
   forwarded here, by NAT-PMP (RFC 6886) — the router's own automatic
   port-forwarding, the same mechanism Tailscale already uses on it. A
   mapping lasts an hour and is renewed every run, so a router reboot heals
   itself within two minutes. No router password is involved.
2. Reads the public IP from the router (also NAT-PMP), refuses to go on if it
   is not a public address (the ISP put us behind a shared NAT), and tells
   DuckDNS if it changed.
3. Says so when this server's own firewall drops one of those ports — never
   changes it: ufw is the administrator's call. On 30-10-2026 ufw was switched
   on with 80 and 443 only; MailStream (:10000) and FanIQ (:8443) went dark on
   the direct names and the office address while the router forwarded
   faithfully and this script kept logging "ok".

Exit codes: 0 fine, 1 something failed (the message says what).
"""
import ipaddress
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request

CONF_DIR = os.environ.get("GATE_PASS_DIRECT_CONF", "/etc/gate-pass")
STATE = os.path.join(CONF_DIR, "direct-link.state.json")
LIFETIME = 3600
# Overridable for the tests only, which stand in a fake router and DuckDNS.
NATPMP_PORT = int(os.environ.get("GATE_PASS_NATPMP_PORT", "5351"))
DUCKDNS_URL = os.environ.get("GATE_PASS_DUCKDNS_URL", "https://www.duckdns.org/update")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def gateway():
    if os.environ.get("GATE_PASS_NATPMP_GATEWAY"):
        return os.environ["GATE_PASS_NATPMP_GATEWAY"]
    out = subprocess.run(["ip", "-4", "route", "show", "default"],
                         capture_output=True, text=True).stdout.split()
    return out[out.index("via") + 1] if "via" in out else None


def lan_ip(gw):
    out = subprocess.run(["ip", "-4", "route", "get", gw],
                         capture_output=True, text=True).stdout.split()
    return out[out.index("src") + 1] if "src" in out else None


def natpmp(gw, payload, size):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # RFC 6886 retry schedule, shortened: 250ms doubling, four tries.
        wait = 0.25
        for _ in range(4):
            s.settimeout(wait)
            s.sendto(payload, (gw, NATPMP_PORT))
            try:
                data, _ = s.recvfrom(64)
                if len(data) >= size:
                    return data
            except socket.timeout:
                wait *= 2
        raise OSError("the router did not answer NAT-PMP")
    finally:
        s.close()


def public_ip(gw):
    data = natpmp(gw, struct.pack("!BB", 0, 0), 12)
    _ver, _op, result, _epoch = struct.unpack("!BBHI", data[:8])
    if result != 0:
        raise OSError(f"router refused to give its public address (code {result})")
    return socket.inet_ntoa(data[8:12])


def map_port(gw, port, lifetime=LIFETIME):
    data = natpmp(gw, struct.pack("!BBHHHI", 0, 2, 0, port, port, lifetime), 16)
    _ver, _op, result, _epoch, internal, external, granted = struct.unpack("!BBHIHHI", data[:16])
    if result != 0:
        raise OSError(f"router refused port {port} (NAT-PMP code {result})")
    if external != port:
        # Another machine already holds that port on the router. A different
        # external port would silently change the link, so it is an error.
        raise OSError(f"router offered port {external} instead of {port} — "
                      "something else on the network already has it")
    return granted


def firewall_blocks(ports):
    """The ports ufw is on and not allowing; [] when ufw is off or absent.
    GATE_PASS_UFW names the command, for the tests' stand-in."""
    ufw = os.environ.get("GATE_PASS_UFW") or "ufw"
    if not shutil.which(ufw):
        return []
    status = subprocess.run([ufw, "status"], capture_output=True, text=True).stdout
    if "Status: active" not in status:
        return []
    allowed = {line.split()[0] for line in status.splitlines()
               if line.strip() and "ALLOW" in line.split()}
    # "Nginx Full" is how the office's ufw allows 80 and 443.
    if "Nginx Full" in status:
        allowed |= {"80", "443"}
    if "Nginx HTTPS" in status:
        allowed.add("443")
    if "Nginx HTTP" in status.replace("Nginx HTTPS", ""):
        allowed.add("80")
    return [p for p in ports if f"{p}/tcp" not in allowed and str(p) not in allowed]


def read_conf():
    conf = {}
    with open(os.path.join(CONF_DIR, "duckdns.env")) as fh:
        for line in fh:
            key, _, value = line.strip().partition("=")
            if key:
                conf[key] = value
    with open(os.path.join(CONF_DIR, "direct-ports")) as fh:
        ports = sorted({int(p) for p in fh.read().split() if p.isdigit()})
    return conf["DUCKDNS_NAME"], conf["DUCKDNS_TOKEN"], ports


def duckdns_update(name, token, ip):
    # DuckDNS's API takes the token in the query string and nothing else (a
    # POST is refused with 405). It travels over HTTPS to DuckDNS only, and
    # this script never prints the URL.
    query = urllib.parse.urlencode({"domains": name, "token": token, "ip": ip})
    req = urllib.request.Request(f"{DUCKDNS_URL}?{query}")
    with urllib.request.urlopen(req, timeout=15) as resp:
        answer = resp.read().decode().strip()
    if answer != "OK":
        raise OSError(f"DuckDNS said '{answer}' — check the name and token in "
                      f"{CONF_DIR}/duckdns.env")


def main():
    failed = False
    gw = gateway()
    if not gw:
        log("ERROR: no default route — is the network up?")
        return 1
    try:
        name, token, ports = read_conf()
    except (OSError, KeyError) as exc:
        log(f"ERROR: not configured ({exc}) — run deploy/enable-direct-link.sh")
        return 1

    if "--remove" in sys.argv:
        # Lifetime 0 deletes the mapping (RFC 6886 section 3.4).
        for port in ports:
            try:
                natpmp(gw, struct.pack("!BBHHHI", 0, 2, 0, port, 0, 0), 16)
                log(f"router port {port} closed")
            except OSError as exc:
                log(f"could not close port {port}: {exc}")
        return 0

    try:
        ip = public_ip(gw)
    except OSError as exc:
        log(f"ERROR: {exc}")
        return 1
    addr = ipaddress.ip_address(ip)
    if addr.is_private or addr in ipaddress.ip_network("100.64.0.0/10"):
        log(f"ERROR: the router's internet address is {ip}, which is not public — the ISP "
            "has put the line behind a shared NAT, and nothing outside can reach in. "
            "The Tailscale links still work.")
        return 1

    for port in ports:
        try:
            map_port(gw, port)
        except OSError as exc:
            log(f"ERROR: {exc}")
            failed = True

    try:
        blocked = firewall_blocks(ports)
    except OSError as exc:
        blocked = []
        log(f"could not read the firewall: {exc}")
    for port in blocked:
        log(f"ERROR: the firewall (ufw) blocks port {port} — the router forwards it but this "
            f"server drops it. Fix: sudo ufw allow {port}/tcp")
        failed = True

    try:
        with open(STATE) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    # DuckDNS is told every hour even if nothing changed, so a record that
    # was edited by hand on their site is put back.
    stale = time.time() - state.get("updated", 0) > 3600
    if state.get("ip") != ip or stale:
        try:
            duckdns_update(name, token, ip)
            log(f"DuckDNS: {name}.duckdns.org -> {ip}"
                + ("" if state.get("ip") in (None, ip) else f" (was {state['ip']})"))
            state = {"ip": ip, "updated": time.time()}
            tmp = STATE + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(state, fh)
            os.replace(tmp, STATE)
        except OSError as exc:
            log(f"ERROR: DuckDNS update failed: {exc}")
            failed = True

    if not failed:
        log(f"ok: {ip}, ports {' '.join(map(str, ports))} forwarded to {lan_ip(gw)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
