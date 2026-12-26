#!/usr/bin/env bash
set -euo pipefail

# Usage: ./scripts/deploy_azure.sh <vm_ip> [vm_user] [ssh_key_path] [domain]
VM_HOST="${1:?Usage: $0 <vm_ip> [vm_user] [ssh_key_path] [domain]}"
VM_USER="${2:-azureuser}"
KEY_PATH="${3:-$HOME/.ssh/last-token-vm_key.pem}"
DOMAIN="${4:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "Uploading $PROJECT_DIR -> $VM_USER@$VM_HOST:~/the-last-token ..."
cd "$PROJECT_DIR"
tar --exclude='data' --exclude='__pycache__' --exclude='*.pyc' -czf - . \
  | ssh -i "$KEY_PATH" -o StrictHostKeyChecking=accept-new "$VM_USER@$VM_HOST" \
    "mkdir -p ~/the-last-token && tar -xzf - -C ~/the-last-token"

if [ -n "$DOMAIN" ]; then
  PUBLIC_URL="https://$DOMAIN"
  DOMAIN_LINE="DOMAIN=$DOMAIN"
else
  PUBLIC_URL="http://$VM_HOST"
  DOMAIN_LINE="DOMAIN=:80"
fi

echo "Configuring production .env (PUBLIC_URL=$PUBLIC_URL) and launching containers..."
ssh -i "$KEY_PATH" "$VM_USER@$VM_HOST" "bash -s" <<EOF
set -euo pipefail
cd ~/the-last-token
sed -i 's/\r$//' .env Caddyfile docker-compose.yml Dockerfile
grep -q '^PUBLIC_URL=' .env && sed -i "s|^PUBLIC_URL=.*|PUBLIC_URL=$PUBLIC_URL|" .env || echo "PUBLIC_URL=$PUBLIC_URL" >> .env
grep -q '^DOMAIN=' .env && sed -i "s|^DOMAIN=.*|$DOMAIN_LINE|" .env || echo "$DOMAIN_LINE" >> .env
sudo docker compose up -d --build
sudo docker compose ps
EOF
