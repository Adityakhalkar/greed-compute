#!/usr/bin/env bash
# One-command server setup for greed-compute. Run again to update.
#
# Made for Oracle Cloud Always Free (Ampere A1, Ubuntu 22.04/24.04, ARM64);
# works on any Ubuntu VM. Before running:
#   - Oracle only: in the VCN's security list, allow ingress TCP 80 and 443.
#   - Own domain (optional): an A record pointing at this server's public IP. Without
#     one, the API gets a free <ip>.sslip.io hostname, also with HTTPS.
#
#   curl -fsSL https://raw.githubusercontent.com/Adityakhalkar/greed-compute/main/deploy/setup.sh \
#     | sudo bash -s -- [api.example.com]
set -euo pipefail

BRANCH="${GREED_BRANCH:-main}"
DIR=/opt/greed-compute

DOMAIN="${1:-}"
if [ -z "$DOMAIN" ] && [ -f "$DIR/.env" ]; then   # rerun: keep the configured domain
  DOMAIN=$(grep '^GREED_DOMAIN=' "$DIR/.env" | cut -d= -f2)
fi
if [ -z "$DOMAIN" ]; then
  IP=$(curl -fsS https://api.ipify.org)
  DOMAIN="${IP//./-}.sslip.io"   # resolves to $IP; Let's Encrypt issues for it
fi

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

echo "== Docker"
command -v docker >/dev/null || curl -fsSL https://get.docker.com | sh
systemctl enable --now docker

echo "== Firewall (Oracle's Ubuntu images reject everything but SSH in iptables)"
for port in 80 443; do
  iptables -C INPUT -p tcp --dport "$port" -j ACCEPT 2>/dev/null \
    || iptables -I INPUT -p tcp --dport "$port" -j ACCEPT
done
command -v netfilter-persistent >/dev/null && netfilter-persistent save >/dev/null || true

echo "== Code ($BRANCH)"
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" fetch -q origin "$BRANCH" && git -C "$DIR" checkout -q "$BRANCH" && git -C "$DIR" reset -q --hard "origin/$BRANCH"
else
  git clone -q -b "$BRANCH" https://github.com/Adityakhalkar/greed-compute.git "$DIR"
fi
cd "$DIR"

if [ -f .env ] && ! grep -q "^GREED_DOMAIN=$DOMAIN$" .env; then
  echo "== Domain changed to $DOMAIN"
  sed -i -e "s|^GREED_DOMAIN=.*|GREED_DOMAIN=$DOMAIN|" \
         -e "s|^GREED_PUBLIC_URL=.*|GREED_PUBLIC_URL=https://$DOMAIN|" \
         -e "s|^GREED_BASE_URL=.*|GREED_BASE_URL=https://$DOMAIN|" .env
fi
if [ ! -f .env ]; then
  echo "== Config (.env, first run)"
  ADMIN_KEY="gca_$(openssl rand -hex 24)"
  sed -e "s|^GREED_DOMAIN=.*|GREED_DOMAIN=$DOMAIN|" \
      -e "s|^GREED_PUBLIC_URL=.*|GREED_PUBLIC_URL=https://$DOMAIN|" \
      -e "s|^GREED_BASE_URL=.*|GREED_BASE_URL=https://$DOMAIN|" \
      -e "s|^GREED_ADMIN_KEY=.*|GREED_ADMIN_KEY=$ADMIN_KEY|" \
      deploy/env.example > .env
  chmod 600 .env
fi

echo "== Build and start (first build takes ~10 minutes)"
docker compose up -d --build

echo "== Waiting for the API"
for _ in $(seq 90); do
  docker compose exec -T api python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/v1/health')" 2>/dev/null && break
  sleep 2
done
docker compose exec -T api python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/v1/health').read().decode())"

cat <<EOF

Running. HTTPS comes up once DNS for $DOMAIN reaches this server:
  curl https://$DOMAIN/v1/health

Admin key (create/revoke API keys) is GREED_ADMIN_KEY in $DIR/.env:
  curl -X POST https://$DOMAIN/v1/admin/keys -H "X-Admin-Key: \$KEY" \\
       -H 'Content-Type: application/json' -d '{"name":"me"}'

Logs:    cd $DIR && docker compose logs -f api
Update:  rerun this script
Config:  edit $DIR/.env (GitHub OAuth, Stripe), then: docker compose up -d
EOF
