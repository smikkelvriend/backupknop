# Wijzigingen

## 1.5
- Nieuw: Nextcloud als bron (bestanden, configuratie en database-dump), aan/uit bij Bronnen
- Nextcloud-voorbeelden overslaan (staat standaard aan); optioneel onderhoudsmodus tijdens het kopiëren
- Nieuw script nextcloud-installeren.sh: Nextcloud met Docker in /opt/nextcloud, klaar voor de telefoonapp

## 1.4
- Schijfkaart leest nu wat er echt op de schijf staat (ook na opnieuw formatteren)
- Instellingen opnieuw ingedeeld: Bronnen, Uitsluiten, Planning, Rotatie, Doel, Minecraft, Prestaties, Meldingen
- Nieuw: Immich of Minecraft per bron aan/uit, meldingen per gebeurtenis, eigen ntfy-server
- Past beter op een telefoonscherm; "Past er nog bij" verwijderd

## 1.3
- Backupschijf mag nu ook NTFS zijn, zodat je hem op Windows kunt lezen (snapshots blijven werken)
- schijf-voorbereiden.sh laat je kiezen tussen NTFS en ext4

## 1.2
- Percentage en details bij elke stap (ook bij berekenen en de database-dump)
- Schijf blijft na een backup gewoon zichtbaar; nieuwe knop "Schijf uitzetten"
- Nieuwe kaarten: laatste backup per onderdeel, schijfruimte, geschiedenis met grafiek, logboek
- Instellingen via het tandwiel: starten bij insteken, herinnering, tempo, bewaren, meldingen en meer
- Updates installeren vanaf de pagina (via GitHub)
- Bugfixes: Minecraft-autosave altijd weer aan (ook na herstart), stoppen werkt nu in elke stap,
  duidelijke foutmelding bij een volle schijf, schijf netjes ontkoppeld na onderbreking

## 1.1
- Voortgang gemeten via de schijf (werkt ook als rsync niets meldt)
- Afgebroken backup gaat verder waar hij was

## 1.0
- Eerste versie
