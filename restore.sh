#!/bin/bash
# ==========================================
# Полное восстановление бота XYZvpn + x-ui
# Запускать на ЧИСТОМ Ubuntu 22.04 VPS
# ==========================================
set -e

BACKUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo "📁 Бэкап: $BACKUP_DIR"

echo "📦 Обновляю систему и ставлю базовые пакеты..."
apt update && apt upgrade -y
apt install -y curl wget git nano ufw sqlite3 ca-certificates

echo "🐳 Ставлю Docker..."
curl -fsSL https://get.docker.com | sh

echo "🌐 Ставлю nginx-full и certbot..."
apt install -y nginx-full certbot

echo "⚙️  Восстанавливаю nginx конфиг..."
tar xzf $BACKUP_DIR/nginx.tar.gz -C /etc
nginx -t
systemctl restart nginx
systemctl enable nginx

echo "🔐 Восстанавливаю SSL-сертификаты..."
tar xzf $BACKUP_DIR/letsencrypt.tar.gz -C /etc

echo "📊 Восстанавливаю x-ui..."

# Пробуем полный бэкап (бинарники + скрипты)
if [ -f $BACKUP_DIR/x-ui-full.tar.gz ]; then
    echo "  → Распаковываю полный бэкап x-ui (та же версия)..."
    tar xzf $BACKUP_DIR/x-ui-full.tar.gz -C /usr/local
    tar xzf $BACKUP_DIR/etc-x-ui.tar.gz -C /etc
else
    echo "  → Полного бэкапа x-ui нет, ставлю свежую..."
    bash <(curl -Ls https://raw.githubusercontent.com/mhsanaei/3x-ui/master/install.sh)
    sleep 5
    systemctl stop x-ui
    mkdir -p /etc/x-ui
    cp $BACKUP_DIR/x-ui.db /etc/x-ui/x-ui.db
fi

# Восстанавливаем systemd unit
cp $BACKUP_DIR/x-ui.service /etc/systemd/system/x-ui.service

# Crontab (если есть)
if [ -f $BACKUP_DIR/crontab.txt ] && [ -s $BACKUP_DIR/crontab.txt ] && [ "$(cat $BACKUP_DIR/crontab.txt)" != "no crontab" ]; then
    crontab $BACKUP_DIR/crontab.txt
fi
systemctl daemon-reload
systemctl enable x-ui
systemctl restart x-ui

echo "🤖 Восстанавливаю бота..."
mkdir -p /root/matvpnbot
cd /root
tar xzf $BACKUP_DIR/bot-code.tar.gz -C /root/matvpnbot
cp $BACKUP_DIR/bot.env /root/matvpnbot/.env
cp $BACKUP_DIR/docker-compose.yml /root/matvpnbot/docker-compose.yml

cd /root/matvpnbot
docker compose up -d --build

echo "⏳ Ждём Postgres..."
sleep 15

echo "💾 Восстанавливаю базу данных..."
DB_USER="${DB_USER:-vpnbot}"
DB_NAME="${DB_NAME:-vpnbotdb}"
docker compose exec -T db psql -U "$DB_USER" -d "$DB_NAME" < "$BACKUP_DIR/postgres.sql"

docker compose restart bot

echo ""
echo "✅ Восстановление завершено!"
echo ""
echo "=== Docker ==="
docker compose ps
echo ""
echo "=== Порты ==="
ss -tlnp | grep -E ':443|:8443|:8444'
echo ""
echo "=== HTTPS ==="
curl -s -o /dev/null -w "bot 443: %{http_code}\n" "https://${BOT_DOMAIN:-bot.example.com}/"
curl -s -o /dev/null -w "smerch: %{http_code}\n" "https://${BOT_DOMAIN:-bot.example.com}/payments/smerch"
echo ""
echo "=== Логи бота ==="
docker compose logs --tail=20 bot
