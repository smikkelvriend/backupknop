#!/bin/bash
# Maakt een externe schijf klaar voor Backupknop.
# LET OP: alles op de gekozen schijf wordt gewist.
set -e
[ "$EUID" -eq 0 ] || { echo "Draai dit met sudo."; exit 1; }
LABEL=$(grep -s '^SCHIJF_LABEL=' /etc/backupknop.conf | cut -d= -f2); LABEL=${LABEL:-BACKUP}

if systemctl is-active --quiet backupknop && curl -s "localhost:$(grep -s '^POORT=' /etc/backupknop.conf | cut -d= -f2)/api/status" | grep -q '"fase": "bezig"'; then
  echo "Er loopt nu een backup. Wacht tot die klaar is."; exit 1
fi

echo "Aangesloten USB-schijven:"
echo
lsblk -dno NAME,SIZE,MODEL,TRAN | awk '$NF=="usb"{print "  /dev/"$0}'
echo
if ! lsblk -dno TRAN | grep -q usb; then echo "Geen USB-schijf gevonden. Steek hem in en probeer opnieuw."; exit 1; fi
read -rp "Welke schijf wil je gebruiken? (bijv. /dev/sdb): " DEV < /dev/tty
[ -b "$DEV" ] || { echo "$DEV bestaat niet."; exit 1; }
[ "$(lsblk -dno TRAN "$DEV")" = "usb" ] || { echo "$DEV is geen USB-schijf. Gestopt voor de veiligheid."; exit 1; }
ROOTDEV=$(lsblk -no PKNAME "$(findmnt -no SOURCE /)" 2>/dev/null | tail -1)
[ "/dev/$ROOTDEV" != "$DEV" ] || { echo "Dat is de systeemschijf! Gestopt."; exit 1; }

echo
echo "Welk formaat?"
echo "  1) NTFS  - ook te lezen op Windows (aanbevolen)"
echo "  2) ext4  - alleen Linux, iets sneller"
read -rp "Keuze [1]: " K < /dev/tty
K=${K:-1}
case "$K" in 1) FS=ntfs ;; 2) FS=ext4 ;; *) echo "Ongeldige keuze."; exit 1 ;; esac
if [ "$FS" = ntfs ] && ! command -v mkfs.ntfs >/dev/null; then
  echo "==> ntfs-3g installeren"; apt-get install -y ntfs-3g >/dev/null
fi

echo
lsblk "$DEV" -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT
echo
echo "ALLES op $DEV ($(lsblk -dno SIZE,MODEL "$DEV")) wordt GEWIST en wordt $FS."
read -rp "Typ WISSEN om door te gaan: " OK < /dev/tty
[ "$OK" = "WISSEN" ] || { echo "Afgebroken."; exit 1; }

for p in $(lsblk -lnpo NAME "$DEV" | tail -n +2); do umount "$p" 2>/dev/null || true; done
wipefs -a "$DEV" >/dev/null
if [ "$FS" = ntfs ]; then
  parted -s "$DEV" mklabel gpt mkpart "$LABEL" ntfs 0% 100% set 1 msftdata on
else
  parted -s "$DEV" mklabel gpt mkpart "$LABEL" ext4 0% 100%
fi
sleep 2; udevadm settle
PART=$(lsblk -lnpo NAME "$DEV" | tail -1)
if [ "$FS" = ntfs ]; then
  mkfs.ntfs -f -L "$LABEL" "$PART"
else
  mkfs.ext4 -F -L "$LABEL" -m 0 "$PART"
fi
udevadm settle
echo
echo "Klaar. De schijf heet nu '$LABEL' ($FS). Open de Backupknop-pagina; hij ziet de schijf binnen een paar seconden."
[ "$FS" = ntfs ] && echo "Tip: haal hem op Windows altijd weg via 'Veilig verwijderen', anders wil Linux hem niet koppelen."
