#!/usr/bin/env bash
set -euo pipefail

# Idempotent OCI Always Free ARM64 provisioning & bootstrap script for ap-hyderabad-1.
# Reuses the already-created VCN & Subnet. Handles capacity checks cleanly without hitting 429 limits.

OCI="${OCI:-/home/mango/bin/oci}"
TENANCY=$(awk -F= '/^tenancy=/{print $2}' ~/.oci/config | tr -d ' \r')
AD="OuFv:AP-HYDERABAD-1-AD-1"
SUBNET_ID="ocid1.subnet.oc1.ap-hyderabad-1.aaaaaaaalk5lduzigwapaxvvxw2hz75qtcncffl76xodtsdfwtvegt6bl3wq"
ARM_IMG="ocid1.image.oc1.ap-hyderabad-1.aaaaaaaahanfxvzochplaqwhktvpmxglwbpifqxqyrjtdyipgtcg47gacpva"
RETRY_SECONDS="${RETRY_SECONDS:-60}"
MAX_TRIES="${MAX_TRIES:-0}" # 0 = retry until provisioned

if [[ ! -f ~/.ssh/laxmi_oci_deploy ]]; then
  ssh-keygen -t ed25519 -N "" -f ~/.ssh/laxmi_oci_deploy -C "laxmi-github-deploy"
fi

AUTH_KEYS=$(mktemp)
trap 'rm -f "$AUTH_KEYS"' EXIT
cat ~/.ssh/id_ed25519.pub ~/.ssh/laxmi_oci_deploy.pub > "$AUTH_KEYS"

EXISTING_ID=$($OCI compute instance list --compartment-id "$TENANCY" --display-name "laxmi-arm-server" --lifecycle-state RUNNING --query 'data[0].id' --raw-output 2>/dev/null || true)
if [[ -n "$EXISTING_ID" && "$EXISTING_ID" != "None" ]]; then
  INST_ID="$EXISTING_ID"
  echo "[oci] Found existing running instance: $INST_ID"
else
  ATTEMPT=0
  INST_ID=""
  while true; do
    ATTEMPT=$((ATTEMPT + 1))
    for CFG in "4:24" "2:12" "1:6"; do
      OCPU="${CFG%%:*}"
      MEM="${CFG##*:}"
      CAP_STATUS=$($OCI compute compute-capacity-report create \
        --availability-domain "$AD" \
        --compartment-id "$TENANCY" \
        --shape-availabilities "[{\"instanceShape\":\"VM.Standard.A1.Flex\",\"instanceShapeConfig\":{\"ocpus\":${OCPU},\"memoryInGBs\":${MEM}}}]" \
        --query 'data."shape-availabilities"[0]."availability-status"' --raw-output 2>/dev/null || echo "UNKNOWN")
      if [[ "$CAP_STATUS" == "AVAILABLE" ]]; then
        echo "[oci] Capacity AVAILABLE for ${OCPU} OCPU / ${MEM} GB! Launching..."
        INST_ID=$($OCI --no-retry compute instance launch \
          --compartment-id "$TENANCY" \
          --availability-domain "$AD" \
          --display-name "laxmi-arm-server" \
          --shape "VM.Standard.A1.Flex" \
          --shape-config "{\"ocpus\":${OCPU},\"memoryInGBs\":${MEM}}" \
          --image-id "$ARM_IMG" \
          --boot-volume-size-in-gbs 100 \
          --subnet-id "$SUBNET_ID" \
          --assign-public-ip true \
          --ssh-authorized-keys-file "$AUTH_KEYS" \
          --wait-for-state RUNNING \
          --query "data.id" --raw-output)
        break
      fi
    done
    [[ -n "$INST_ID" ]] && break
    echo "[oci] Attempt #${ATTEMPT}: ap-hyderabad-1 VM.Standard.A1.Flex still OUT_OF_HOST_CAPACITY."
    if (( MAX_TRIES > 0 && ATTEMPT >= MAX_TRIES )); then
      exit 1
    fi
    sleep "$RETRY_SECONDS"
  done
fi

PUB_IP=$($OCI compute instance list-vnics --instance-id "$INST_ID" --query 'data[0]."public-ip"' --raw-output)
echo "[oci] Instance RUNNING! Public IP: $PUB_IP"

echo "[oci] Waiting for SSH on ubuntu@${PUB_IP}..."
for _ in $(seq 1 30); do
  if ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5 -i ~/.ssh/laxmi_oci_deploy "ubuntu@${PUB_IP}" "echo ok" >/dev/null 2>&1; then
    break
  fi
  sleep 5
done

echo "[oci] Uploading bootstrap script & local secrets..."
scp -i ~/.ssh/laxmi_oci_deploy deploy/oci-bootstrap.sh "ubuntu@${PUB_IP}:/tmp/oci-bootstrap.sh"
ssh -i ~/.ssh/laxmi_oci_deploy "ubuntu@${PUB_IP}" "bash /tmp/oci-bootstrap.sh https://github.com/Space-Dev0/laxmi.git ${PUB_IP}"

API_TOKEN=$(openssl rand -hex 24)
if [[ -f config.local.yaml ]]; then
  scp -i ~/.ssh/laxmi_oci_deploy config.local.yaml "ubuntu@${PUB_IP}:/opt/laxmi/config.local.yaml"
fi
if [[ -f instrument_master.csv ]]; then
  scp -i ~/.ssh/laxmi_oci_deploy instrument_master.csv "ubuntu@${PUB_IP}:/opt/laxmi/instrument_master.csv"
fi

ssh -i ~/.ssh/laxmi_oci_deploy "ubuntu@${PUB_IP}" "sudo tee /etc/laxmi/laxmi.env >/dev/null <<EOF
LAXMI_API_TOKEN=${API_TOKEN}
LAXMI_OPENCHARTS_HOST=127.0.0.1
LAXMI_OPENCHARTS_PORT=8787
LAXMI_HEADLESS=1
EOF
sudo chown ubuntu:ubuntu /etc/laxmi/laxmi.env
sudo chmod 600 /etc/laxmi/laxmi.env
sudo systemctl restart laxmi"

echo "[oci] Setting GitHub Actions secrets via gh..."
gh secret set OCI_HOST --body "$PUB_IP"
gh secret set OCI_USER --body "ubuntu"
gh secret set OCI_SSH_KEY < ~/.ssh/laxmi_oci_deploy

echo "[oci] Verifying HTTPS endpoint (waiting up to ~40s for Caddy TLS)..."
curl -fsS --retry 8 --retry-delay 5 --retry-all-errors -H "Authorization: Bearer ${API_TOKEN}" "https://${PUB_IP}.sslip.io/api/opencharts/health"
echo ""
echo "===================================================="
echo "SERVER URL: https://${PUB_IP}.sslip.io"
echo "API TOKEN : ${API_TOKEN}"
echo "===================================================="
