#!/usr/bin/env bash
# (Re)deploy the aidancohen-calendar MCP pod on the lima-ubuntu k3s.
# Idempotent. Run as a user with sudo. Reads creds from the fleet .env.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ENV=/opt/0-0/sudo-fleet/.env
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
K="sudo -E kubectl"

sudo docker build -t aidancohen-calendar-mcp:latest "$HERE/mcp"
sudo docker save aidancohen-calendar-mcp:latest | sudo k3s ctr images import -
sudo k3s ctr images label docker.io/library/aidancohen-calendar-mcp:latest io.cri-containerd.pinned=pinned >/dev/null

$K apply -f "$HERE/k8s/calendar-mcp.yaml"
get() { sudo grep -E "^$1=" "$ENV" | tail -1 | cut -d= -f2-; }
$K -n calendar create secret generic calendar-caldav \
  --from-literal=CALDAV_URL="$(get CALDAV_URL)" \
  --from-literal=CALDAV_USER="$(get CALDAV_USER)" \
  --from-literal=CALDAV_PASSWORD="$(get CALDAV_PASSWORD)" \
  --dry-run=client -o yaml | $K apply -f -
$K -n calendar rollout restart deploy/calendar-mcp
$K -n calendar rollout status deploy/calendar-mcp --timeout=120s
python3 -I "$HERE/mcp/smoke.py" http://127.0.0.1:30871/mcp
