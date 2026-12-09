#!/usr/bin/env bash
# Provod — установка одной командой на Ubuntu/Debian.
#
# Проект уже должен быть загружен в каталог (по умолчанию /opt/provod).
# Запуск от root:
#
#   sudo bash /opt/provod/deploy/bootstrap.sh
#
# Скрипт идемпотентен: его можно запускать повторно.

set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a

APP_DIR="${APP_DIR:-/opt/provod}"
SERVICE_USER="${SERVICE_USER:-provod}"

if [ "$(id -u)" -ne 0 ]; then
    echo "Запустите от root: sudo bash deploy/bootstrap.sh"
    exit 1
fi

if [ ! -f "$APP_DIR/run.py" ]; then
    echo "Не найден $APP_DIR/run.py — загрузите проект в $APP_DIR"
    exit 1
fi

cd "$APP_DIR"

echo "==> Системные пакеты"
apt-get update
apt-get install -y python3-venv python3-pip curl ca-certificates

echo "==> Пользователь $SERVICE_USER"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd -r -m -d "$APP_DIR" -s /usr/sbin/nologin "$SERVICE_USER"
fi

echo "==> Виртуальное окружение"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo "==> Конфигурация .env"
if [ ! -f .env ]; then
    cp .env.example .env
    echo "    Создан $APP_DIR/.env — ОБЯЗАТЕЛЬНО поменяйте PANEL_PASSWORD и SECRET_KEY."
else
    echo "    .env уже существует — не трогаю."
fi

chown -R "$SERVICE_USER":"$SERVICE_USER" "$APP_DIR"

echo "==> systemd"
cp deploy/provod.service /etc/systemd/system/provod.service
systemctl daemon-reload
systemctl enable --now provod

echo "==> Cloudflare Tunnel"
bash "$APP_DIR/deploy/setup-tunnel.sh" "$APP_DIR" || true

echo "==> Статус"
systemctl --no-pager --full status provod || true

echo
echo "Готово. Панель слушает http://127.0.0.1:8002"
echo "Публичный доступ — по домену через Cloudflare Tunnel (если задан TUNNEL_TOKEN)."
echo "После правки $APP_DIR/.env выполните: systemctl restart provod"
