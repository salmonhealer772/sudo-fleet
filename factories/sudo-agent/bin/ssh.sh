#!/usr/bin/env bash
set -euo pipefail

# bin/ssh.sh — Shell into a sudo-agent running in Kubernetes
# Usage: bash bin/ssh.sh --name
#
# Fixed 2026-12-17 (fabean): pick a kubeconfig we can actually READ and pin the
# namespace where the sudo-* agents live.
#   - `[[ -f ]]` accepted /etc/rancher/k3s/k3s.yaml (root-only 0600) and then
#     kubectl died "permission denied" as `who`. Use `[[ -r ]]` instead.
#   - Under sudo the k3s kubeconfig's context namespace is `default`, so
#     `deploy/sudo-<name>` gave NotFound. The agents live in `sudo-fleet`;
#     pin it explicitly (override with SUDO_NS).

NAME=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --name|--*)  NAME="${1#--}"; shift ;;
    *)           echo "Usage: bash bin/ssh.sh --name" >&2; exit 1 ;;
  esac
done
if [[ -z "$NAME" ]]; then
  echo "Usage: bash bin/ssh.sh --name" >&2
  echo "Example: bash bin/ssh.sh --alice" >&2
  exit 1
fi
if [[ "${NAME,,}" == "all" ]]; then
  echo "Use rm-containers.sh --ALL instead." >&2; exit 1
fi

# Auto-detect a READABLE kubeconfig. Order: the operator's own config first
# (carries namespace: sudo-fleet), then other operator homes, then the k3s
# superuser config (root only — readable when run with sudo).
if [[ -z "${KUBECONFIG:-}" ]]; then
  for cfg in "$HOME/.kube/config" "/home/who/.kube/config" "/home/world15/.kube/config" "/etc/rancher/k3s/k3s.yaml"; do
    if [[ -r "$cfg" ]]; then export KUBECONFIG="$cfg"; break; fi
  done
fi

NS="${SUDO_NS:-sudo-fleet}"

kubectl -n "$NS" exec -it "deploy/sudo-$NAME" -- bash
