#!/bin/bash
# Installeert Nextcloud (je eigen "Google Drive") met Docker, zo ingericht dat Backupknop het meeneemt.
#
#   Vanaf je telefoon via Termius:
#     curl -fsSL https://raw.githubusercontent.com/smikkelvriend/backupknop/main/nextcloud-installeren.sh | sudo bash
#
# Nog een keer draaien kan geen kwaad: wachtwoorden en bestanden blijven staan, alleen de containers
# worden (bijgewerkt en) opnieuw gestart.
set -e
[ "$EUID" -eq 0 ] || { echo "Draai dit met sudo."; exit 1; }
MAP=${NC_MAP:-/opt/nextcloud}

command -v docker >/dev/null || { echo "Docker niet gevonden. Die heb je ook voor Immich nodig; installeer eerst Docker."; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "'docker compose' werkt niet. Installeer de compose-plugin (apt-get install docker-compose-plugin)."; exit 1; }

wachtwoord() { head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24; }
poort_vrij() { ! ss -ltnH "( sport = :$1 )" 2>/dev/null | grep -q . && ! grep -rqs "$1" /opt/minecraft/plugins/squaremap/config.yml; }   # 8080 = standaard van squaremap

install -d -m 755 "$MAP"
install -d -m 750 -o 33 -g 33 "$MAP/app" "$MAP/data"   # 33 = www-data in de Nextcloud-container
install -d -m 700 "$MAP/db"

if [ ! -f "$MAP/.env" ]; then
  echo "==> Instellingen maken in $MAP/.env"
  POORT=8081; while ! poort_vrij "$POORT"; do POORT=$((POORT + 1)); done
  TSIP=$(tailscale ip -4 2>/dev/null | head -1 || true)
  TSNAAM=$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys;print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)
  LANIP=$(hostname -I | awk '{print $1}')
  DOMEINEN=$(echo "localhost $TSIP $TSNAAM $LANIP $(hostname)" | xargs)
  ADMINWW=$(wachtwoord)
  umask 077
  cat > "$MAP/.env" <<EOF
# Nextcloud-instellingen (gemaakt door nextcloud-installeren.sh). Alleen leesbaar voor root.
NC_POORT=$POORT
POSTGRES_DB=nextcloud
POSTGRES_USER=nextcloud
POSTGRES_PASSWORD=$(wachtwoord)
NEXTCLOUD_ADMIN_USER=admin
NEXTCLOUD_ADMIN_PASSWORD=$ADMINWW
NEXTCLOUD_TRUSTED_DOMAINS="$DOMEINEN"
EOF
  umask 022
fi
# .env niet als bash-script inlezen (de lijst met domeinen bevat spaties); alleen wat we nodig hebben.
lees() { grep -m1 "^$1=" "$MAP/.env" | cut -d= -f2- | sed 's/^"//; s/"$//'; }
NC_POORT=$(lees NC_POORT)
NEXTCLOUD_ADMIN_USER=$(lees NEXTCLOUD_ADMIN_USER)
NEXTCLOUD_ADMIN_PASSWORD=$(lees NEXTCLOUD_ADMIN_PASSWORD)
# Nog nooit afgerond geïnstalleerd? Dan aan het eind de inloggegevens laten zien.
grep -qs "'installed' => true" "$MAP/app/config/config.php" || NIEUW=1

echo "==> docker-compose.yml"
cat > "$MAP/docker-compose.yml" <<'EOF'
# Nextcloud voor Backupknop. Bestanden staan in ./data, de configuratie in ./app/config.
# Backupknop dumpt de database (./db wordt nooit live gekopieerd).
services:
  db:
    image: postgres:16-alpine
    container_name: nextcloud_db
    restart: unless-stopped
    environment:
      POSTGRES_DB: ${POSTGRES_DB}
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    volumes:
      - ./db:/var/lib/postgresql/data

  redis:
    image: redis:7-alpine
    container_name: nextcloud_redis
    restart: unless-stopped

  app:
    image: nextcloud:stable-apache
    container_name: nextcloud_app
    restart: unless-stopped
    depends_on: [db, redis]
    ports:
      - "${NC_POORT}:80"
    environment:
      POSTGRES_HOST: db
      POSTGRES_DB: ${POSTGRES_DB}
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      REDIS_HOST: redis
      NEXTCLOUD_ADMIN_USER: ${NEXTCLOUD_ADMIN_USER}
      NEXTCLOUD_ADMIN_PASSWORD: ${NEXTCLOUD_ADMIN_PASSWORD}
      NEXTCLOUD_TRUSTED_DOMAINS: ${NEXTCLOUD_TRUSTED_DOMAINS}
      PHP_UPLOAD_LIMIT: 16G
      PHP_MEMORY_LIMIT: 1G
    volumes:
      - ./app:/var/www/html
      - ./data:/var/www/html/data

  cron:
    image: nextcloud:stable-apache
    container_name: nextcloud_cron
    restart: unless-stopped
    depends_on: [app]
    entrypoint: /cron.sh
    volumes:
      - ./app:/var/www/html
      - ./data:/var/www/html/data
EOF

echo "==> Containers downloaden en starten (de eerste keer duurt dit een paar minuten)"
cd "$MAP"
docker compose pull -q
docker compose up -d

echo "==> Wachten tot Nextcloud klaar is met installeren"
occ() { docker exec -u www-data nextcloud_app php occ "$@"; }
for i in $(seq 1 120); do
  if occ status --output=json 2>/dev/null | grep -q '"installed":true'; then KLAAR=1; break; fi
  sleep 5
done
[ -n "$KLAAR" ] || { echo "Nextcloud is na 10 minuten nog niet klaar. Kijk met: docker logs nextcloud_app"; exit 1; }

echo "==> Afstellen"
occ background:cron >/dev/null
occ config:system:set default_phone_region --value=NL >/dev/null
occ config:system:set maintenance_window_start --type=integer --value=2 >/dev/null
occ db:add-missing-indices >/dev/null 2>&1 || true

if ufw status 2>/dev/null | grep -q "Status: active"; then
  echo "==> Firewall: poort $NC_POORT open voor Tailscale en je thuisnetwerk"
  ufw allow in on tailscale0 to any port "$NC_POORT" proto tcp >/dev/null
  NET=$(ip -o -f inet addr show scope global | grep -v tailscale | awk '{print $4}' | head -1)
  [ -n "$NET" ] && ufw allow from "$(python3 -c "import ipaddress;print(ipaddress.ip_interface('$NET').network)")" to any port "$NC_POORT" proto tcp >/dev/null
fi

if systemctl is-active --quiet backupknop; then
  systemctl restart backupknop   # zodat de pagina Nextcloud meteen als bron ziet
fi

ADRES=$(tailscale ip -4 2>/dev/null | head -1 || true); [ -n "$ADRES" ] || ADRES=$(hostname -I | awk '{print $1}')
echo
echo "Klaar! Nextcloud draait."
echo "  Adres (ook in de telefoonapp):  http://$ADRES:$NC_POORT"
if [ -n "$NIEUW" ]; then
  echo "  Gebruiker:   $NEXTCLOUD_ADMIN_USER"
  echo "  Wachtwoord:  $NEXTCLOUD_ADMIN_PASSWORD"
  echo "  (staat ook in $MAP/.env; verander hem na het inloggen via je profiel > Beveiliging)"
fi
echo "  Telefoon: installeer de app 'Nextcloud' uit de Play Store en vul het adres hierboven in."
echo "  Backup:   Backupknop neemt Nextcloud vanaf versie 1.5 vanzelf mee (tandwiel > Bronnen)."
