#!/usr/bin/env bash
# Provod — установка БЕЗ терминала, через /etc/cron.d.
#
# Как это работает:
#   1. Вы загружаете проект в /opt/provod (по FTP/SFTP).
#   2. Вы загружаете файл /etc/cron.d/provod-boot (см. deploy/provod-boot).
#   3. Cron сам, без единой команды, запускает этот скрипт раз в минуту.
#   4. Скрипт ставит зависимости, настраивает systemd и запускает сервис.
#   5. После успеха скрипт удаляет cron-файл и больше не запускается.
#
# Требуется доступ на запись в /etc/cron.d (то есть FTP/SFTP под root).
# Лог: /var/log/provod-boot.log

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a

APP_DIR="${APP_DIR:-/opt/provod}"
SERVICE_USER="${SERVICE_USER:-provod}"
LOG=/var/log/provod-boot.log

exec >>"$LOG" 2>&1
echo "=== $(date -u '+%Y-%m-%d %H:%M:%S') UTC: старт ==="

# Защита от параллельных запусков (cron может стартовать раз в минуту)
LOCK=/tmp/provod-boot.lock
exec 9>"$LOCK"
if ! flock -n 9; then
    echo "Уже выполняется другой экземпляр — выходим."
    exit 0
fi

# Уже установлено?
if [ -f "$APP_DIR/.installed" ]; then
    echo "Уже установлено — удаляю cron-файл."
    rm -f /etc/cron.d/provod-boot
    exit 0
fi

if [ ! -f "$APP_DIR/run.py" ]; then
    echo "ОШИБКА: не найден $APP_DIR/run.py — загрузите проект в $APP_DIR"
    exit 1
fi

cd "$APP_DIR" || exit 1

echo "==> apt-get update"
apt-get update

echo "==> системные пакеты"
apt-get install -y python3-venv python3-pip curl ca-certificates

echo "==> пользователь $SERVICE_USER"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd -r -m -d "$APP_DIR" -s /usr/sbin/nologin "$SERVICE_USER"
fi

echo "==> venv"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo "==> .env"
if [ ! -f .env ]; then
    cp .env.example .env
    echo "    Создан .env — поменяйте PANEL_PASSWORD и SECRET_KEY и перезапустите сервис."
fi

chown -R "$SERVICE_USER":"$SERVICE_USER" "$APP_DIR"

echo "==> systemd"
cp deploy/provod.service /etc/systemd/system/provod.service
systemctl daemon-reload

if systemctl enable --now provod; then
    echo "==> Сервис запущен через systemd"
    bash "$APP_DIR/deploy/setup-tunnel.sh" "$APP_DIR" || true
    touch "$APP_DIR/.installed"
    rm -f /etc/cron.d/provod-boot
    echo "=== ГОТОВО ==="
    exit 0
fi

echo "==> systemd недоступен, запускаю вручную через nohup"
nohup "$APP_DIR/.venv/bin/python" "$APP_DIR/run.py" >>/var/log/provod.log 2>&1 &
bash "$APP_DIR/deploy/setup-tunnel.sh" "$APP_DIR" || true
touch "$APP_DIR/.installed"
rm -f /etc/cron.d/provod-boot
echo "=== ГОТОВО (без автоперезапуска) ==="
