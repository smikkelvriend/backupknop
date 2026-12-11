#!/bin/bash
# Maakt een externe schijf klaar voor Backupknop (ext4, label BACKUP).
# LET OP: alles op de gekozen schijf wordt gewist.
set -e
[ "$EUID" -eq 0 ] || { echo "Draai dit met sudo."; exit 1; }
LABEL=$(grep -s '^SCHIJF_LABEL=' /etc/backupknop.conf | cut -d= -f2); LABEL=${LABEL:-BACKUP}

echo "Aangesloten USB-schijven:"
echo
lsblk -dno NAME,SIZE,MODEL,TRAN | awk '$NF=="usb"{print "  /dev/"$0}'
echo
if ! lsblk -dno TRAN | grep -q usb; then echo "Geen USB-schijf gevonden. Steek hem in en probeer opnieuw."; exit 1; fi
read -rp "Welke schijf wil je gebruiken? (bijv. /dev/sdb): " DEV
[ -b "$DEV" ] || { echo "$DEV bestaat niet."; exit 1; }
[ "$(lsblk -dno TRAN "$DEV")" = "usb" ] || { echo "$DEV is geen USB-schijf. Gestopt voor de veiligheid."; exit 1; }
ROOTDEV=$(lsblk -no PKNAME "$(findmnt -no SOURCE /)" 2>/dev/null | tail -1)
[ "/dev/$ROOTDEV" != "$DEV" ] || { echo "Dat is de systeemschijf! Gestopt."; exit 1; }

echo
lsblk "$DEV" -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT
echo
echo "ALLES op $DEV ($(lsblk -dno SIZE,MODEL "$DEV")) wordt GEWIST."
read -rp "Typ WISSEN om door te gaan: " OK
[ "$OK" = "WISSEN" ] || { echo "Afgebroken."; exit 1; }

for p in $(lsblk -lnpo NAME "$DEV" | tail -n +2); do umount "$p" 2>/dev/null || true; done
wipefs -a "$DEV" >/dev/null
parted -s "$DEV" mklabel gpt mkpart backup ext4 0% 100%
sleep 2; udevadm settle
PART=$(lsblk -lnpo NAME "$DEV" | tail -1)
mkfs.ext4 -F -L "$LABEL" -m 0 "$PART"
udevadm settle
echo
echo "Klaar. De schijf heet nu '$LABEL'. Open de Backupknop-pagina; hij zou de schijf nu moeten zien."
