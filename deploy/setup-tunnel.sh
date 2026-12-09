#!/usr/bin/env bash
# Provod — настройка Cloudflare Tunnel из TUNNEL_TOKEN в .env.
#
# Вызывается из bootstrap.sh и cron-boot.sh:
#     bash deploy/setup-tunnel.sh /opt/provod
#
# Туннель должен быть создан в Cloudflare Zero Trust → Networks → Tunnels
# (тип «Cloudflared», remotely managed). Public hostname:
#     ваш домен  →  http://127.0.0.1:8002
#
# После этого панель открывается по https://ваш-домен, IP наружу не светится.

set -uo pipefail

APP_DIR="${1:-/opt/provod}"
ENV_FILE="$APP_DIR/.env"
UNIT=/etc/systemd/system/cloudflared-provod.service

if [ ! -f "$ENV_FILE" ]; then
    echo "==> $ENV_FILE не найден — туннель пропущен."
    exit 0
fi

TOKEN_VALUE="$(grep -E '^TUNNEL_TOKEN=' "$ENV_FILE" | tail -n1 | cut -d= -f2- | tr -d '\r')"
TOKEN_VALUE="${TOKEN_VALUE%\"}"
TOKEN_VALUE="${TOKEN_VALUE#\"}"

if [ -z "$TOKEN_VALUE" ] || [ "$TOKEN_VALUE" = "change-me" ]; then
    echo "==> TUNNEL_TOKEN не задан — Cloudflare Tunnel пропущен."
    echo "    Впишите токен в $ENV_FILE и перезапустите этот скрипт."
    exit 0
fi

echo "==> Cloudflare Tunnel"

ARCH="$(uname -m)"
case "$ARCH" in
    x86_64|amd64)  CF_FILE="cloudflared-linux-amd64" ;;
    aarch64|arm64) CF_FILE="cloudflared-linux-arm64" ;;
    armv7l|armv6l) CF_FILE="cloudflared-linux-arm" ;;
    *)
        echo "    Неизвестная архитектура $ARCH — туннель пропущен."
        exit 0
        ;;
esac

if ! command -v cloudflared >/dev/null 2>&1; then
    echo "    Скачиваю cloudflared ($CF_FILE)"
    if ! curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/$CF_FILE" -o /usr/local/bin/cloudflared; then
        echo "    Не удалось скачать cloudflared — туннель пропущен."
        exit 0
    fi
    chmod +x /usr/local/bin/cloudflared
fi

mkdir -p /etc/cloudflared
printf '%s\n' "TUNNEL_TOKEN=$TOKEN_VALUE" > /etc/cloudflared/provod.env
chmod 600 /etc/cloudflared/provod.env

cat > "$UNIT" <<'UNIT'
[Unit]
Description=Cloudflare Tunnel for Provod
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=/etc/cloudflared/provod.env
ExecStart=/usr/local/bin/cloudflared tunnel --no-autoupdate run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
if systemctl enable --now cloudflared-provod; then
    echo "    Туннель запущен. Откройте https://ваш-домен"
else
    echo "    Не удалось запустить туннель — проверьте токен и статус:"
    echo "    systemctl status cloudflared-provod"
fi
