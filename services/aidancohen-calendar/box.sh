#!/usr/bin/env bash
# Create (if missing) + provision the calendar box: Hetzner cpx11 `aidancohen-cal`
# (fsn1, ~EUR 5.99/mo) running Radicale behind Caddy (auto TLS), and point
# cal.aidancohen.com at it via the Porkbun API. Idempotent; safe to re-run.
# Creds come from /opt/0-0/sudo-fleet/.env (HCLOUD_TOKEN, PORKBUN_*, CALDAV_*).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ENV=/opt/0-0/sudo-fleet/.env
get() { sudo grep -E "^$1=" "$ENV" | tail -1 | cut -d= -f2- | tr -d "\"'"; }
NAME=aidancohen-cal; DOMAIN=aidancohen.com; SUB=cal
SSH_KEY="$HOME/.ssh/id_ed25519"   # = Hetzner key "sbcg-deploy" (132268015)
HC="Authorization: Bearer $(get HCLOUD_TOKEN)"

# 1) server
IP=$(curl -s -H "$HC" "https://api.hetzner.cloud/v1/servers?name=$NAME" | python3 -I -c 'import sys,json;s=json.load(sys.stdin)["servers"];print(s[0]["public_net"]["ipv4"]["ip"] if s else "")')
if [[ -z "$IP" ]]; then
  echo "→ creating $NAME"
  IP=$(curl -s -X POST -H "$HC" -H "Content-Type: application/json" https://api.hetzner.cloud/v1/servers \
    -d "{\"name\":\"$NAME\",\"server_type\":\"cpx11\",\"location\":\"fsn1\",\"image\":\"ubuntu-24.04\",\"ssh_keys\":[132268015,132413653,131445838],\"labels\":{\"role\":\"calendar\"}}" \
    | python3 -I -c 'import sys,json;d=json.load(sys.stdin);print(d["server"]["public_net"]["ipv4"]["ip"]) if "server" in d else sys.exit(str(d))')
fi
echo "→ $NAME = $IP"

# 2) DNS: cal.aidancohen.com A -> IP
PB=$(printf '"apikey":"%s","secretapikey":"%s"' "$(get PORKBUN_APIKEY)" "$(get PORKBUN_SECRETKEY)")
A=https://api.porkbun.com/api/json/v3/dns
curl -s -X POST "$A/deleteByNameType/$DOMAIN/A/$SUB" -d "{$PB}" >/dev/null || true
curl -s -X POST "$A/create/$DOMAIN" -d "{$PB,\"name\":\"$SUB\",\"type\":\"A\",\"content\":\"$IP\",\"ttl\":\"600\"}"; echo

# 3) wait for ssh
SSH="ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5 -i $SSH_KEY root@$IP"
for i in $(seq 1 60); do $SSH true 2>/dev/null && break; sleep 5; done

# 4) provision
USERS_LINE=$(printf '%s' "$(get CALDAV_PASSWORD)" | sudo docker run --rm -i httpd:2.4-alpine htpasswd -niB "$(get CALDAV_USER)")
$SSH 'command -v docker >/dev/null || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-compose-v2 >/dev/null); mkdir -p /opt/radicale/data && chown 2999:2999 /opt/radicale/data; ufw allow OpenSSH >/dev/null; ufw allow 80,443/tcp >/dev/null; ufw allow 443/udp >/dev/null; ufw --force enable >/dev/null'
scp -q -o StrictHostKeyChecking=accept-new -i "$SSH_KEY" "$HERE/radicale/config" "$HERE/radicale/Caddyfile" "$HERE/radicale/compose.yaml" "root@$IP:/opt/radicale/"
printf '%s\n' "$USERS_LINE" | $SSH 'cat > /opt/radicale/users && chmod 644 /opt/radicale/users /opt/radicale/config && cd /opt/radicale && docker compose pull -q && docker compose up -d && docker compose ps --format "{{.Name}} {{.Status}}"'
echo "→ done. https://$SUB.$DOMAIN (cert may take ~1 min after DNS propagates)"
