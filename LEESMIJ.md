# Backupknop

Backup van je Immich-foto's, je Minecraft-server en je Nextcloud naar een externe schijf. Je start hem vanaf je telefoon en ziet daar ook de voortgang.

**Alles blijft gewoon aan tijdens de backup:**
- **Minecraft** blijft online. Backupknop slaat de wereld eerst op (`save-all flush`) en zet het automatisch opslaan even uit (`save-off`) zolang de wereld gekopieerd wordt. Daarna gaat het weer aan, ook na een fout, een stop of een herstart.
- **Immich** blijft draaien. De database wordt live gedumpt met `pg_dumpall`; dat geeft altijd een kloppende momentopname.
- **Nextcloud** blijft ook draaien: eerst de database (live dump), dan de bestanden. Wil je een perfect kloppende kopie, zet dan **Onderhoudsmodus tijdens kopiëren** aan; Nextcloud is dan even niet bereikbaar.

## Nextcloud installeren (je eigen Google Drive)
Op de server, ook vanaf je telefoon via Termius:
```bash
curl -fsSL https://raw.githubusercontent.com/smikkelvriend/backupknop/main/nextcloud-installeren.sh | sudo bash
```
Dit zet Nextcloud met Docker in `/opt/nextcloud` (bestanden in `data/`, database in een eigen container). Aan het eind zie je het adres, de gebruikersnaam en het wachtwoord. Installeer op je telefoon de app **Nextcloud** uit de Play Store en vul dat adres in. Backupknop neemt Nextcloud daarna vanzelf mee.

## Installeren of bijwerken

Op de server, ook vanaf je telefoon via Termius:
```bash
curl -fsSL https://raw.githubusercontent.com/smikkelvriend/backupknop/main/install.sh | sudo bash
```
Daarna werk je hem bij via de pagina: **tandwiel → Programma-update**. Staat er een nieuwe versie klaar, dan zie je bovenaan een rode balk met een knop **Updaten**.

**Nieuwe schijf?** Maak hem eenmalig klaar. Je kiest daarbij NTFS (ook leesbaar op Windows) of ext4. Dit **wist de schijf**:
```bash
sudo /opt/backupknop/schijf-voorbereiden.sh
```

## Gebruik
1. Steek de schijf in de server. Na een paar seconden staat er **schijf aangesloten**. Heb je ntfy, dan krijg je ook een melding.
2. Tik op **Backup maken**. Je ziet de voortgang per stap, de snelheid, hoe lang het nog duurt en hoe laat hij ongeveer klaar is.
3. Klaar? Tik op **Schijf uitzetten** en haal hem eruit.

Alleen wat nieuw of gewijzigd is wordt gekopieerd. Toch is elke backup op de schijf een complete kopie van dat moment, en er blijven er een aantal bewaard (dat stel je in).

## Instellingen (tandwiel)
| Groep | Instelling |
|---|---|
| Bronnen | Immich (foto's, video's, database), Minecraft-server en Nextcloud, elk aan of uit. Een uitgezette bron neemt de vorige versie mee, zodat elke backup compleet blijft |
| Uitsluiten | Miniaturen en transcodes van Immich (`thumbs/`, `encoded-video/`), voorbeelden van Nextcloud (`appdata_*/preview/`) |
| Planning | Starten bij aansluiten van de schijf; herinnering na X dagen |
| Rotatie | Aantal versies bewaren |
| Doel | Schijflabel, koppelpunt, na voltooien aangesloten laten of uitwerpen |
| Minecraft | Wereld bevriezen tijdens het kopiëren (save-off / save-all flush / save-on) |
| Nextcloud | Onderhoudsmodus tijdens het kopiëren (standaard uit) |
| Prestaties | I/O-prioriteit: laag, normaal of hoog |
| Meldingen | ntfy-server en -topic; melding bij schijf aangesloten, backup voltooid en backup mislukt |

## De schijf op Windows bekijken
Maak de schijf met `schijf-voorbereiden.sh` en kies **NTFS**. Dan kun je hem gewoon in je laptop steken en de backups in Verkenner openen. De nieuwste backup staat in `LAATSTE.txt`.

- Windows toont elke backup-map op volle grootte. Op de schijf zelf nemen ongewijzigde bestanden maar één keer ruimte in, dus de schijf raakt minder snel vol dan Verkenner doet lijken.
- Haal de schijf op Windows altijd weg via **Veilig verwijderen**. Anders weigert Linux hem daarna te koppelen.
- Pas op Windows niets aan in de backup-mappen.

Is de schijf nog **ext4**? Dan ziet Windows hem als leeg, maar dat is hij niet: formatteer of initialiseer hem niet! Lezen kan dan met **DiskInternals Linux Reader** (gratis, alleen lezen). Of maak hem opnieuw aan als NTFS. Dat wist de schijf, dus daarna maakt hij weer een volledige eerste backup.

## Terugzetten
**Minecraft:**
```bash
sudo systemctl stop minecraft
sudo mount LABEL=BACKUP /mnt/backupschijf
sudo rsync -aH --delete /mnt/backupschijf/serverbackup/laatste/minecraft/ /opt/minecraft/
sudo chown -R minecraft:minecraft /opt/minecraft    # nodig bij een NTFS-schijf
sudo umount /mnt/backupschijf
sudo systemctl start minecraft
```

**Immich** (bijvoorbeeld op een nieuwe server):
```bash
sudo mount LABEL=BACKUP /mnt/backupschijf
B=/mnt/backupschijf/serverbackup/laatste
mkdir -p ~/immich-app && cp $B/immich-config/.env $B/immich-config/*.yml ~/immich-app/
cd ~/immich-app && grep UPLOAD_LOCATION .env          # hier moeten de foto's heen
sudo rsync -aH $B/immich/ <UPLOAD_LOCATION>/
docker compose pull && docker compose create
docker start immich_postgres && sleep 10
gunzip -c $B/immich-database.sql.gz | sed "s/SELECT pg_catalog.set_config('search_path', '', false);/SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true);/g" \
  | docker exec -i immich_postgres psql --dbname=postgres --username=postgres
docker compose up -d
```
Laat daarna in Immich bij **Beheer → Taken** de thumbnails en video's voor "Ontbrekende" opnieuw aanmaken.

**Nextcloud** (ook op een nieuwe server):
```bash
sudo mount LABEL=BACKUP /mnt/backupschijf
B=/mnt/backupschijf/serverbackup/laatste
cd /opt/nextcloud 2>/dev/null && sudo docker compose down
sudo rsync -aH --delete --exclude /db/ $B/nextcloud/ /opt/nextcloud/
sudo chown -R 33:33 /opt/nextcloud/app /opt/nextcloud/data   # 33 = www-data; nodig bij een NTFS-schijf
sudo rm -rf /opt/nextcloud/db && sudo install -d -m 700 /opt/nextcloud/db
cd /opt/nextcloud && sudo docker compose up -d db && sleep 15
gunzip -c $B/nextcloud-database.sql.gz | sudo docker exec -i nextcloud_db psql --dbname=postgres --username=nextcloud
sudo docker compose up -d
sudo docker exec -u www-data nextcloud_app php occ maintenance:mode --off
sudo docker exec -u www-data nextcloud_app php occ files:scan --all     # bestanden en database weer gelijk
```

## Handig
- Logboek: op de pagina onderaan, of `journalctl -u backupknop -f`
- Verwijderen: `sudo systemctl disable --now backupknop && sudo rm -r /opt/backupknop /etc/backupknop.conf /etc/systemd/system/backupknop.service`
