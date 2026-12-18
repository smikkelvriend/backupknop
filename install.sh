#!/bin/bash
# Installeert of werkt Backupknop bij op de server.
#
#   Vanaf GitHub (ook vanaf je telefoon via Termius):
#     curl -fsSL https://raw.githubusercontent.com/smikkelvriend/backupknop/main/install.sh | sudo bash
#
#   Of vanuit een gedownloade map:
#     sudo bash install.sh
set -e
[ "$EUID" -eq 0 ] || { echo "Draai dit met sudo."; exit 1; }
REPO="smikkelvriend/backupknop"
RAW="https://raw.githubusercontent.com/$REPO/main"

# Via curl | bash altijd de nieuwste van GitHub; anders de bestanden naast dit script.
if [ -n "${BASH_SOURCE[0]}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  BRON="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
else
  BRON=/nonexistent
fi
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
for f in backupknop.py schijf-voorbereiden.sh; do
  if [ -f "$BRON/$f" ]; then cp "$BRON/$f" "$TMP/$f"
  else echo "==> $f downloaden van GitHub"; curl -fsSL "$RAW/$f?t=$(date +%s)" -o "$TMP/$f"; fi
done
python3 -m py_compile "$TMP/backupknop.py"

echo "==> Pakketten (rsync, screen, udisks2, ntfs-3g)"
apt-get install -y rsync screen udisks2 ntfs-3g >/dev/null

echo "==> Programma naar /opt/backupknop"
install -d /opt/backupknop
install -m 755 "$TMP/backupknop.py" /opt/backupknop/backupknop.py
install -m 755 "$TMP/schijf-voorbereiden.sh" /opt/backupknop/schijf-voorbereiden.sh

if [ ! -f /etc/backupknop.conf ]; then
  echo "==> Instellingen maken in /etc/backupknop.conf"
  IMMICH=$(docker inspect immich_server --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' 2>/dev/null || true)
  [ -n "$IMMICH" ] || IMMICH=/home/floyd/immich-app
  TSIP=$(tailscale ip -4 2>/dev/null | head -1 || true)
  [ -n "$TSIP" ] || TSIP=$(hostname -I | awk '{print $1}')
  TOPIC="backup-$(hostname)-$(head -c 6 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  cat > /etc/backupknop.conf <<EOF
# Backupknop-instellingen. De meeste pas je aan via het tandwiel op de pagina.
# Handmatig gewijzigd? Dan:  sudo systemctl restart backupknop
CONF_VERSIE=2
POORT=8770
SCHIJF_LABEL=BACKUP
KOPPELPUNT=/mnt/backupschijf
BEWAAR_AANTAL=5

IMMICH_MAP=$IMMICH
IMMICH_DB_CONTAINER=immich_postgres
IMMICH_CACHE_OVERSLAAN=1

MC_MAP=/opt/minecraft
MC_GEBRUIKER=minecraft
MC_SCREEN=mc
MC_SERVICE=minecraft
MC_PAUZEREN=1

NC_MAP=/opt/nextcloud
NC_APP_CONTAINER=nextcloud_app
NC_DB_CONTAINER=nextcloud_db

NTFY_TOPIC=$TOPIC
NTFY_SERVER=https://ntfy.sh
PAGINA_URL=http://$TSIP:8770

UITZETTEN_NA_AFLOOP=0
AUTO_START=0
MELDING_INPLUGGEN=1
HERINNERING_DAGEN=14
TEMPO=normaal

GITHUB_REPO=$REPO
GITHUB_BRANCH=main
EOF
elif ! grep -q '^CONF_VERSIE=2' /etc/backupknop.conf; then
  echo "==> Instellingen bijwerken naar versie 2"
  # Schijf niet meer standaard uitzetten (dan zag de server hem niet meer tot opnieuw insteken)
  sed -i 's/^UITZETTEN_NA_AFLOOP=.*/UITZETTEN_NA_AFLOOP=0/' /etc/backupknop.conf
  echo "CONF_VERSIE=2" >> /etc/backupknop.conf
  grep -q '^GITHUB_REPO=' /etc/backupknop.conf || echo "GITHUB_REPO=$REPO" >> /etc/backupknop.conf
fi

echo "==> Service"
cat > /etc/systemd/system/backupknop.service <<'EOF'
[Unit]
Description=Backupknop (backup naar externe schijf)
After=network-online.target docker.service
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/backupknop/backupknop.py
Restart=always
RestartSec=3
KillMode=mixed
TimeoutStopSec=90
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable backupknop >/dev/null 2>&1
systemctl restart backupknop

P=$(grep -s '^POORT=' /etc/backupknop.conf | cut -d= -f2); P=${P:-8770}
if ufw status 2>/dev/null | grep -q "Status: active"; then
  echo "==> Firewall: poort $P open voor Tailscale en je thuisnetwerk"
  ufw allow in on tailscale0 to any port "$P" proto tcp >/dev/null
  NET=$(ip -o -f inet addr show scope global | grep -v tailscale | awk '{print $4}' | head -1)
  [ -n "$NET" ] && ufw allow from "$(python3 -c "import ipaddress;print(ipaddress.ip_interface('$NET').network)")" to any port "$P" proto tcp >/dev/null
fi

URL=$(grep -s '^PAGINA_URL=' /etc/backupknop.conf | cut -d= -f2)
TOP=$(grep -s '^NTFY_TOPIC=' /etc/backupknop.conf | cut -d= -f2)
echo
echo "Klaar! Backupknop $(grep -m1 '^VERSIE' /opt/backupknop/backupknop.py | cut -d'"' -f2) draait."
echo "Open op je telefoon:  $URL"
[ -n "$TOP" ] && echo "ntfy-topic voor meldingen:  $TOP"
echo "Volgende updates kun je via de pagina installeren (tandwiel > Programma-update)."
