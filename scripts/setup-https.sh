#!/usr/bin/env bash
# HTTPS for the dashboard and n8n.
#   ./ytm.sh setup-https               both: HTTPS on this machine's own addresses + a Tailscale HTTPS name
#   ./ytm.sh setup-https --lan         only HTTPS on the LAN / Tailscale IP addresses (own certificate authority)
#   ./ytm.sh setup-https --tailscale   only the Tailscale HTTPS name (https://<machine>.<tailnet>.ts.net)
#   ./ytm.sh setup-https --renew       new server certificate (e.g. after an IP address change), same authority
#   ./ytm.sh setup-https --remove      back to plain HTTP (certificates kept in data/tls/old-<date>/)
#
# LAN: a small certificate authority of your own (data/tls/ca.crt, valid 10 years) signs a certificate for every
# address of this machine. Install ca.crt once on each PC and phone and the browser trusts the dashboard.
# The dashboard moves to https://<address>:8443; http://<address>:8765 redirects there. n8n (port 5678) switches to
# https too. Programs on this machine (n8n workflows, ./ytm.sh, Tailscale) keep using http://127.0.0.1 unchanged.
# Tailscale: `tailscale serve` publishes the dashboard at https://<machine>.<tailnet>.ts.net and n8n on port 10000,
# with a real certificate from Let's Encrypt - nothing to install on your devices. Needs "HTTPS Certificates"
# turned on once in the Tailscale admin console (DNS page).
set -euo pipefail
# shellcheck source=scripts/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
ROOT="$YTM_ROOT"; cd "$ROOT"
[[ -x "$YTM_PY" ]] || YTM_PY="$(command -v python3)"
TLS="${YTM_TLS_DIR:-$ROOT/data/tls}"
ENVF="${YTM_N8N_ENV:-$ROOT/config/n8n.env}"
OPENSSL="${OPENSSL:-openssl}"
SYSTEMCTL="${YTM_SYSTEMCTL:-sudo systemctl}"
TAILSCALE="${YTM_TAILSCALE:-sudo tailscale}"
MODE="${1:-both}"
setting() { "$YTM_PY" -c "from app.config import settings; print(settings.get('$1', '$2'))" 2>/dev/null || echo "$2"; }
APP_PORT="$(setting app.port 8765)"
HTTPS_PORT="$(setting app.https.port 8443)"
say() { echo "==> $*"; }
warn() { echo "!!  $*"; }

# ------------------------------------------------------------------ n8n.env editing (idempotent)
set_env() {   # set_env KEY VALUE
    [[ -f "$ENVF" ]] || return 0
    if grep -q "^$1=" "$ENVF"; then sed -i "s#^$1=.*#$1=$2#" "$ENVF"; else echo "$1=$2" >> "$ENVF"; fi
}
del_env() { [[ -f "$ENVF" ]] && sed -i "/^$1=/d" "$ENVF" || true; }
restart() { $SYSTEMCTL restart "$@" 2>/dev/null || warn "could not restart $* - run: ./ytm.sh restart"; }
n8n_installed() { [[ -f "$ENVF" ]]; }

# ------------------------------------------------------------------ addresses of this machine
addresses() {
    local ips names
    ips="127.0.0.1 $(hostname -I 2>/dev/null || true)"
    names="localhost $(hostname) $(hostname).local"
    if command -v tailscale >/dev/null 2>&1; then
        ips="$ips $(tailscale ip -4 2>/dev/null || true)"
        local dns
        dns="$(tailscale status --json 2>/dev/null | "$YTM_PY" -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)"
        [[ -n "$dns" ]] && names="$names $dns"
    fi
    local san="" n=1 m=1 seen=" "
    for ip in $ips; do
        [[ "$ip" == *:* || "$seen" == *" $ip "* ]] && continue      # IPv4 only, no duplicates
        seen="$seen$ip "; san="${san}IP.$n = $ip"$'\n'; n=$((n + 1))
    done
    for d in $names; do
        [[ "$seen" == *" $d "* ]] && continue
        seen="$seen$d "; san="${san}DNS.$m = $d"$'\n'; m=$((m + 1))
    done
    printf "%s" "$san"
}

make_ca() {
    [[ -f "$TLS/ca.crt" && -f "$TLS/ca.key" ]] && { say "Using your certificate authority $TLS/ca.crt"; return; }
    say "Creating your own certificate authority (valid 10 years)"
    "$OPENSSL" req -x509 -new -nodes -newkey rsa:3072 -sha256 -days 3650 \
        -keyout "$TLS/ca.key" -out "$TLS/ca.crt" \
        -subj "/CN=YouTube AI Manager local CA ($(hostname))/O=YouTube AI Manager" \
        -addext "basicConstraints=critical,CA:TRUE,pathlen:0" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
    chmod 600 "$TLS/ca.key"; chmod 644 "$TLS/ca.crt"
}

make_server_cert() {
    local san tmp
    san="$(addresses)"
    tmp="$(mktemp -d)"
    cat > "$tmp/ext.cnf" <<EOF
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = @alt
[alt]
$san
EOF
    "$OPENSSL" req -new -nodes -newkey rsa:2048 -sha256 -keyout "$tmp/server.key" -out "$tmp/server.csr" \
        -subj "/CN=$(hostname)/O=YouTube AI Manager" 2>/dev/null
    # 825 days: the longest Apple devices accept
    "$OPENSSL" x509 -req -in "$tmp/server.csr" -CA "$TLS/ca.crt" -CAkey "$TLS/ca.key" -CAcreateserial \
        -CAserial "$TLS/ca.srl" -days 825 -sha256 -extfile "$tmp/ext.cnf" -out "$tmp/server.crt" 2>/dev/null
    install -m 600 "$tmp/server.key" "$TLS/server.key"
    install -m 644 "$tmp/server.crt" "$TLS/server.crt"
    rm -rf "$tmp"
    say "Server certificate for:"
    echo "$san" | sed -e 's/^IP\.[0-9]* = /      /' -e 's/^DNS\.[0-9]* = /      /' | grep -v '^$'
}

open_firewall() {
    command -v ufw >/dev/null 2>&1 || return 0
    sudo -n ufw status 2>/dev/null | grep -q "Status: active" || return 0
    local iface subnet
    iface="$(ip route show default 2>/dev/null | awk '{print $5; exit}')"
    subnet="$(ip -o -f inet addr show "$iface" 2>/dev/null | awk '{print $4; exit}')"
    [[ -n "$subnet" ]] && sudo ufw allow from "$subnet" to any port "$HTTPS_PORT" proto tcp >/dev/null && say "ufw: opened $HTTPS_PORT to $subnet"
    sudo ufw allow in on tailscale0 to any port "$HTTPS_PORT" proto tcp >/dev/null 2>&1 || true
}

lan_on() {
    command -v "$OPENSSL" >/dev/null || { warn "openssl is missing: sudo apt install openssl"; exit 1; }
    mkdir -p "$TLS"; chmod 700 "$TLS"
    make_ca
    make_server_cert
    if n8n_installed; then
        set_env N8N_PROTOCOL https
        set_env N8N_SSL_CERT "$TLS/server.crt"
        set_env N8N_SSL_KEY "$TLS/server.key"
        set_env N8N_SECURE_COOKIE true
        say "n8n switched to https"
    fi
    open_firewall
}

tailscale_on() {
    if ! command -v tailscale >/dev/null 2>&1; then
        warn "Tailscale is not installed - skipped (https://tailscale.com/download/linux)"; return 0
    fi
    local dns n8n_target="http://127.0.0.1:5678"
    grep -q "^N8N_PROTOCOL=https" "$ENVF" 2>/dev/null && n8n_target="https+insecure://127.0.0.1:5678"
    say "Tailscale HTTPS: dashboard on port 443, n8n on port 10000"
    if ! $TAILSCALE serve --bg --https=443 "http://127.0.0.1:$APP_PORT"; then
        warn "Tailscale refused. Turn on HTTPS once: https://login.tailscale.com/admin/dns -> 'HTTPS Certificates' -> Enable,"
        warn "then run ./ytm.sh setup-https --tailscale again."
        return 0
    fi
    if n8n_installed; then
        $TAILSCALE serve --bg --https=10000 "$n8n_target" || warn "n8n could not be published on Tailscale port 10000"
        set_env N8N_PROXY_HOPS 1
    fi
    dns="$(tailscale status --json 2>/dev/null | "$YTM_PY" -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)"
    [[ -n "$dns" ]] && echo "$dns" > "$TLS/tailscale-name" 2>/dev/null || true
}

remove_all() {
    local stamp; stamp="$(date +%Y%m%d-%H%M%S)"
    if [[ -f "$TLS/server.crt" ]]; then
        mkdir -p "$TLS/old-$stamp"
        mv "$TLS/server.crt" "$TLS/server.key" "$TLS/old-$stamp/" 2>/dev/null || true
        say "Certificates moved to $TLS/old-$stamp (your certificate authority stays in $TLS)"
    fi
    if n8n_installed; then
        del_env N8N_PROTOCOL; del_env N8N_SSL_CERT; del_env N8N_SSL_KEY; del_env N8N_PROXY_HOPS
        grep -q "^N8N_LISTEN_ADDRESS=0.0.0.0" "$ENVF" && set_env N8N_SECURE_COOKIE false
    fi
    if command -v tailscale >/dev/null 2>&1; then
        $TAILSCALE serve --https=443 off >/dev/null 2>&1 || true
        $TAILSCALE serve --https=10000 off >/dev/null 2>&1 || true
        rm -f "$TLS/tailscale-name"
    fi
    restart ytm-api ytm-n8n
    say "HTTPS removed - the dashboard is back on http://<server>:$APP_PORT"
}

summary() {
    local ip ts
    ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; ts="$(cat "$TLS/tailscale-name" 2>/dev/null || true)"
    echo
    say "Done. Open the dashboard at:"
    if [[ -f "$TLS/server.crt" ]]; then
        echo "      https://${ip:-<server-ip>}:$HTTPS_PORT          (home network; http://${ip:-<server-ip>}:$APP_PORT redirects here)"
        n8n_installed && echo "      https://${ip:-<server-ip>}:5678          (n8n)"
    fi
    if [[ -n "$ts" ]]; then
        echo "      https://$ts             (anywhere on your Tailscale network)"
        n8n_installed && echo "      https://$ts:10000       (n8n)"
    fi
    if [[ -f "$TLS/server.crt" ]]; then
        echo
        echo "    Trust the home-network address once on each device (Tailscale names need nothing):"
        echo "      Windows (PowerShell, no admin needed):"
        echo "        scp $(id -un)@${ip:-<server-ip>}:$TLS/ca.crt \$HOME\\Downloads\\ytm-ca.crt"
        echo "        certutil -user -addstore Root \$HOME\\Downloads\\ytm-ca.crt"
        echo "        then restart Edge / Chrome. Firefox: Settings > Certificates > View Certificates > Authorities > Import"
        echo "      Phone: open http://${ip:-<server-ip>}:$APP_PORT/ca.crt"
        echo "        Android: Settings > Security > More > Encryption & credentials > Install a certificate > CA certificate"
        echo "        iPhone: Settings > Profile Downloaded > Install, then General > About > Certificate Trust Settings > turn on"
        echo "    The dashboard asks for the API key once more on the new https:// address (./ytm.sh key)."
    fi
}

case "$MODE" in
    --remove) remove_all; exit 0 ;;
    --renew)
        [[ -f "$TLS/ca.key" ]] || { warn "no certificate authority yet - run ./ytm.sh setup-https first"; exit 1; }
        make_server_cert; restart ytm-api ytm-n8n; summary; exit 0 ;;
    --lan) lan_on ;;
    --tailscale) mkdir -p "$TLS"; tailscale_on ;;
    both|--both) lan_on; tailscale_on ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) warn "unknown option $MODE"; sed -n '2,8p' "$0"; exit 2 ;;
esac
restart ytm-api ytm-n8n
summary
