#!/usr/bin/env bash
set -euo pipefail

# Lightweight bootstrap script run on Azure/OCI Ubuntu VM (idempotent, API-only — no Node.js/OpenCharts bloat)
REPO_URL="${1:-https://github.com/Space-Dev0/laxmi.git}"
PUBLIC_IP="${2:-}"

export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -y
sudo apt-get install -y git curl ca-certificates gnupg chrony ufw

# Set timezone & ensure NTP clock sync for exact IST market timing
sudo timedatectl set-timezone Asia/Kolkata
sudo systemctl enable --now chrony

# Ensure 2 GB swap exists as safety net on 1 GiB RAM VMs, tuned for low swap thrashing
if ! swapon --show | grep -q '/swapfile'; then
  sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# Kernel tuning: prefer physical RAM & keep SSE/WebSocket connections alive through NAT
sudo tee /etc/sysctl.d/99-laxmi.conf >/dev/null <<'EOF'
vm.swappiness=10
net.ipv4.tcp_keepalive_time=60
net.ipv4.tcp_keepalive_intvl=10
net.ipv4.tcp_keepalive_probes=6
EOF
sudo sysctl --system >/dev/null 2>&1 || true

# Install Caddy (official repo for Ubuntu/Debian)
if ! command -v caddy >/dev/null 2>&1; then
  sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y caddy
fi

# Install uv for user ubuntu
if [[ ! -x /home/ubuntu/.local/bin/uv ]]; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

# Clone repository to /opt/laxmi
sudo mkdir -p /opt/laxmi /etc/laxmi
sudo chown -R ubuntu:ubuntu /opt/laxmi
if [[ ! -d /opt/laxmi/.git ]]; then
  git clone "$REPO_URL" /opt/laxmi
fi

cd /opt/laxmi
/home/ubuntu/.local/bin/uv python install 3.12
/home/ubuntu/.local/bin/uv sync --frozen

chmod +x /opt/laxmi/deploy/remote-deploy.sh

# Install systemd unit and passwordless sudo for restarting laxmi.service
sudo cp /opt/laxmi/deploy/laxmi.service /etc/systemd/system/laxmi.service
echo "ubuntu ALL=(ALL) NOPASSWD: /bin/systemctl restart laxmi, /bin/systemctl daemon-reload, /bin/systemctl status laxmi" | sudo tee /etc/sudoers.d/laxmi >/dev/null
sudo chmod 440 /etc/sudoers.d/laxmi
sudo systemctl daemon-reload
sudo systemctl enable laxmi

# Configure UFW firewall (22 SSH, 80 HTTP ACME, 443 HTTPS)
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable

# Configure Caddy reverse proxy with automatic Let's Encrypt HTTPS + zstd/gzip API compression
if [[ -z "$PUBLIC_IP" ]]; then
  PUBLIC_IP=$(curl -fsS https://api.ipify.org)
fi
if [[ "$PUBLIC_IP" =~ [a-zA-Z] ]]; then
  DOMAIN="$PUBLIC_IP"
else
  DOMAIN="${PUBLIC_IP}.sslip.io"
fi
sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
${DOMAIN} {
    @sse path /api/opencharts/stream
    handle @sse {
        reverse_proxy 127.0.0.1:8787 {
            flush_interval -1
        }
    }

    handle {
        encode zstd gzip
        reverse_proxy 127.0.0.1:8787
    }
}
EOF
sudo systemctl enable --now caddy
sudo systemctl reload caddy

echo "[bootstrap] Done. Domain: https://${DOMAIN}"
