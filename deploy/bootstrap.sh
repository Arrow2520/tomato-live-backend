#!/usr/bin/env bash
# Idempotent bootstrap script for Ubuntu 22.04/24.04 on Azure Linux VM.
# Installs Docker Engine + Compose plugin, configures a 2 GiB swap cushion for
# 4 GiB RAM VMs, sets up UFW firewall (22, 80, 443 only), secures env file
# permissions, validates Compose configs, and starts proxy/eval/demo stacks.
#
# Usage:
#   chmod +x deploy/bootstrap.sh
#   sudo ./deploy/bootstrap.sh --prepare-only   # Install Docker, swap, firewall only
#   sudo ./deploy/bootstrap.sh                  # Full bootstrap + start stacks

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_DIR="${REPO_ROOT}/deploy"
PREPARE_ONLY="false"

if [[ "${1:-}" == "--prepare-only" ]]; then
  PREPARE_ONLY="true"
fi

echo "==> [1/6] Installing prerequisites and Docker Engine (if missing)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y ca-certificates curl gnupg lsb-release ufw openssl jq

if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  chmod a+r /etc/apt/keyrings/docker.gpg
  echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
    $(. /etc/os-release && echo "${VERSION_CODENAME}") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -y
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  systemctl enable --now docker
fi

if [[ -n "${SUDO_USER:-}" ]]; then
  usermod -aG docker "${SUDO_USER}" || true
fi

echo "==> [2/6] Configuring 2 GiB swapfile (safe memory cushion on 4 GiB VM)..."
if ! swapon --show | grep -q '/swapfile'; then
  if [[ ! -f /swapfile ]]; then
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
  fi
  swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi
fi

echo "==> [3/6] Configuring UFW firewall (22/tcp, 80/tcp, 443/tcp, 443/udp)..."
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment 'SSH (restrict further via Azure NSG to trusted IP)'
ufw allow 80/tcp comment 'HTTP redirect and ACME validation'
ufw allow 443/tcp comment 'HTTPS via Caddy'
ufw allow 443/udp comment 'HTTP/3 via Caddy'
ufw --force enable

if [[ "${PREPARE_ONLY}" == "true" ]]; then
  echo "==> Prepare-only complete. Create deploy/.env.{proxy,eval,demo} (chmod 600), then re-run without --prepare-only."
  exit 0
fi

echo "==> [4/6] Checking production env files and enforcing chmod 600..."
for f in .env.proxy .env.eval .env.demo; do
  target="${DEPLOY_DIR}/${f}"
  if [[ ! -f "${target}" ]]; then
    echo "ERROR: Missing ${target}. Copy ${f}.example to ${f}, populate secrets, and re-run." >&2
    exit 1
  fi
  chmod 600 "${target}"
  if grep -q 'REPLACE_WITH_' "${target}"; then
    echo "ERROR: ${target} still contains REPLACE_WITH_ placeholders." >&2
    exit 1
  fi
done

echo "==> [5/6] Validating Docker Compose configs without printing secrets..."
cd "${REPO_ROOT}"
docker compose -f deploy/docker-compose.proxy.yml --env-file deploy/.env.proxy config --quiet
docker compose -f deploy/docker-compose.eval.yml --env-file deploy/.env.eval config --quiet
docker compose -f deploy/docker-compose.demo.yml --env-file deploy/.env.demo config --quiet

echo "==> [6/6] Starting proxy, evaluation, and demo stacks..."
docker compose -f deploy/docker-compose.proxy.yml --env-file deploy/.env.proxy up -d
docker compose -f deploy/docker-compose.eval.yml --env-file deploy/.env.eval up -d --build
# Demo stack reuses the freshly built tomato-live-backend:prod image.
docker compose -f deploy/docker-compose.demo.yml --env-file deploy/.env.demo up -d

echo "==> Deployment complete! Verify with:"
echo "    ./deploy/verify_health.sh https://<your-site-domain>"
