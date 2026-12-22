#!/usr/bin/env bash
set -euo pipefail

# Idempotent Azure Free-Tier VM provisioning & bootstrap script.
# Uses indiasouthcentral (Hyderabad) where Standard_B2ats_v2 & Standard_B1s are unlocked,
# attaches 64 GB P6 SSD + NSG (22/80/443), runs bootstrap, uploads local config, and sets GitHub Actions secrets.

RG="${AZURE_RG:-laxmi-rg}"
LOC="${AZURE_LOCATION:-indiasouthcentral}"
VM_NAME="${AZURE_VM_NAME:-laxmi-server}"
NSG_NAME="${AZURE_NSG_NAME:-laxmi-nsg}"
IP_NAME="${AZURE_IP_NAME:-laxmi-vm-ip}"
IMAGE="${AZURE_IMAGE:-Ubuntu2404}"
SUB_ID=$(az account show --query id -o tsv)
DNS_LABEL="${AZURE_DNS_LABEL:-laxmi-$(printf '%s' "$SUB_ID" | tr -dc 'a-z0-9' | head -c 8)}"
REPO_URL="${REPO_URL:-https://github.com/Space-Dev0/laxmi.git}"

if [[ ! -f ~/.ssh/laxmi_azure_deploy ]]; then
  ssh-keygen -t ed25519 -N "" -f ~/.ssh/laxmi_azure_deploy -C "laxmi-github-deploy"
fi

AUTH_KEYS=$(mktemp)
trap 'rm -f "$AUTH_KEYS"' EXIT
cat ~/.ssh/id_ed25519.pub ~/.ssh/laxmi_azure_deploy.pub > "$AUTH_KEYS"

echo "[azure] Ensuring resource group ${RG} in ${LOC}..."
az group create --name "$RG" --location "$LOC" --output none

echo "[azure] Ensuring NSG ${NSG_NAME} (ports 22, 80, 443)..."
if ! az network nsg show --resource-group "$RG" --name "$NSG_NAME" >/dev/null 2>&1; then
  az network nsg create --resource-group "$RG" --name "$NSG_NAME" --location "$LOC" --output none
fi
for RULE in "AllowSSH:100:22" "AllowHTTP:110:80" "AllowHTTPS:120:443"; do
  RNAME="${RULE%%:*}"; REST="${RULE#*:}"; RPRIO="${REST%%:*}"; RPORT="${REST##*:}"
  if ! az network nsg rule show --resource-group "$RG" --nsg-name "$NSG_NAME" --name "$RNAME" >/dev/null 2>&1; then
    az network nsg rule create \
      --resource-group "$RG" \
      --nsg-name "$NSG_NAME" \
      --name "$RNAME" \
      --priority "$RPRIO" \
      --direction Inbound \
      --access Allow \
      --protocol Tcp \
      --source-address-prefixes '*' \
      --source-port-ranges '*' \
      --destination-address-prefixes '*' \
      --destination-port-ranges "$RPORT" \
      --output none
  fi
done

echo "[azure] Ensuring Public IP ${IP_NAME} (${DNS_LABEL})..."
if ! az network public-ip show --resource-group "$RG" --name "$IP_NAME" >/dev/null 2>&1; then
  if az network public-ip create \
    --resource-group "$RG" \
    --name "$IP_NAME" \
    --location "$LOC" \
    --sku Basic \
    --allocation-method Dynamic \
    --dns-name "$DNS_LABEL" \
    --output none 2>/dev/null; then
    echo "[azure] Created Basic Dynamic Public IP (free-tier eligible)."
  else
    echo "[azure] Basic SKU unavailable; creating Standard Static Public IP..."
    az network public-ip create \
      --resource-group "$RG" \
      --name "$IP_NAME" \
      --location "$LOC" \
      --sku Standard \
      --allocation-method Static \
      --dns-name "$DNS_LABEL" \
      --output none
  fi
fi

if az vm show --resource-group "$RG" --name "$VM_NAME" >/dev/null 2>&1; then
  echo "[azure] Found existing VM ${VM_NAME}; ensuring started..."
  az vm start --resource-group "$RG" --name "$VM_NAME" --output none
else
  CREATED=0
  for SIZE in "Standard_B2ats_v2" "Standard_B1s"; do
    echo "[azure] Attempting VM create: size=${SIZE}, image=${IMAGE}, os-disk=64GB Premium_LRS..."
    if az vm create \
      --resource-group "$RG" \
      --name "$VM_NAME" \
      --location "$LOC" \
      --image "$IMAGE" \
      --size "$SIZE" \
      --admin-username ubuntu \
      --ssh-key-values "@${AUTH_KEYS}" \
      --os-disk-size-gb 64 \
      --storage-sku Premium_LRS \
      --nsg "$NSG_NAME" \
      --public-ip-address "$IP_NAME" \
      --output none; then
      echo "[azure] VM ${VM_NAME} created with size=${SIZE}!"
      CREATED=1
      break
    fi
    echo "[azure] Size ${SIZE} unavailable or failed; trying fallback..."
  done
  if (( CREATED == 0 )); then
    echo "[azure] ERROR: Could not provision Standard_B2ats_v2 or Standard_B1s in ${LOC}." >&2
    exit 1
  fi
fi

PUB_IP=$(az vm show --resource-group "$RG" --name "$VM_NAME" --show-details --query publicIps -o tsv | tr -d '\r')
FQDN=$(az network public-ip show --resource-group "$RG" --name "$IP_NAME" --query 'dnsSettings.fqdn' -o tsv | tr -d '\r')
DOMAIN="${FQDN:-${PUB_IP}.sslip.io}"
echo "[azure] VM RUNNING! Public IP: ${PUB_IP} | Domain: ${DOMAIN}"

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -o ServerAliveInterval=15 -i ~/.ssh/laxmi_azure_deploy)

run_ssh() {
  for attempt in 1 2 3; do
    if ssh "${SSH_OPTS[@]}" "ubuntu@${PUB_IP}" "$@"; then
      return 0
    fi
    sleep 3
  done
  return 1
}

run_scp() {
  local src="$1" dst="$2"
  for attempt in 1 2 3; do
    if scp -O "${SSH_OPTS[@]}" "$src" "ubuntu@${PUB_IP}:${dst}"; then
      return 0
    fi
    sleep 3
  done
  return 1
}

echo "[azure] Waiting for SSH on ubuntu@${PUB_IP}..."
for _ in $(seq 1 36); do
  if ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5 -i ~/.ssh/laxmi_azure_deploy "ubuntu@${PUB_IP}" "echo ok" >/dev/null 2>&1; then
    break
  fi
  sleep 5
done

echo "[azure] Uploading bootstrap script & bootstrapping VM..."
run_scp deploy/oci-bootstrap.sh "/tmp/oci-bootstrap.sh"
run_ssh "bash /tmp/oci-bootstrap.sh ${REPO_URL} ${DOMAIN}"

API_TOKEN=$(openssl rand -hex 24)
if [[ -f config.local.yaml ]]; then
  run_scp config.local.yaml "/opt/laxmi/config.local.yaml"
fi
if [[ -f instrument_master.csv ]]; then
  run_scp instrument_master.csv "/opt/laxmi/instrument_master.csv"
fi

run_ssh "sudo tee /etc/laxmi/laxmi.env >/dev/null <<EOF
LAXMI_API_TOKEN=${API_TOKEN}
LAXMI_OPENCHARTS_HOST=127.0.0.1
LAXMI_OPENCHARTS_PORT=8787
LAXMI_HEADLESS=1
EOF
sudo chown ubuntu:ubuntu /etc/laxmi/laxmi.env
sudo chmod 600 /etc/laxmi/laxmi.env
sudo systemctl restart laxmi"

echo "[azure] Setting GitHub Actions deploy secrets via gh..."
set_gh_secret() {
  local name="$1"
  shift
  for attempt in 1 2 3 4; do
    if gh secret set "$name" "$@"; then
      return 0
    fi
    sleep 3
  done
  return 1
}
set_gh_secret OCI_HOST --body "$DOMAIN"
set_gh_secret OCI_USER --body "ubuntu"
set_gh_secret OCI_SSH_KEY < ~/.ssh/laxmi_azure_deploy

echo "[azure] Verifying HTTPS endpoint (waiting for Caddy ACME cert)..."
curl -fsS --retry 10 --retry-delay 5 --retry-all-errors -H "Authorization: Bearer ${API_TOKEN}" "https://${DOMAIN}/api/opencharts/health"
echo ""
echo "===================================================="
echo "AZURE VM    : ${VM_NAME} (${RG} / ${LOC})"
echo "PUBLIC IP   : ${PUB_IP}"
echo "SERVER URL  : https://${DOMAIN}"
echo "API TOKEN   : ${API_TOKEN}"
echo "===================================================="
