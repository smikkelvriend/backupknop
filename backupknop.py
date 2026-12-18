#!/usr/bin/env python3
"""
Backupknop - backup van Immich + Minecraft naar een externe schijf,
te starten en te volgen vanaf je telefoon.

Draait als root (systemd-service) op de server. Alleen Python-standaardbibliotheek
+ rsync. Instellingen staan in /etc/backupknop.conf (ook aan te passen via de pagina).
Updates komen van GitHub (GITHUB_REPO).
"""
import collections
import datetime as dt
import gzip
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSIE = "1.5"
CONF_PATH = os.environ.get("BACKUPKNOP_CONF", "/etc/backupknop.conf")
TEST = os.environ.get("BACKUPKNOP_TEST") == "1"  # testmodus: niet mounten, schijf = map
PROGRAMMA = os.path.abspath(__file__)

DEFAULTS = {
    "POORT": "8770",
    "SCHIJF_LABEL": "BACKUP",
    "KOPPELPUNT": "/mnt/backupschijf",
    "BEWAAR_AANTAL": "5",
    "IMMICH_MAP": "/home/floyd/immich-app",
    "IMMICH_DB_CONTAINER": "immich_postgres",
    "IMMICH_CACHE_OVERSLAAN": "1",
    "MC_MAP": "/opt/minecraft",
    "MC_GEBRUIKER": "minecraft",
    "MC_SCREEN": "mc",
    "MC_SERVICE": "minecraft",
    "MC_PAUZEREN": "1",
    "NC_MAP": "/opt/nextcloud",
    "NC_APP_CONTAINER": "nextcloud_app",
    "NC_DB_CONTAINER": "nextcloud_db",
    "NC_PREVIEWS_OVERSLAAN": "1",
    "NC_ONDERHOUD": "0",
    "NTFY_TOPIC": "",
    "NTFY_SERVER": "https://ntfy.sh",
    "PAGINA_URL": "",
    "UITZETTEN_NA_AFLOOP": "0",
    "AUTO_START": "0",
    "MELDING_INPLUGGEN": "1",
    "MELDING_KLAAR": "1",
    "MELDING_FOUT": "1",
    "BRON_IMMICH": "1",
    "BRON_MC": "1",
    "BRON_NEXTCLOUD": "1",
    "HERINNERING_DAGEN": "14",
    "TEMPO": "normaal",
    "GITHUB_REPO": "smikkelvriend/backupknop",
    "GITHUB_BRANCH": "main",
    "STATUS_MAP": "/var/lib/backupknop",
}

# Wat je via de pagina mag aanpassen: sleutel -> (soort, extra)
INSTELBAAR = {
    "BEWAAR_AANTAL": ("int", (1, 50)),
    "AUTO_START": ("bool", None),
    "MELDING_INPLUGGEN": ("bool", None),
    "HERINNERING_DAGEN": ("int", (0, 365)),
    "IMMICH_CACHE_OVERSLAAN": ("bool", None),
    "MC_PAUZEREN": ("bool", None),
    "UITZETTEN_NA_AFLOOP": ("bool", None),
    "TEMPO": ("keuze", ("rustig", "normaal", "snel")),
    "NTFY_TOPIC": ("tekst", r"^[A-Za-z0-9_-]{0,64}$"),
    "NTFY_SERVER": ("tekst", r"^https?://[^\s/]+(/[^\s]*)?$"),
    "MELDING_KLAAR": ("bool", None),
    "MELDING_FOUT": ("bool", None),
    "BRON_IMMICH": ("bool", None),
    "BRON_MC": ("bool", None),
    "BRON_NEXTCLOUD": ("bool", None),
    "NC_PREVIEWS_OVERSLAAN": ("bool", None),
    "NC_ONDERHOUD": ("bool", None),
}


def lees_kv(pad):
    d = {}
    try:
        with open(pad) as f:
            for regel in f:
                regel = regel.strip()
                if regel and not regel.startswith("#") and "=" in regel:
                    k, v = regel.split("=", 1)
                    d[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return d


C = dict(DEFAULTS)
C.update(lees_kv(CONF_PATH))


def schrijf_conf(wijzigingen):
    """Past alleen de gegeven regels in het conf-bestand aan; commentaar blijft staan."""
    try:
        with open(CONF_PATH) as f:
            regels = f.read().splitlines()
    except FileNotFoundError:
        regels = ["# Backupknop-instellingen"]
    gedaan = set()
    for i, r in enumerate(regels):
        k = r.split("=", 1)[0].strip()
        if "=" in r and not r.lstrip().startswith("#") and k in wijzigingen:
            regels[i] = f"{k}={wijzigingen[k]}"
            gedaan.add(k)
    for k, v in wijzigingen.items():
        if k not in gedaan:
            regels.append(f"{k}={v}")
    tmp = CONF_PATH + ".nieuw"
    with open(tmp, "w") as f:
        f.write("\n".join(regels) + "\n")
    os.replace(tmp, CONF_PATH)
    C.update(wijzigingen)


SNAPSHOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4}(\d{2})?$")
STAPPEN = [
    "Schijf koppelen",
    "Berekenen wat er nieuw is",
    "Immich-database",
    "Minecraft-wereld",
    "Immich-foto's",
    "Nextcloud-database",
    "Nextcloud-bestanden",
    "Afronden",
]

# ---------------------------------------------------------------- status

lock = threading.Lock()


def lege_stappen():
    return [{"naam": n, "status": "wacht", "procent": None, "detail": ""} for n in STAPPEN]


S = {
    "fase": "idle",           # idle | bezig | klaar | fout | geannuleerd
    "schijf": False,
    "schijf_grootte": 0,
    "schijf_gekoppeld": False,
    "schijf_info": None,      # wat er nu echt op de aangesloten schijf staat
    "stappen": lege_stappen(),
    "stap": "",
    "bytes_klaar": 0,
    "bytes_totaal": 0,
    "procent": 0.0,
    "snelheid": 0.0,
    "eta_sec": None,
    "start": None,
    "eind": None,
    "melding": "",
    "waarschuwingen": [],
    "delen": {},
    "laatste": None,
    "versie": VERSIE,
    "update": None,           # {"versie": "1.3", "notities": "..."} als er een nieuwere is
    "update_bezig": False,
}
stop_vlag = threading.Event()
huidig_proces = None
backup_thread = None
samples = collections.deque()
fase_meter = {"index": None, "basis": 0, "totaal": 0}
LOG = collections.deque(maxlen=400)


def zet(**kw):
    with lock:
        S.update(kw)


def stap(i, status, procent=None, detail=None):
    with lock:
        s = S["stappen"][i]
        s["status"] = status
        if status == "klaar":
            s["procent"] = 100
        elif procent is not None:
            s["procent"] = procent
        if detail is not None:
            s["detail"] = detail
        if status == "bezig":
            S["stap"] = s["naam"]


def stap_detail(i, detail, procent=None):
    with lock:
        S["stappen"][i]["detail"] = detail
        if procent is not None:
            S["stappen"][i]["procent"] = max(0, min(100, procent))


def log(tekst):
    regel = f"{dt.datetime.now():%d-%m %H:%M:%S}  {tekst}"
    print(regel, flush=True)
    LOG.append(regel)


def waarschuw(tekst):
    log(f"LET OP: {tekst}")
    with lock:
        S["waarschuwingen"].append(tekst)


def pad_state(naam):
    return os.path.join(C["STATUS_MAP"], naam)


def lees_json(naam, standaard):
    try:
        with open(pad_state(naam)) as f:
            return json.load(f)
    except Exception:
        return standaard


def schrijf_json(naam, data):
    os.makedirs(C["STATUS_MAP"], exist_ok=True)
    tmp = pad_state(naam) + ".nieuw"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, pad_state(naam))


def geschiedenis():
    return lees_json("geschiedenis.json", [])


def voeg_toe_aan_geschiedenis(item):
    g = geschiedenis()
    g.append(item)
    schrijf_json("geschiedenis.json", g[-200:])
    if item.get("status") == "klaar":
        schrijf_json("laatste.json", item)
        with lock:
            S["laatste"] = item


def vorige_delen():
    """Gegevens van de laatste geslaagde backup, voor percentages bij het berekenen/dumpen."""
    for item in reversed(geschiedenis()):
        if item.get("status") == "klaar" and item.get("delen"):
            return item["delen"]
    return {}


# ---------------------------------------------------------------- melding (ntfy)

def push(titel, tekst, tags="floppy_disk", prio="default", klik=True):
    topic = C["NTFY_TOPIC"]
    if not topic:
        return False
    try:
        req = urllib.request.Request(f'{C["NTFY_SERVER"].rstrip("/")}/{topic}',
                                     data=tekst.encode("utf-8"), method="POST")
        req.add_header("Title", titel.encode("latin-1", "replace").decode("latin-1"))
        req.add_header("Tags", tags)
        req.add_header("Priority", prio)
        if klik and C["PAGINA_URL"]:
            req.add_header("Click", C["PAGINA_URL"])
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except Exception as e:
        log(f"ntfy-melding mislukt: {e}")
        return False


# ---------------------------------------------------------------- schijf

def schijf_apparaat():
    if TEST:
        return C["KOPPELPUNT"] if os.path.isdir(C["KOPPELPUNT"]) else None
    p = f'/dev/disk/by-label/{C["SCHIJF_LABEL"]}'
    return os.path.realpath(p) if os.path.exists(p) else None


def schijf_grootte(dev):
    if TEST:
        return shutil.disk_usage(dev).total
    try:
        out = subprocess.run(["lsblk", "-bndo", "SIZE", dev], capture_output=True, text=True).stdout
        return int(out.strip() or 0)
    except Exception:
        return 0


LINUX_FS = ("ext4", "ext3", "btrfs", "xfs")
WINDOWS_FS = ("ntfs", "ntfs3", "fuseblk")
SCHIJF_FS = {"type": ""}  # wordt bij koppelen ingevuld; bepaalt de rsync-opties


def is_ntfs():
    return SCHIJF_FS["type"] in WINDOWS_FS


def koppel(dev, alleen_lezen=False):
    mp = C["KOPPELPUNT"]
    if TEST:
        SCHIJF_FS["type"] = os.environ.get("BACKUPKNOP_TEST_FS", "ext4")
        return mp
    os.makedirs(mp, exist_ok=True)
    fs = subprocess.run(["lsblk", "-no", "FSTYPE", dev], capture_output=True, text=True).stdout.strip()
    if fs not in LINUX_FS + WINDOWS_FS:
        raise RuntimeError(f"De schijf is geformatteerd als '{fs or 'onbekend'}'. Backupknop werkt met NTFS "
                           "(ook leesbaar op Windows) of ext4. Gebruik schijf-voorbereiden.sh.")
    if not os.path.ismount(mp):
        if fs in WINDOWS_FS:
            # Eerst de snelle kernel-driver (ntfs3), anders ntfs-3g.
            o = ("ro," if alleen_lezen else "") + "noatime,uid=0,gid=0,umask=022"
            pogingen = [["mount", "-t", "ntfs3", "-o", o, dev, mp],
                        ["mount", "-t", "ntfs-3g", "-o", o + ("" if alleen_lezen else ",big_writes"), dev, mp]]
        else:
            pogingen = [["mount", "-o", ("ro," if alleen_lezen else "") + "noatime", dev, mp]]
        fout = ""
        for cmd in pogingen:
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode == 0:
                break
            fout = r.stderr.strip()
        else:
            if "unclean" in fout.lower() or "hibernat" in fout.lower():
                fout += (" — Windows heeft de schijf niet netjes losgelaten. Steek hem in je laptop, "
                         "kies 'Veilig verwijderen' en probeer opnieuw.")
            raise RuntimeError(f"Schijf koppelen mislukt: {fout}")
    zet(schijf_gekoppeld=True)
    SCHIJF_FS["type"] = "ntfs" if fs in WINDOWS_FS else fs
    return mp


def ontkoppel():
    zet(schijf_gekoppeld=False)
    if TEST:
        return True
    mp = C["KOPPELPUNT"]
    subprocess.run(["sync"])
    if not os.path.ismount(mp):
        return True
    for _ in range(10):
        if subprocess.run(["umount", mp], capture_output=True).returncode == 0:
            return True
        time.sleep(2)
    log("Ontkoppelen lukte niet (schijf nog in gebruik?)")
    return False


def zet_schijf_uit():
    """Ontkoppelen + stroom eraf, zodat je hem veilig kunt uittrekken."""
    dev = schijf_apparaat()
    if not dev:
        return False, "Er is geen schijf aangesloten."
    with schijf_lock:
        gelukt = ontkoppel()
    if not gelukt:
        return False, "De schijf is nog in gebruik en kon niet ontkoppeld worden."
    if TEST:
        return True, "Uitgezet (test)."
    ouder = subprocess.run(["lsblk", "-no", "PKNAME", dev], capture_output=True, text=True).stdout.strip()
    ouder = ouder.splitlines()[0] if ouder else os.path.basename(dev)
    if shutil.which("udisksctl"):
        r = subprocess.run(["udisksctl", "power-off", "-b", f"/dev/{ouder}"], capture_output=True, text=True)
        if r.returncode == 0:
            log("Schijf uitgezet")
            return True, "De schijf is uitgezet. Je kunt hem eruit halen."
    try:
        with open(f"/sys/block/{ouder}/device/delete", "w") as f:
            f.write("1")
        log("Schijf losgekoppeld via sysfs")
        return True, "De schijf is losgekoppeld. Je kunt hem eruit halen."
    except OSError as e:
        return False, f"Uitzetten lukte niet ({e}). Hij is wel ontkoppeld, dus eruit halen kan veilig."


schijf_lock = threading.Lock()  # scan en backup koppelen de schijf nooit tegelijk


def schijf_uuid(dev):
    if TEST or not dev:
        return dev or ""
    return subprocess.run(["lsblk", "-no", "UUID", dev], capture_output=True, text=True).stdout.strip()


def lees_schijf(mp, dev):
    root = os.path.join(mp, "serverbackup")
    du = shutil.disk_usage(mp)
    return {"uuid": schijf_uuid(dev), "fs": SCHIJF_FS["type"], "totaal": du.total, "vrij": du.free,
            "gebruikt": du.used, "snapshots": snapshots(root), "tijd": dt.datetime.now().isoformat(timespec="seconds")}


def scan_schijf(dev):
    """Kijkt (alleen-lezen) wat er echt op de schijf staat, zodat de pagina klopt."""
    if not schijf_lock.acquire(blocking=False):
        return
    try:
        if S["fase"] == "bezig":
            return
        mp = koppel(dev, alleen_lezen=True)
        try:
            info = lees_schijf(mp, dev)
        finally:
            ontkoppel()
        zet(schijf_info=info)
        log(f"Schijf gelezen: {len(info['snapshots'])} backups, {fmt_bytes(info['vrij'])} vrij ({info['fs']})")
    except Exception as e:
        log(f"Schijf lezen mislukt: {e}")
        zet(schijf_info={"fout": str(e)})
    finally:
        schijf_lock.release()


# ---------------------------------------------------------------- immich

def immich_info():
    env = lees_kv(os.path.join(C["IMMICH_MAP"], ".env"))
    upl = env.get("UPLOAD_LOCATION", "./library")
    if not os.path.isabs(upl):
        upl = os.path.normpath(os.path.join(C["IMMICH_MAP"], upl))
    return upl, env.get("DB_USERNAME", "postgres")


def immich_excludes():
    # thumbs en encoded-video maakt Immich zelf opnieuw; scheelt veel ruimte en tijd.
    return ["/thumbs/", "/encoded-video/"] if C["IMMICH_CACHE_OVERSLAAN"] == "1" else []


def dump_database(doel, i_stap, verwacht_ruw, container=None, gebruiker=None):
    global huidig_proces
    if container is None:
        container, gebruiker = C["IMMICH_DB_CONTAINER"], immich_info()[1]
    cmd = ["docker", "exec", container, "pg_dumpall", "--clean", "--if-exists",
           f"--username={gebruiker}"]
    ruw = 0
    with gzip.open(doel, "wb", compresslevel=5) as uit:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        huidig_proces = p
        while True:
            blok = p.stdout.read(1 << 20)
            if not blok:
                break
            uit.write(blok)
            ruw += len(blok)
            pct = min(99, 100 * ruw / verwacht_ruw) if verwacht_ruw else None
            stap_detail(i_stap, f"{ruw / 1e6:.0f} MB gedumpt", pct)
        p.wait()
        huidig_proces = None
    if stop_vlag.is_set():
        raise InterruptedError()
    if p.returncode != 0:
        raise RuntimeError("Database-dump mislukt: " + p.stderr.read().decode(errors="ignore")[-300:])
    return ruw, os.path.getsize(doel)


def kopieer_immich_config(doel):
    os.makedirs(doel, exist_ok=True)
    if os.path.isdir(C["IMMICH_MAP"]):
        for naam in os.listdir(C["IMMICH_MAP"]):
            if naam == ".env" or naam.endswith((".yml", ".yaml")):
                shutil.copy2(os.path.join(C["IMMICH_MAP"], naam), doel)


# ---------------------------------------------------------------- nextcloud

def nc_info():
    """(geïnstalleerd?, database-gebruiker) uit de map van nextcloud-installeren.sh."""
    env = lees_kv(os.path.join(C["NC_MAP"], ".env"))
    return os.path.isdir(os.path.join(C["NC_MAP"], "data")), env.get("POSTGRES_USER", "nextcloud")


def nc_excludes():
    # De database-map wordt nooit live gekopieerd (daarvoor is de dump); voorbeelden maakt Nextcloud zelf opnieuw.
    uit = ["/db/"]
    if C["NC_PREVIEWS_OVERSLAAN"] == "1":
        uit.append("/data/appdata_*/preview/")
    return uit


def nc_onderhoud(aan):
    """Onderhoudsmodus aan/uit. Een statusbestand zorgt dat hij ook na een crash weer uit gaat."""
    try:
        r = subprocess.run(["docker", "exec", "-u", "www-data", C["NC_APP_CONTAINER"], "php", "occ",
                            "maintenance:mode", "--on" if aan else "--off"], capture_output=True, timeout=60)
        gelukt = r.returncode == 0
    except Exception:
        gelukt = False
    if aan and gelukt:
        os.makedirs(C["STATUS_MAP"], exist_ok=True)
        open(pad_state("nc-onderhoud"), "w").close()
        log("Nextcloud: onderhoudsmodus aan")
    elif not aan:
        if gelukt:
            log("Nextcloud: onderhoudsmodus uit")
        try:
            os.remove(pad_state("nc-onderhoud"))
        except FileNotFoundError:
            pass
    return gelukt


# ---------------------------------------------------------------- minecraft

def mc_draait():
    if not shutil.which("systemctl"):
        return False
    r = subprocess.run(["systemctl", "is-active", C["MC_SERVICE"]], capture_output=True, text=True)
    return r.stdout.strip() == "active"


def mc_commando(cmd):
    if not shutil.which("screen"):
        return False
    try:
        r = subprocess.run(["runuser", "-u", C["MC_GEBRUIKER"], "--", "screen", "-S", C["MC_SCREEN"],
                            "-p", "0", "-X", "stuff", cmd + "\r"], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def mc_save_on():
    if mc_commando("save-on"):
        log("Minecraft: automatisch opslaan weer aan")
    try:
        os.remove(pad_state("mc-save-off"))
    except FileNotFoundError:
        pass


def mc_opslaan_en_pauzeren(i_stap):
    """Zet autosave uit en wacht tot de wereld volledig is weggeschreven. Server blijft online."""
    logpad = os.path.join(C["MC_MAP"], "logs", "latest.log")
    try:
        offset = os.path.getsize(logpad)
    except OSError:
        offset = None
    if not mc_commando("save-off"):
        return False
    os.makedirs(C["STATUS_MAP"], exist_ok=True)
    open(pad_state("mc-save-off"), "w").close()  # zodat save-on ook na een crash/herstart gebeurt
    mc_commando("save-all flush")
    stap_detail(i_stap, "Wereld wordt opgeslagen (server blijft online)…", 0)
    eind = time.time() + 90
    while time.time() < eind and not stop_vlag.is_set():
        if offset is None:
            time.sleep(10)
            return True
        try:
            with open(logpad, "rb") as f:
                f.seek(offset)
                if b"Saved the game" in f.read():
                    return True
        except OSError:
            pass
        time.sleep(1)
    if not stop_vlag.is_set():
        waarschuw("Minecraft meldde niet op tijd dat de wereld was opgeslagen; kopie toch gemaakt.")
    return True


# ---------------------------------------------------------------- rsync

def tempo_prefix():
    t = C["TEMPO"]
    if t == "rustig" and shutil.which("ionice"):
        return ["ionice", "-c3", "nice", "-n19"]
    if t == "snel" and shutil.which("ionice"):
        return ["ionice", "-c2", "-n0"]
    return []


def rsync_basis(link):
    if is_ntfs():
        # NTFS kent geen Linux-eigenaars/rechten; wel hardlinks, dus snapshots werken gewoon.
        cmd = ["rsync", "-rltH", "--modify-window=2"]
    else:
        cmd = ["rsync", "-aH", "--numeric-ids"]
    if link and os.path.isdir(link):
        cmd.append(f"--link-dest={link}")
    return cmd


def getal(tekst, patroon):
    m = re.search(patroon, tekst)
    return int(re.sub(r"\D", "", m.group(1))) if m else 0


def schat(bron, doel, link, excludes, bij_regel):
    """Dry-run: wat moet er gekopieerd worden? Telt bekeken bestanden voor de voortgang."""
    global huidig_proces
    leeg = {"items": 0, "bestanden": 0, "nieuw_bestanden": 0, "bytes": 0, "nieuw_bytes": 0}
    if not os.path.isdir(bron):
        return leeg
    cmd = rsync_basis(link) + ["--dry-run", "--stats", "--info=name2"]
    for e in excludes:
        cmd += ["--exclude", e]
    cmd += [bron.rstrip("/") + "/", doel + "/"]
    p = subprocess.Popen(tempo_prefix() + cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         env={**os.environ, "LC_ALL": "C"})
    huidig_proces = p
    staart = collections.deque(maxlen=40)
    n, laatst = 0, 0
    for regel in p.stdout:
        n += 1
        staart.append(regel.decode(errors="ignore"))
        if n - laatst >= 500:
            laatst = n
            bij_regel(n)
    p.wait()
    huidig_proces = None
    if stop_vlag.is_set():
        raise InterruptedError()
    stats = "".join(staart)
    return {
        "items": getal(stats, r"Number of files: ([\d,\.]+)"),
        "bestanden": getal(stats, r"Number of files: [\d,\.]+ \(reg: ([\d,\.]+)"),
        "nieuw_bestanden": getal(stats, r"Number of regular files transferred: ([\d,\.]+)"),
        "bytes": getal(stats, r"Total file size: ([\d,\.]+)"),
        "nieuw_bytes": getal(stats, r"Total transferred file size: ([\d,\.]+)"),
    }


def bij_voortgang(globaal):
    nu = time.time()
    with lock:
        globaal = max(globaal, S["bytes_klaar"])
        if S["bytes_totaal"]:
            globaal = min(globaal, S["bytes_totaal"])
        S["bytes_klaar"] = globaal
        tot = S["bytes_totaal"]
        S["procent"] = min(100.0, 100.0 * globaal / tot) if tot else 0.0
        fm = fase_meter
        if fm["index"] is not None:
            st = S["stappen"][fm["index"]]
            if fm["totaal"] > 0:
                st["procent"] = max(0, min(99, 100 * (globaal - fm["basis"]) / fm["totaal"]))
                st["detail"] = f'{fmt_bytes(max(0, globaal - fm["basis"]))} van {fmt_bytes(fm["totaal"])}'
        samples.append((nu, globaal))
        while len(samples) > 2 and nu - samples[0][0] > 30:
            samples.popleft()
        t0, b0 = samples[0]
        if nu - t0 >= 2 and globaal > b0:
            S["snelheid"] = (globaal - b0) / (nu - t0)
            S["eta_sec"] = max(0, (tot - globaal) / S["snelheid"])
        elif nu - t0 >= 10 and globaal == b0:
            S["snelheid"] = 0.0


def schijfmeter(mp, start_gebruikt, klaar):
    """Meet de voortgang aan hoeveel er op de schijf bijkomt (werkt ook als rsync niets meldt)."""
    while not klaar.wait(2):
        try:
            delta = shutil.disk_usage(mp).used - start_gebruikt
        except OSError:
            continue
        if delta > 0 and S["bytes_totaal"]:
            bij_voortgang(delta)


PROG_RE = re.compile(rb"^\s*([\d,\.]+)\s+\d+%")
RSYNC_FOUTEN = {
    11: "Schrijffout op de backupschijf. Is hij vol of losgeraakt?",
    12: "De verbinding met de schijf viel weg tijdens het kopiëren.",
    23: "Sommige bestanden konden niet gelezen worden.",
    30: "De schijf reageerde te lang niet (time-out).",
}


def kopieer(bron, doel, link, excludes, i_stap, totaal):
    global huidig_proces
    os.makedirs(doel, exist_ok=True)
    basis = S["bytes_klaar"]
    with lock:
        fase_meter.update(index=i_stap, basis=basis, totaal=totaal)
    if not os.path.isdir(bron):
        waarschuw(f"Map niet gevonden, overgeslagen: {bron}")
        return
    if totaal == 0:
        stap_detail(i_stap, "Niets nieuw, alleen koppelingen leggen…")
    cmd = rsync_basis(link) + ["--info=progress2", "--no-inc-recursive"]
    for e in excludes:
        cmd += ["--exclude", e]
    cmd += [bron.rstrip("/") + "/", doel + "/"]
    err = tempfile.TemporaryFile()
    p = subprocess.Popen(tempo_prefix() + cmd, stdout=subprocess.PIPE, stderr=err,
                         env={**os.environ, "LC_ALL": "C"})
    huidig_proces = p
    buf = b""
    while True:
        blok = p.stdout.read1(65536)
        if not blok:
            break
        buf += blok
        delen = re.split(rb"[\r\n]", buf)
        buf = delen.pop()
        for d in delen:
            m = PROG_RE.match(d)
            if m:
                bij_voortgang(basis + int(re.sub(rb"\D", b"", m.group(1))))
    p.wait()
    huidig_proces = None
    with lock:
        fase_meter["index"] = None
    if stop_vlag.is_set():
        raise InterruptedError()
    if p.returncode == 24:
        waarschuw(f"Een paar bestanden verdwenen tijdens het kopiëren ({os.path.basename(doel)}); meestal onschuldig.")
    elif p.returncode != 0:
        err.seek(0)
        tekst = err.read().decode(errors="ignore").strip()
        if "No space left" in tekst:
            raise RuntimeError("De backupschijf is vol. Zet 'Aantal backups bewaren' lager of gebruik een grotere schijf.")
        uitleg = RSYNC_FOUTEN.get(p.returncode, f"Kopiëren mislukt (rsync-code {p.returncode}).")
        raise RuntimeError(uitleg + (" Details: " + tekst[-300:] if tekst else ""))
    with lock:
        S["bytes_klaar"] = max(S["bytes_klaar"], basis + totaal)


# ---------------------------------------------------------------- snapshots

def snapshots(root):
    if not os.path.isdir(root):
        return []
    return sorted(n for n in os.listdir(root) if SNAPSHOT_RE.match(n) and os.path.isdir(os.path.join(root, n)))


def zorg_voor_ruimte(mp, root, nodig):
    marge = nodig * 1.05 + 1e9
    while shutil.disk_usage(mp).free < marge:
        snaps = snapshots(root)
        if len(snaps) <= 1:
            vrij = shutil.disk_usage(mp).free
            raise RuntimeError(f"Niet genoeg ruimte op de schijf: nodig ~{fmt_bytes(nodig)}, vrij {fmt_bytes(vrij)}.")
        log(f"Ruimte maken: oude backup {snaps[0]} verwijderen")
        stap_detail(1, f"Ruimte maken: oude backup {snaps[0]} verwijderen…")
        shutil.rmtree(os.path.join(root, snaps[0]), ignore_errors=True)


LEESMIJ = """BACKUPKNOP - backups van de server

Elke map met een datum (bijv. 2026-12-10_2200) is een complete backup op dat moment.
Ongewijzigde bestanden zijn 'hardlinks': ze nemen maar één keer ruimte in.
De map 'laatste' (en LAATSTE.txt) wijst naar de nieuwste backup.\nWindows telt elke map als volledig; de schijf zelf gebruikt minder.

In elke backup:
  immich/                  je foto's en video's (UPLOAD_LOCATION van Immich)
  immich-database.sql.gz   database-dump (albums, gezichten, accounts…)
  immich-config/           .env en docker-compose.yml
  minecraft/               de complete servermap
  nextcloud/               Nextcloud: data/ (je bestanden), app/ (config), .env en docker-compose.yml
  nextcloud-database.sql.gz  Nextcloud-database (gedeelde links, accounts, agenda…)

Terugzetten: zie LEESMIJ.md op https://github.com/smikkelvriend/backupknop
"""


# ---------------------------------------------------------------- de backup

def backup():
    global samples
    dev = schijf_apparaat()
    begin = time.time()
    with lock:
        S.update(fase="bezig", start=begin, eind=None, melding="", waarschuwingen=[], delen={},
                 bytes_klaar=0, bytes_totaal=0, procent=0.0, snelheid=0.0, eta_sec=None)
        S["stappen"] = lege_stappen()
        fase_meter.update(index=None, basis=0, totaal=0)
    samples = collections.deque()
    stop_vlag.clear()
    meter_klaar = threading.Event()
    mc_gepauzeerd = False
    nc_onderhoud_aan = False
    naam = None
    log("Backup gestart")
    schijf_lock.acquire()  # wacht eventueel tot een lopende scan klaar is
    try:
        if not dev:
            raise RuntimeError("Geen backupschijf gevonden.")

        # 1. koppelen
        stap(0, "bezig", 0)
        mp = koppel(dev)
        root = os.path.join(mp, "serverbackup")
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "LEESMIJ.txt"), "w") as f:
            f.write(LEESMIJ)
        half = sorted(n for n in os.listdir(root) if n.startswith("bezig-"))
        for n in half[:-1]:
            shutil.rmtree(os.path.join(root, n), ignore_errors=True)
        stap(0, "klaar", detail=f"{fmt_bytes(shutil.disk_usage(mp).free)} vrij")

        # 2. berekenen
        stap(1, "bezig", 0)
        vorige = snapshots(root)
        link = os.path.join(root, vorige[-1]) if vorige else None
        naam = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
        if naam in vorige:
            naam = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        werk = os.path.join(root, "bezig-" + naam)
        if half:
            os.rename(os.path.join(root, half[-1]), werk)
            log("Afgebroken backup gevonden; die wordt afgemaakt")
            waarschuw("Een eerder afgebroken backup is afgemaakt.")
        else:
            os.makedirs(werk)
        upl, _ = immich_info()
        oud = vorige_delen()
        verwacht = sum(oud.get(d, {}).get("items", 0) for d in ("minecraft", "immich", "nextcloud"))
        teller = {"mc": 0, "im": 0}

        def regels(n, extra=0):
            totaal = extra + n
            pct = min(99, 100 * totaal / verwacht) if verwacht else None
            stap_detail(1, f"{fmt_aantal(totaal)} bestanden bekeken", pct)

        wil_mc, wil_im = C["BRON_MC"] == "1", C["BRON_IMMICH"] == "1"
        nc_er, nc_gebruiker = nc_info()
        wil_nc = C["BRON_NEXTCLOUD"] == "1" and nc_er
        if not (wil_mc or wil_im or wil_nc):
            raise RuntimeError("Er zijn geen bronnen geselecteerd. Zet Immich, Minecraft en/of Nextcloud aan bij Instellingen.")
        leeg = {"items": 0, "bestanden": 0, "nieuw_bestanden": 0, "bytes": 0, "nieuw_bytes": 0, "uit": True}
        mc = schat(C["MC_MAP"], os.path.join(werk, "minecraft"), link and os.path.join(link, "minecraft"),
                   ["/cache/"], lambda n: regels(n)) if wil_mc else dict(leeg)
        teller["mc"] = mc["items"]
        im = schat(upl, os.path.join(werk, "immich"), link and os.path.join(link, "immich"),
                   immich_excludes(), lambda n: regels(n, teller["mc"])) if wil_im else dict(leeg)
        teller["im"] = im["items"]
        nc = schat(C["NC_MAP"], os.path.join(werk, "nextcloud"), link and os.path.join(link, "nextcloud"),
                   nc_excludes(), lambda n: regels(n, teller["mc"] + teller["im"])) if wil_nc else dict(leeg)
        with lock:
            S["delen"] = {"minecraft": mc, "immich": im, "nextcloud": nc}
            S["bytes_totaal"] = mc["nieuw_bytes"] + im["nieuw_bytes"] + nc["nieuw_bytes"]
        nieuw = mc["nieuw_bytes"] + im["nieuw_bytes"] + nc["nieuw_bytes"]
        zorg_voor_ruimte(mp, root, nieuw + 2e9)
        threading.Thread(target=schijfmeter, args=(mp, shutil.disk_usage(mp).used, meter_klaar),
                         daemon=True).start()
        stap(1, "klaar", detail=f"{fmt_bytes(nieuw)} nieuw · {fmt_aantal(im['nieuw_bestanden'])} nieuwe foto-bestanden")

        def neem_over(deel):
            """Uitgeschakelde bron: vorige versie meenemen (hardlinks), zodat elke backup compleet blijft."""
            if link and os.path.exists(os.path.join(link, deel)) and not os.path.exists(os.path.join(werk, deel)):
                subprocess.run(["cp", "-al", os.path.join(link, deel), os.path.join(werk, deel)], capture_output=True)
                return True
            return False

        # 3. database
        stap(2, "bezig", 0)
        if not wil_im:
            for deel in ("immich-config", "immich-database.sql.gz"):
                neem_over(deel)
            stap(2, "overgeslagen", detail="uitgeschakeld")
        else:
            kopieer_immich_config(os.path.join(werk, "immich-config"))
        if not wil_im:
            pass
        elif C["IMMICH_DB_CONTAINER"] and shutil.which("docker"):
            ruw, gz = dump_database(os.path.join(werk, "immich-database.sql.gz"), 2,
                                    oud.get("database", {}).get("ruw", 0))
            with lock:
                S["bytes_totaal"] += gz
                S["delen"]["database"] = {"ruw": ruw, "bytes": gz}
            stap(2, "klaar", detail=f"{fmt_bytes(gz)} (ingepakt)")
        else:
            waarschuw("Immich-database niet gedumpt (docker of container niet gevonden).")
            stap(2, "overgeslagen", detail="docker niet gevonden")
        if stop_vlag.is_set():
            raise InterruptedError()

        # 4. minecraft
        stap(3, "bezig", 0)
        if not wil_mc:
            stap(3, "overgeslagen", detail="uitgeschakeld · vorige versie overgenomen" if neem_over("minecraft")
                 else "uitgeschakeld")
        elif C["MC_PAUZEREN"] == "1" and mc_draait():
            mc_gepauzeerd = mc_opslaan_en_pauzeren(3)
            if not mc_gepauzeerd:
                waarschuw("Kon de Minecraft-console niet bereiken; wereld is live gekopieerd.")
        if stop_vlag.is_set():
            raise InterruptedError()
        if wil_mc:
            kopieer(C["MC_MAP"], os.path.join(werk, "minecraft"), link and os.path.join(link, "minecraft"),
                    ["/cache/"], 3, mc["nieuw_bytes"])
            if mc_gepauzeerd:
                mc_save_on()
                mc_gepauzeerd = False
            stap(3, "klaar", detail=f"{fmt_bytes(mc['nieuw_bytes'])} nieuw van {fmt_bytes(mc['bytes'])}")

        # 5. foto's
        if wil_im:
            stap(4, "bezig", 0)
            kopieer(upl, os.path.join(werk, "immich"), link and os.path.join(link, "immich"),
                    immich_excludes(), 4, im["nieuw_bytes"])
            stap(4, "klaar", detail=f"{fmt_bytes(im['nieuw_bytes'])} nieuw van {fmt_bytes(im['bytes'])}")
        else:
            stap(4, "overgeslagen", detail="uitgeschakeld · vorige versie overgenomen" if neem_over("immich")
                 else "uitgeschakeld")

        # 6. nextcloud-database (eerst de database, dan de bestanden: wat er tussendoor bijkomt
        #    staat dan wel als bestand op de schijf en vindt 'occ files:scan' na het terugzetten terug)
        if not wil_nc:
            over = [neem_over(d) for d in ("nextcloud", "nextcloud-database.sql.gz")]
            reden = "niet geïnstalleerd" if not nc_er else "uitgeschakeld"
            stap(5, "overgeslagen", detail=reden)
            stap(6, "overgeslagen", detail=reden + (" · vorige versie overgenomen" if over[0] else ""))
        else:
            stap(5, "bezig", 0)
            if C["NC_ONDERHOUD"] == "1":
                nc_onderhoud_aan = nc_onderhoud(True)
                if not nc_onderhoud_aan:
                    waarschuw("Kon Nextcloud niet in onderhoudsmodus zetten; bestanden zijn live gekopieerd.")
            if C["NC_DB_CONTAINER"] and shutil.which("docker"):
                ruw, gz = dump_database(os.path.join(werk, "nextcloud-database.sql.gz"), 5,
                                        oud.get("nextcloud_db", {}).get("ruw", 0),
                                        C["NC_DB_CONTAINER"], nc_gebruiker)
                with lock:
                    S["bytes_totaal"] += gz
                    S["delen"]["nextcloud_db"] = {"ruw": ruw, "bytes": gz}
                stap(5, "klaar", detail=f"{fmt_bytes(gz)} (ingepakt)")
            else:
                waarschuw("Nextcloud-database niet gedumpt (docker of container niet gevonden).")
                stap(5, "overgeslagen", detail="docker niet gevonden")
            if stop_vlag.is_set():
                raise InterruptedError()

            # 7. nextcloud-bestanden
            stap(6, "bezig", 0)
            kopieer(C["NC_MAP"], os.path.join(werk, "nextcloud"), link and os.path.join(link, "nextcloud"),
                    nc_excludes(), 6, nc["nieuw_bytes"])
            if nc_onderhoud_aan:
                nc_onderhoud(False)
                nc_onderhoud_aan = False
            stap(6, "klaar", detail=f"{fmt_bytes(nc['nieuw_bytes'])} nieuw van {fmt_bytes(nc['bytes'])}")
        meter_klaar.set()

        # 8. afronden
        stap(7, "bezig", 0, "Gegevens opslaan…")
        duur = time.time() - begin
        with lock:
            delen = json.loads(json.dumps(S["delen"]))
            nieuw_bytes = S["bytes_klaar"]
            waarsch = list(S["waarschuwingen"])
        info = {"tijd": dt.datetime.now().isoformat(timespec="seconds"), "naam": naam, "status": "klaar",
                "duur_sec": round(duur), "nieuw_bytes": nieuw_bytes, "delen": delen, "waarschuwingen": waarsch,
                "versie": VERSIE}
        with open(os.path.join(werk, "backup-info.json"), "w") as f:
            json.dump(info, f, indent=2)
        os.rename(werk, os.path.join(root, naam))
        laatste_link = os.path.join(root, "laatste")
        try:
            if os.path.islink(laatste_link):
                os.remove(laatste_link)
            os.symlink(naam, laatste_link)
        except OSError:
            pass
        with open(os.path.join(root, "LAATSTE.txt"), "w") as f:  # voor Windows, dat Linux-links niet volgt
            f.write(f"De nieuwste backup is de map: {naam}\r\n")
        stap(7, "bezig", 20, "Oude backups opruimen…")
        snaps = snapshots(root)
        weg = snaps[:max(0, len(snaps) - max(1, int(C["BEWAAR_AANTAL"])))]
        for j, oud_snap in enumerate(weg):
            stap_detail(7, f"Oude backup {oud_snap} verwijderen…", 20 + 60 * j / len(weg))
            shutil.rmtree(os.path.join(root, oud_snap), ignore_errors=True)
            log(f"Oude backup {oud_snap} verwijderd")
        stap(7, "bezig", 85, "Schijf bijwerken…")
        schijf = shutil.disk_usage(mp)
        info.update(snapshots=snapshots(root), schijf_vrij=schijf.free, schijf_totaal=schijf.total,
                    bestandssysteem=SCHIJF_FS["type"])
        zet(schijf_info=lees_schijf(mp, dev))
        ontkoppel()
        voeg_toe_aan_geschiedenis(info)
        if C["UITZETTEN_NA_AFLOOP"] == "1":
            stap(7, "bezig", 95, "Schijf uitzetten…")
            zet_schijf_uit()
        stap(7, "klaar", detail="")
        tekst = (f"Duurde {fmt_duur(duur)}, {fmt_bytes(nieuw_bytes)} nieuw "
                 f"({im['nieuw_bestanden']} nieuwe foto-bestanden"
                 + (f", {nc['nieuw_bestanden']} nieuwe Nextcloud-bestanden" if wil_nc else "") + ").")
        zet(fase="klaar", eind=time.time(), procent=100.0, eta_sec=0,
            melding="Backup klaar. " + ("De schijf is uitgezet; je kunt hem eruit halen."
                                        if C["UITZETTEN_NA_AFLOOP"] == "1" else
                                        "Wil je hem eruit halen? Tik eerst op 'Schijf uitzetten'."))
        log("Backup klaar: " + tekst)
        if C["MELDING_KLAAR"] == "1":
            push("Backup klaar", tekst, tags="white_check_mark")
    except InterruptedError:
        log("Backup gestopt")
        zet(fase="geannuleerd", eind=time.time(),
            melding="Backup gestopt. Er is niets kapotgegaan; de volgende keer gaat hij verder waar hij was.")
        voeg_toe_aan_geschiedenis({"tijd": dt.datetime.now().isoformat(timespec="seconds"), "status": "geannuleerd",
                                   "duur_sec": round(time.time() - begin), "nieuw_bytes": S["bytes_klaar"]})
    except Exception as e:
        log(f"FOUT: {e}")
        zet(fase="fout", eind=time.time(), melding=str(e))
        if C["MELDING_FOUT"] == "1":
            push("Backup mislukt", str(e)[:300], tags="warning", prio="high")
        voeg_toe_aan_geschiedenis({"tijd": dt.datetime.now().isoformat(timespec="seconds"), "status": "fout",
                                   "melding": str(e)[:300], "duur_sec": round(time.time() - begin),
                                   "nieuw_bytes": S["bytes_klaar"]})
    finally:
        meter_klaar.set()
        with lock:
            fase_meter["index"] = None
        if mc_gepauzeerd:
            mc_save_on()
        if nc_onderhoud_aan:
            nc_onderhoud(False)
        with lock:
            for s in S["stappen"]:
                if s["status"] == "bezig":
                    s["status"] = "fout" if S["fase"] == "fout" else "wacht"
        if S["schijf_gekoppeld"]:
            ontkoppel()  # een halve backup blijft staan; de volgende keer gaat hij daar verder
        schijf_lock.release()


def fmt_duur(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec} s"
    m = round(sec / 60)
    if m < 60:
        return f"{m} min"
    u, m = divmod(m, 60)
    return f"{u} u {m} min"


def fmt_aantal(n):
    return f"{int(n or 0):,}".replace(",", ".")


def fmt_bytes(b):
    b = float(b or 0)
    for eenheid, f in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if b >= f:
            return f"{b / f:.1f} {eenheid}".replace(".", ",")
    return f"{int(b)} B"


def start_backup(reden="handmatig"):
    global backup_thread
    with lock:
        if S["fase"] == "bezig":
            return False, "Er loopt al een backup."
        if S["update_bezig"]:
            return False, "Er wordt een update geïnstalleerd."
        if not S["schijf"]:
            return False, "Steek eerst de backupschijf in de server."
        S["fase"] = "bezig"
    log(f"Start ({reden})")
    backup_thread = threading.Thread(target=backup, daemon=True)
    backup_thread.start()
    return True, "Gestart"


def stop_backup():
    stop_vlag.set()
    p = huidig_proces
    if p and p.poll() is None:
        p.terminate()


# ---------------------------------------------------------------- bewakers

def schijf_wachter():
    vorige = None
    vorige_uuid = None
    while True:
        dev = schijf_apparaat()
        aanwezig = dev is not None
        uuid = schijf_uuid(dev) if aanwezig else None
        if aanwezig and uuid != vorige_uuid and S["fase"] != "bezig":
            # Nieuw ingeplugd, of opnieuw geformatteerd terwijl hij erin zat: opnieuw kijken wat erop staat.
            threading.Thread(target=scan_schijf, args=(dev,), daemon=True).start()
        if not aanwezig:
            zet(schijf_info=None)
        vorige_uuid = uuid
        if aanwezig != vorige:
            with lock:
                S["schijf"] = aanwezig
                S["schijf_grootte"] = schijf_grootte(dev) if dev else 0
                # Pas bij opnieuw insteken het resultaat van de vorige keer wissen,
                # zodat 'Klaar' blijft staan na uitzetten/uittrekken.
                if aanwezig and vorige is False and S["fase"] in ("klaar", "fout", "geannuleerd"):
                    S["fase"] = "idle"
                    S["stappen"] = lege_stappen()
            if aanwezig and vorige is False and S["fase"] != "bezig":
                log("Backupschijf ingeplugd")
                if C["AUTO_START"] == "1":
                    start_backup("automatisch bij insteken")
                    push("Backup gestart", "De schijf is ingeplugd; de backup loopt.", tags="floppy_disk")
                elif C["MELDING_INPLUGGEN"] == "1":
                    push("Backupschijf gevonden", "Tik om de backup te starten.", tags="floppy_disk")
            elif not aanwezig and vorige:
                log("Backupschijf verwijderd")
            vorige = aanwezig
        time.sleep(3)


def herinnering_wachter():
    while True:
        time.sleep(600)
        try:
            dagen = int(C["HERINNERING_DAGEN"] or 0)
            l = S["laatste"]
            if not dagen or not l or S["fase"] == "bezig":
                continue
            oud = (dt.datetime.now() - dt.datetime.fromisoformat(l["tijd"])).days
            nu = dt.datetime.now()
            vandaag = nu.date().isoformat()
            if oud >= dagen and 19 <= nu.hour < 21 and lees_json("herinnering.json", {}).get("dag") != vandaag:
                if push("Tijd voor een backup", f"Je laatste backup is {oud} dagen oud. Steek de schijf in de server."):
                    schrijf_json("herinnering.json", {"dag": vandaag})
        except Exception as e:
            log(f"Herinnering: {e}")


# ---------------------------------------------------------------- update via GitHub

def raw_url(bestand):
    return f'https://raw.githubusercontent.com/{C["GITHUB_REPO"]}/{C["GITHUB_BRANCH"]}/{bestand}'


def versie_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def haal(url, timeout=20):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "backupknop"})
    return urllib.request.urlopen(req, timeout=timeout).read()


def check_update():
    try:
        code = haal(raw_url("backupknop.py") + f"?t={int(time.time())}").decode()
        m = re.search(r'^VERSIE = "([^"]+)"', code, re.M)
        if not m:
            return None
        nieuw = m.group(1)
        notities = ""
        try:
            log_md = haal(raw_url("CHANGELOG.md")).decode()
            blok = re.search(r"^## " + re.escape(nieuw) + r"\b.*?\n(.*?)(?=^## |\Z)", log_md, re.M | re.S)
            notities = blok.group(1).strip() if blok else ""
        except Exception:
            pass
        with lock:
            S["update"] = {"versie": nieuw, "notities": notities} if versie_tuple(nieuw) > versie_tuple(VERSIE) else None
        return S["update"]
    except Exception as e:
        log(f"Update-check mislukt: {e}")
        return None


def update_wachter():
    time.sleep(20)
    while True:
        check_update()
        time.sleep(6 * 3600)


def installeer_update():
    with lock:
        if S["fase"] == "bezig":
            return False, "Wacht tot de backup klaar is."
        if S["update_bezig"]:
            return False, "Update loopt al."
        S["update_bezig"] = True
    try:
        code = haal(raw_url("backupknop.py") + f"?t={int(time.time())}")
        compile(code, "backupknop.py", "exec")  # nooit een kapot bestand installeren
        m = re.search(rb'^VERSIE = "([^"]+)"', code, re.M)
        if not m:
            raise RuntimeError("Gedownload bestand ziet er niet goed uit.")
        shutil.copy2(PROGRAMMA, PROGRAMMA + ".vorige")
        tmp = PROGRAMMA + ".nieuw"
        with open(tmp, "wb") as f:
            f.write(code)
        os.chmod(tmp, 0o755)
        os.replace(tmp, PROGRAMMA)
        log(f"Update geïnstalleerd: {VERSIE} -> {m.group(1).decode()}; herstarten…")

        def herstart():
            time.sleep(1.5)
            if TEST:
                os.execv(sys.executable, [sys.executable, PROGRAMMA])
            os._exit(3)  # systemd (Restart=always) start de nieuwe versie

        threading.Thread(target=herstart, daemon=True).start()
        return True, f"Versie {m.group(1).decode()} geïnstalleerd. De pagina ververst zo."
    except Exception as e:
        with lock:
            S["update_bezig"] = False
        log(f"Update mislukt: {e}")
        return False, f"Update mislukt: {e}"


# ---------------------------------------------------------------- web

def instellingen():
    return {k: C.get(k, DEFAULTS.get(k, "")) for k in INSTELBAAR}


def vaste_info():
    """Alleen-lezen gegevens voor de instellingenpagina."""
    try:
        upl = immich_info()[0]
    except Exception:
        upl = C["IMMICH_MAP"]
    return {"immich_pad": upl, "mc_pad": C["MC_MAP"],
            "nc_pad": C["NC_MAP"] if nc_info()[0] else "niet geïnstalleerd (zie nextcloud-installeren.sh)", "label": C["SCHIJF_LABEL"],
            "koppelpunt": C["KOPPELPUNT"], "versie": VERSIE, "repo": C["GITHUB_REPO"]}


def valideer(data):
    uit = {}
    for k, v in data.items():
        if k not in INSTELBAAR:
            continue
        soort, extra = INSTELBAAR[k]
        v = str(v).strip()
        if soort == "int":
            if not v.isdigit() or not (extra[0] <= int(v) <= extra[1]):
                raise ValueError(f"{k} moet tussen {extra[0]} en {extra[1]} liggen.")
        elif soort == "bool":
            v = "1" if v in ("1", "true", "True", "on") else "0"
        elif soort == "keuze":
            if v not in extra:
                raise ValueError(f"Ongeldige keuze voor {k}.")
        elif soort == "tekst":
            if not re.match(extra, v):
                raise ValueError("Ongeldige ntfy-server (begin met https://)." if k == "NTFY_SERVER"
                             else "Topic mag alleen letters, cijfers, - en _ bevatten.")
        uit[k] = v
    return uit


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def stuur(self, code, body, soort="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", soort + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def json(self, code, obj):
        self.stuur(code, json.dumps(obj))

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(min(n, 65536)))
        except Exception:
            return {}

    def do_GET(self):
        pad = self.path.split("?")[0]
        if pad in ("/", "/index.html"):
            self.stuur(200, PAGINA, "text/html")
        elif pad == "/api/status":
            with lock:
                self.json(200, S)
        elif pad == "/api/geschiedenis":
            self.json(200, list(reversed(geschiedenis()[-50:])))
        elif pad == "/api/log":
            self.json(200, list(LOG)[-150:])
        elif pad == "/api/instellingen":
            self.json(200, {**instellingen(), "_info": vaste_info()})
        elif pad == "/manifest.json":
            self.stuur(200, json.dumps({
                "name": "Backupknop", "short_name": "Backup", "start_url": "/", "display": "standalone",
                "background_color": "#000000", "theme_color": "#000000",
                "icons": [{"src": "/icoon.svg", "sizes": "any", "type": "image/svg+xml"}]}),
                "application/manifest+json")
        elif pad == "/icoon.svg":
            self.stuur(200, ICOON, "image/svg+xml")
        else:
            self.json(404, {"melding": "niet gevonden"})

    def do_POST(self):
        pad = self.path.split("?")[0]
        if pad == "/api/start":
            ok, msg = start_backup()
            self.json(200 if ok else 409, {"ok": ok, "melding": msg})
        elif pad == "/api/stop":
            stop_backup()
            self.json(200, {"ok": True})
        elif pad == "/api/uitzetten":
            if S["fase"] == "bezig":
                self.json(409, {"ok": False, "melding": "Er loopt nog een backup."})
            else:
                ok, msg = zet_schijf_uit()
                self.json(200 if ok else 409, {"ok": ok, "melding": msg})
        elif pad == "/api/instellingen":
            try:
                w = valideer(self.body())
                if w:
                    schrijf_conf(w)
                    log("Instellingen aangepast: " + ", ".join(f"{k}={v}" for k, v in w.items()))
                self.json(200, {"ok": True, "melding": "Opgeslagen", "instellingen": {**instellingen(), "_info": vaste_info()}})
            except ValueError as e:
                self.json(400, {"ok": False, "melding": str(e)})
        elif pad == "/api/testmelding":
            if not C["NTFY_TOPIC"]:
                self.json(409, {"ok": False, "melding": "Vul eerst een ntfy-topic in."})
            else:
                ok = push("Testmelding", "Meldingen van Backupknop werken.", tags="bell")
                self.json(200 if ok else 502, {"ok": ok, "melding": "Verstuurd" if ok else "Versturen mislukt"})
        elif pad == "/api/update/check":
            u = check_update()
            self.json(200, {"ok": True, "update": u})
        elif pad == "/api/update/installeer":
            ok, msg = installeer_update()
            self.json(200 if ok else 409, {"ok": ok, "melding": msg})
        else:
            self.json(404, {"melding": "niet gevonden"})


ICOON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" rx="22" fill="#000"/>
<g fill="#fff">""" + "".join(
    f'<circle cx="{22 + 13 * x}" cy="{22 + 13 * y}" r="4.2"/>'
    for y in range(5) for x in range(5)
    if (x, y) in {(2, 0), (2, 1), (2, 2), (0, 2), (4, 2), (1, 3), (3, 3), (2, 4)}
) + '</g><circle cx="74" cy="74" r="6" fill="#d71921"/></svg>'

PAGINA = r"""<!doctype html>
<html lang="nl"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#000000">
<link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icoon.svg">
<title>Backupknop</title>
<link href="https://fonts.googleapis.com/css2?family=Doto:wght@700;900&family=Space+Grotesk:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{--bg:#000;--kaart:#111;--lijn:#262626;--tekst:#f2f2f2;--dim:#8a8a8a;--rood:#d71921;--groen:#3ddc84;--oranje:#e8b04a}
*{box-sizing:border-box;margin:0;padding:0}
html,body{overflow-x:hidden}
body{background:var(--bg);color:var(--tekst);font-family:"Space Grotesk",system-ui,sans-serif;-webkit-text-size-adjust:100%;
 min-height:100vh;padding:calc(env(safe-area-inset-top) + 14px) 12px 40px;max-width:540px;margin:0 auto}
.kop{display:flex;justify-content:space-between;align-items:center;margin-bottom:18px;gap:10px}
.kop h1{font-family:Doto,monospace;font-weight:900;font-size:24px;letter-spacing:1px;flex:none}
.kop .r{display:flex;align-items:center;gap:12px}
.icoonknop{width:40px;height:40px;border-radius:50%;border:1px solid var(--lijn);background:transparent;color:var(--tekst);font-size:18px;padding:0;margin:0}
.stip{width:10px;height:10px;border-radius:50%;background:var(--dim);display:inline-block;margin-right:8px;flex:none}
.stip.aan{background:var(--groen);box-shadow:0 0 10px var(--groen)}
.stip.bezig{background:var(--rood);animation:knip 1s infinite}
@keyframes knip{50%{opacity:.25}}
.schijf{font-size:13px;color:var(--dim);display:flex;align-items:center;white-space:nowrap}
.kaart{background:var(--kaart);border:1px solid var(--lijn);border-radius:20px;padding:16px;margin-bottom:10px;min-width:0}
.kaart h2{font-size:12px;color:var(--dim);text-transform:uppercase;letter-spacing:1.5px;font-weight:500;margin-bottom:14px;display:flex;justify-content:space-between}
.groot{font-family:Doto,monospace;font-weight:900;font-size:clamp(44px,15vw,76px);line-height:1;letter-spacing:-1px;overflow-wrap:anywhere}
.groot small{font-size:.38em;color:var(--dim);letter-spacing:0}
.groot.oranje{color:var(--oranje)}
.sub{color:var(--dim);font-size:15px;margin-top:8px;line-height:1.4}
.balk{height:14px;margin:18px 0 14px;border-radius:7px;background:radial-gradient(circle,#333 2px,transparent 2.5px) 0 0/10px 14px;position:relative;overflow:hidden}
.balk i{position:absolute;inset:0;width:0;background:radial-gradient(circle,var(--rood) 2.6px,transparent 3px) 0 0/10px 14px;transition:width .8s}
.balk.wit i{background:radial-gradient(circle,var(--tekst) 2.6px,transparent 3px) 0 0/10px 14px}
.raster{display:grid;grid-template-columns:1fr 1fr;gap:14px 10px}
.raster div span{display:block;font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:1px}
.raster>div{min-width:0}.raster div b{font-size:16px;font-weight:500;overflow-wrap:anywhere;display:block}
.stappen{list-style:none}
.stappen li{padding:9px 0;border-bottom:1px solid #1b1b1b}
.stappen li:last-child{border:0}
.sr{display:flex;align-items:center;gap:10px;font-size:15px;color:var(--dim)}.sr span{min-width:0}
.sr::before{content:"";width:10px;height:10px;border-radius:50%;border:2px solid #444;flex:none}
.sr .pct{margin-left:auto;font-family:Doto,monospace;font-weight:900;font-size:18px}
li.bezig .sr,li.klaar .sr{color:var(--tekst)}
li.bezig .sr::before{background:var(--rood);border-color:var(--rood);animation:knip 1s infinite}
li.klaar .sr::before{background:var(--tekst);border-color:var(--tekst)}
li.fout .sr::before{background:var(--rood);border-color:var(--rood)}
li.overgeslagen .sr span{text-decoration:line-through}
.mini{height:3px;background:#222;border-radius:2px;margin:8px 0 0 22px;overflow:hidden}
.mini i{display:block;height:100%;background:var(--rood);transition:width .8s}
li.klaar .mini i{background:var(--tekst)}
.detail{font-size:12.5px;color:var(--dim);margin:5px 0 0 20px;overflow-wrap:anywhere}
button{border:0;border-radius:999px;padding:16px;font:700 17px "Space Grotesk",sans-serif;background:var(--tekst);color:#000;cursor:pointer;width:100%;margin-top:6px}
button.stil{background:transparent;color:var(--tekst);border:1px solid var(--lijn)}
button.klein{padding:10px 16px;font-size:14px;width:auto;margin:0}
button:disabled{opacity:.35}
.knoppen{display:flex;flex-direction:column;gap:2px;margin-top:14px}
.melding{font-size:16px;line-height:1.45}.melding.fout{color:#ff6b6b}
.waarsch{font-size:13px;color:var(--oranje);margin-top:10px;line-height:1.5}
.verborgen{display:none!important}
.tabel{width:100%;border-collapse:collapse;font-size:14px;table-layout:fixed}.tabel td:first-child{width:46%}
.tabel td{padding:7px 0;border-bottom:1px solid #1b1b1b}.tabel tr:last-child td{border:0}
.tabel td:nth-child(2),.tabel td:nth-child(3){text-align:right;color:var(--dim)}
.tabel td b{color:var(--tekst);font-weight:500}
.grafiek{display:flex;align-items:flex-end;gap:6px;height:80px;margin:4px 0 10px;border-bottom:1px solid #262626}
.grafiek div{flex:0 1 22px;background:#333;border-radius:4px 4px 0 0;min-height:3px}
.grafiek div.ok{background:var(--tekst)}.grafiek div.fout{background:var(--rood)}
.hist{list-style:none;font-size:14px}
.hist li{display:flex;justify-content:space-between;gap:8px;padding:7px 0;flex-wrap:wrap;border-bottom:1px solid #1b1b1b;color:var(--dim)}
.hist li b{color:var(--tekst);font-weight:500}.hist li:last-child{border:0}
.hist .x{color:var(--rood)}
.logboek{font:12px/1.5 ui-monospace,monospace;color:#9a9a9a;white-space:pre-wrap;max-height:300px;overflow:auto;background:#0a0a0a;border-radius:12px;padding:12px}
.updatebalk{background:var(--rood);color:#fff;border-radius:18px;padding:14px 16px;margin-bottom:12px;display:flex;align-items:center;gap:12px;font-size:15px}
.updatebalk div{flex:1;min-width:0}.updatebalk button{background:#fff;color:#000}
/* instellingen: opgezet als een klassiek backupprogramma (groepen, vinkjes, Annuleren/Opslaan) */
.inst-pag{position:fixed;inset:0;background:#000;z-index:5;overflow:auto;-webkit-overflow-scrolling:touch}
.inst-kop{position:sticky;top:0;background:rgba(0,0,0,.92);backdrop-filter:blur(8px);display:grid;grid-template-columns:80px 1fr 80px;
 align-items:center;padding:calc(env(safe-area-inset-top) + 10px) 8px 10px;border-bottom:1px solid #1e1e1e;z-index:2}
.inst-kop b{text-align:center;font-size:16px;font-weight:600}
.inst-kop a{color:var(--rood);font-size:15px;padding:6px 8px;cursor:pointer}
.inst-inhoud{max-width:540px;margin:0 auto;padding:6px 12px 110px}
.groep-kop{font-size:12px;color:#7a7a7a;letter-spacing:.6px;text-transform:uppercase;margin:22px 4px 6px}
.groep{background:#121212;border:1px solid #1f1f1f;border-radius:12px;overflow:hidden}
.rij{display:flex;align-items:center;gap:12px;min-height:48px;padding:10px 14px;border-bottom:1px solid #1f1f1f;font-size:15px}
.rij:last-child{border-bottom:0}
.rij .lbl{flex:1;min-width:0}
.rij .lbl small{display:block;color:#777;font-size:12px;margin-top:2px;overflow-wrap:anywhere;font-family:ui-monospace,monospace}
.rij .waarde{color:#8a8a8a;font-size:14px;font-family:ui-monospace,monospace}
.rij.vink{cursor:pointer}
.groep-voet{font-size:12px;color:#6d6d6d;margin:6px 4px 0;line-height:1.4}
.vakje{appearance:none;-webkit-appearance:none;width:20px;height:20px;border:1.5px solid #5a5a5a;border-radius:4px;margin:0;flex:none;display:grid;place-content:center;background:#0b0b0b}
.vakje:checked{background:var(--rood);border-color:var(--rood)}
.vakje:checked::after{content:"";width:5px;height:10px;border:solid #fff;border-width:0 2px 2px 0;transform:rotate(45deg) translate(-1px,-1px)}
.rij input[type=number],.rij input[type=text],.rij input[type=url],.rij select{background:#0b0b0b;border:1px solid #2c2c2c;color:var(--tekst);
 border-radius:6px;padding:7px 9px;font:15px "Space Grotesk",sans-serif;flex:none}
.rij input[type=number]{width:70px;text-align:right}
.rij input[type=text],.rij input[type=url]{width:58%;font-family:ui-monospace,monospace;font-size:13.5px}
.rij select{max-width:58%}
.eenheid{color:#777;font-size:14px}
.segment{display:flex;border:1px solid #2c2c2c;border-radius:6px;overflow:hidden;flex:none}
.segment label{padding:7px 12px;font-size:14px;color:#aaa;cursor:pointer;border-right:1px solid #2c2c2c}
.segment label:last-child{border-right:0}
.segment input{display:none}
.segment input:checked+span{color:#fff}
.segment label:has(input:checked){background:#2a2a2a}
.linkknop{background:none;border:0;color:var(--rood);font:15px "Space Grotesk",sans-serif;padding:0;width:auto;margin:0;cursor:pointer;text-align:left}
.inst-onder{position:fixed;left:0;right:0;bottom:0;background:rgba(0,0,0,.94);border-top:1px solid #1e1e1e;
 padding:10px 12px calc(10px + env(safe-area-inset-bottom));display:flex;gap:10px;justify-content:center;z-index:6}
.inst-onder button{max-width:260px;padding:13px;font-size:15px;border-radius:10px;margin:0}
.inst-onder .annuleer{background:#1c1c1c;color:var(--tekst)}
.inst-onder .bewaar{background:var(--rood);color:#fff}
.toast{position:fixed;left:50%;bottom:30px;transform:translateX(-50%);background:#fff;color:#000;padding:12px 18px;border-radius:999px;font-size:14px;z-index:9;max-width:90%;text-align:center}
.voet{text-align:center;color:#555;font-size:12px;margin-top:18px}
details summary{cursor:pointer;list-style:none}
</style></head><body>

<div class="kop"><h1>BACKUP</h1>
  <div class="r"><div class="schijf"><span class="stip" id="stip"></span><span id="schijftekst">…</span></div>
  <button class="icoonknop" onclick="openInst()" aria-label="Instellingen">⚙</button></div></div>

<div class="updatebalk verborgen" id="updatebalk"><div id="updatetekst"></div><button class="klein" onclick="updaten()">Updaten</button></div>

<div class="kaart" id="kaartIdle">
  <div class="groot" id="idleGroot">--</div>
  <div class="sub" id="idleSub"></div>
  <div class="knoppen">
    <button id="knopStart" onclick="start()">Backup maken</button>
    <button class="stil verborgen" id="knopUit" onclick="uitzetten()">Schijf uitzetten</button>
  </div>
</div>

<div class="kaart verborgen" id="kaartBezig">
  <div class="groot"><span id="pct">0</span><small>%</small></div>
  <div class="sub" id="eta">Berekenen…</div>
  <div class="balk"><i id="balk"></i></div>
  <div class="raster">
    <div><span>Gekopieerd</span><b id="gb">–</b></div>
    <div><span>Snelheid</span><b id="snel">–</b></div>
    <div><span>Bezig sinds</span><b id="sinds">–</b></div>
    <div><span>Klaar rond</span><b id="klaarom">–</b></div>
  </div>
</div>

<div class="kaart verborgen" id="kaartKlaar"><div class="melding" id="melding"></div><div class="waarsch" id="waarsch"></div></div>

<div class="kaart verborgen" id="kaartStappen"><h2>Stappen</h2><ul class="stappen" id="stappen"></ul></div>
<button class="stil verborgen" id="knopStop" onclick="stoppen()" style="margin-bottom:12px">Backup stoppen</button>

<div class="kaart verborgen" id="kaartLaatste"><h2>Laatste backup <span id="laatsteDatum"></span></h2>
  <table class="tabel" id="laatsteTabel"></table>
  <div class="raster" style="margin-top:14px">
    <div><span>Duur</span><b id="lDuur">–</b></div><div><span>Gem. snelheid</span><b id="lSnel">–</b></div>
  </div>
</div>

<div class="kaart verborgen" id="kaartSchijf"><h2>Backupschijf <span id="sFs"></span></h2>
  <div class="sub" style="margin:0" id="schijfInfo"></div>
  <div class="balk wit"><i id="schijfBalk"></i></div>
  <div class="raster">
    <div><span>Vrij</span><b id="sVrij">–</b></div>
    <div><span>Backups</span><b id="sAantal">–</b></div>
  </div>
  <ul class="hist" id="sLijst" style="margin-top:12px"></ul>
</div>

<div class="kaart verborgen" id="kaartHist"><h2>Geschiedenis <span>nieuw per backup</span></h2>
  <div class="grafiek" id="grafiek"></div><ul class="hist" id="hist"></ul></div>

<div class="kaart"><details id="logDetails" ontoggle="if(this.open)laadLog()"><summary><h2 style="margin:0">Logboek <span>tik om te openen</span></h2></summary>
  <div class="logboek" id="logboek" style="margin-top:12px">…</div></details></div>

<div class="voet" id="voet"></div>

<div class="inst-pag verborgen" id="laag">
 <div class="inst-kop"><a onclick="sluitInst()">‹ Terug</a><b>Instellingen</b><span></span></div>
 <div class="inst-inhoud">

  <div class="groep-kop">Bronnen</div>
  <div class="groep">
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="BRON_IMMICH"><span class="lbl">Immich (foto's, video's, database)<small id="infoImmich"></small></span></label>
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="BRON_MC"><span class="lbl">Minecraft-server<small id="infoMc"></small></span></label>
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="BRON_NEXTCLOUD"><span class="lbl">Nextcloud (bestanden, database)<small id="infoNc"></small></span></label>
  </div>
  <div class="groep-kop">Uitsluiten</div>
  <div class="groep">
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="IMMICH_CACHE_OVERSLAAN"><span class="lbl">Miniaturen en transcodes<small>thumbs/  encoded-video/</small></span></label>
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="NC_PREVIEWS_OVERSLAAN"><span class="lbl">Nextcloud-voorbeelden<small>appdata_*/preview/</small></span></label>
  </div>
  <div class="groep-voet">Immich en Nextcloud maken deze zelf opnieuw aan na het terugzetten.</div>

  <div class="groep-kop">Planning</div>
  <div class="groep">
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="AUTO_START"><span class="lbl">Starten bij aansluiten van de schijf</span></label>
   <div class="rij"><span class="lbl">Herinnering na</span><input type="number" data-k="HERINNERING_DAGEN" min="0" max="365" inputmode="numeric"><span class="eenheid">dagen</span></div>
  </div>
  <div class="groep-voet">0 = geen herinnering. Wordt 's avonds verstuurd.</div>

  <div class="groep-kop">Rotatie</div>
  <div class="groep">
   <div class="rij"><span class="lbl">Aantal versies bewaren</span><input type="number" data-k="BEWAAR_AANTAL" min="1" max="50" inputmode="numeric"></div>
  </div>
  <div class="groep-voet">De oudste versie wordt verwijderd zodra het maximum is bereikt.</div>

  <div class="groep-kop">Doel</div>
  <div class="groep">
   <div class="rij"><span class="lbl">Schijflabel</span><span class="waarde" id="infoLabel"></span></div>
   <div class="rij"><span class="lbl">Koppelpunt</span><span class="waarde" id="infoKoppel"></span></div>
   <div class="rij"><span class="lbl">Na voltooien</span><select data-k="UITZETTEN_NA_AFLOOP"><option value="0">Aangesloten laten</option><option value="1">Uitwerpen</option></select></div>
  </div>

  <div class="groep-kop">Minecraft</div>
  <div class="groep">
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="MC_PAUZEREN"><span class="lbl">Wereld bevriezen tijdens kopiëren<small>save-off · save-all flush · save-on</small></span></label>
  </div>

  <div class="groep-kop">Nextcloud</div>
  <div class="groep">
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="NC_ONDERHOUD"><span class="lbl">Onderhoudsmodus tijdens kopiëren<small>occ maintenance:mode</small></span></label>
  </div>
  <div class="groep-voet">Uit: Nextcloud blijft bruikbaar op je telefoon. Aan: een perfect kloppende kopie, maar Nextcloud is even niet bereikbaar.</div>

  <div class="groep-kop">Prestaties</div>
  <div class="groep">
   <div class="rij"><span class="lbl">I/O-prioriteit</span>
    <div class="segment"><label><input type="radio" name="TEMPO" value="rustig"><span>Laag</span></label><label><input type="radio" name="TEMPO" value="normaal"><span>Normaal</span></label><label><input type="radio" name="TEMPO" value="snel"><span>Hoog</span></label></div></div>
  </div>

  <div class="groep-kop">Meldingen (ntfy)</div>
  <div class="groep">
   <div class="rij"><span class="lbl">Server</span><input type="url" data-k="NTFY_SERVER" autocapitalize="off" spellcheck="false"></div>
   <div class="rij"><span class="lbl">Topic</span><input type="text" data-k="NTFY_TOPIC" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="uit"></div>
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="MELDING_INPLUGGEN"><span class="lbl">Schijf aangesloten</span></label>
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="MELDING_KLAAR"><span class="lbl">Backup voltooid</span></label>
   <label class="rij vink"><input class="vakje" type="checkbox" data-k="MELDING_FOUT"><span class="lbl">Backup mislukt</span></label>
   <div class="rij"><button class="linkknop" onclick="testMelding()">Testmelding versturen</button></div>
  </div>

  <div class="groep-kop">Over</div>
  <div class="groep">
   <div class="rij"><span class="lbl">Versie</span><span class="waarde" id="infoVersie"></span></div>
   <div class="rij"><span class="lbl">Bron</span><span class="waarde" id="infoRepo"></span></div>
   <div class="rij"><button class="linkknop" onclick="checkUpdate()">Controleren op updates</button><span class="waarde" id="versieInfo" style="margin-left:auto"></span></div>
  </div>
 </div>
 <div class="inst-onder"><button class="annuleer" onclick="sluitInst()">Annuleren</button><button class="bewaar" onclick="opslaan()">Opslaan</button></div>
</div>

<script>
const $=id=>document.getElementById(id);
const gb=b=>{b=b||0;const f=(x,d,e)=>x.toFixed(d).replace('.',',')+' '+e;return b>=1e12?f(b/1e12,2,'TB'):b>=1e9?f(b/1e9,1,'GB'):b>=1e6?f(b/1e6,0,'MB'):f(b/1e3,0,'kB')};
const num=n=>(n||0).toLocaleString('nl-NL');
const duur=s=>{s=Math.round(s||0);if(s<60)return s+' s';const m=Math.round(s/60);if(m<60)return m+' min';return Math.floor(m/60)+' u '+(m%60)+' min'};
const klok=t=>new Date(t).toLocaleTimeString('nl-NL',{hour:'2-digit',minute:'2-digit'});
const dagNaam=iso=>new Date(iso).toLocaleDateString('nl-NL',{weekday:'short',day:'numeric',month:'short'});
const dagenGeleden=iso=>Math.floor((new Date().setHours(0,0,0,0)-new Date(iso).setHours(0,0,0,0))/864e5);
function toon(id,aan){$(id).classList.toggle('verborgen',!aan)}
function toast(t){const d=document.createElement('div');d.className='toast';d.textContent=t;document.body.appendChild(d);setTimeout(()=>d.remove(),3500)}
let inst={},hist=[],vorigeFase=null,updateBusy=false;

function render(s){
  const bezig=s.fase==='bezig';
  $('stip').className='stip'+(bezig?' bezig':s.schijf?' aan':'');
  $('schijftekst').textContent=bezig?'bezig':s.schijf?'schijf aangesloten':'geen schijf';
  toon('kaartIdle',!bezig);toon('kaartBezig',bezig);
  toon('kaartKlaar',['klaar','fout','geannuleerd'].includes(s.fase));
  toon('kaartStappen',s.fase!=='idle');toon('knopStop',bezig);
  toon('knopUit',!bezig&&s.schijf);
  toon('updatebalk',!!s.update&&!bezig);
  if(s.update)$('updatetekst').innerHTML='<b>Versie '+s.update.versie+'</b> is beschikbaar'+(s.update.notities?'<br><span style="opacity:.85;font-size:13px">'+s.update.notities.replace(/\n/g,'<br>')+'</span>':'');
  if(s.update_bezig&&!updateBusy){updateBusy=true;$('updatetekst').textContent='Update installeren…'}

  const l=s.laatste, si=s.schijf_info, herin=+(inst.HERINNERING_DAGEN||0);
  if(!bezig){
    const g=$('idleGroot');g.classList.remove('oranje');
    if(s.fase==='klaar'){g.innerHTML='KLAAR';$('idleSub').textContent='Duurde '+duur(s.eind-s.start)+' · '+gb(s.bytes_klaar)+' nieuw';}
    else if(l){const d=dagenGeleden(l.tijd);
      g.innerHTML=d===0?'VANDAAG':d+'<small> '+(d===1?'dag':'dagen')+'</small>';
      if(herin&&d>=herin)g.classList.add('oranje');
      $('idleSub').textContent=(d===0?'Laatste backup om '+klok(l.tijd):'sinds de laatste backup ('+dagNaam(l.tijd)+')')+
        (!s.schijf?'. Steek de backupschijf in de server.':(si&&si.snapshots&&!si.snapshots.length?'. Op deze schijf staat nog geen backup.':''));}
    else{g.textContent='--';$('idleSub').textContent=s.schijf?'Nog nooit een backup gemaakt.':'Nog nooit een backup gemaakt. Steek de backupschijf in de server.';}
    $('knopStart').disabled=!s.schijf||s.update_bezig;
    $('knopStart').textContent=s.fase==='fout'?'Opnieuw proberen':s.fase==='geannuleerd'?'Verder gaan':'Backup maken';
  }else{
    const p=s.bytes_totaal?s.procent:0;
    $('pct').textContent=Math.floor(p);$('balk').style.width=p+'%';
    $('gb').textContent=s.bytes_totaal?gb(s.bytes_klaar)+' / '+gb(s.bytes_totaal):'–';
    $('snel').textContent=s.snelheid?gb(s.snelheid)+'/s':'–';
    $('sinds').textContent=klok(s.start*1000);
    if(s.eta_sec!=null&&s.snelheid>0){$('eta').textContent='Nog ongeveer '+duur(s.eta_sec);$('klaarom').textContent=klok(Date.now()+s.eta_sec*1000);}
    else{$('eta').textContent=s.stap||'Bezig…';$('klaarom').textContent='–';}
  }
  $('melding').textContent=s.melding;$('melding').className='melding'+(s.fase==='fout'?' fout':'');
  $('waarsch').innerHTML=(s.waarschuwingen||[]).map(w=>'⚠ '+w).join('<br>');
  $('stappen').innerHTML=s.stappen.map(x=>{
    const pc=x.procent==null?(x.status==='bezig'?'…':''):Math.floor(x.procent)+'%';
    const toonPc=x.status==='bezig'||x.status==='klaar'||(x.status==='fout'&&x.procent!=null);
    return '<li class="'+x.status+'"><div class="sr"><span>'+x.naam+'</span><b class="pct">'+(toonPc?pc:'')+'</b></div>'+
      (x.status==='bezig'&&x.procent!=null?'<div class="mini"><i style="width:'+x.procent+'%"></i></div>':'')+
      (x.detail&&(x.status==='bezig'||x.status==='klaar')?'<div class="detail">'+x.detail+'</div>':'')+'</li>'}).join('');

  // laatste backup
  toon('kaartLaatste',!!l&&!bezig);
  if(l){const d=l.delen||{},mc=d.minecraft||{},im=d.immich||{},db=d.database||{},nc=d.nextcloud||{},ndb=d.nextcloud_db||{};
    $('laatsteDatum').textContent=dagNaam(l.tijd)+' '+klok(l.tijd);
    $('laatsteTabel').innerHTML='<tr><td></td><td>nieuw</td><td>totaal</td></tr>'+
      '<tr><td><b>Foto\'s & video\'s</b><br><span style="color:var(--dim);font-size:13px">'+num(im.bestanden)+' bestanden</span></td><td>'+num(im.nieuw_bestanden)+'<br>'+gb(im.nieuw_bytes)+'</td><td>'+gb(im.bytes)+'</td></tr>'+
      '<tr><td><b>Immich-database</b></td><td></td><td>'+(db.bytes?gb(db.bytes):'–')+'</td></tr>'+
      '<tr><td><b>Minecraft</b><br><span style="color:var(--dim);font-size:13px">'+num(mc.bestanden)+' bestanden</span></td><td>'+num(mc.nieuw_bestanden)+'<br>'+gb(mc.nieuw_bytes)+'</td><td>'+gb(mc.bytes)+'</td></tr>'+
      (nc.bytes||ndb.bytes?'<tr><td><b>Nextcloud</b><br><span style="color:var(--dim);font-size:13px">'+num(nc.bestanden)+' bestanden</span></td><td>'+num(nc.nieuw_bestanden)+'<br>'+gb(nc.nieuw_bytes)+'</td><td>'+gb(nc.bytes)+'</td></tr>'+
      '<tr><td><b>Nextcloud-database</b></td><td></td><td>'+(ndb.bytes?gb(ndb.bytes):'–')+'</td></tr>':'');
    $('lDuur').textContent=duur(l.duur_sec);
    $('lSnel').textContent=l.duur_sec?gb(l.nieuw_bytes/l.duur_sec)+'/s':'–';
  }
  // schijf: wat er nu echt op de aangesloten schijf staat
  toon('kaartSchijf',!bezig&&s.schijf&&!!si);
  if(si&&si.fout){$('schijfInfo').textContent='Kon de schijf niet lezen: '+si.fout;$('sFs').textContent='';$('schijfBalk').style.width='0';$('sVrij').textContent='–';$('sAantal').textContent='–';$('sLijst').innerHTML=''}
  else if(si){
    $('sFs').textContent=si.fs==='ntfs'?'NTFS · ook voor Windows':si.fs;
    $('schijfInfo').textContent=gb(si.gebruikt)+' gebruikt van '+gb(si.totaal);
    $('schijfBalk').style.width=(100*si.gebruikt/si.totaal)+'%';
    $('sVrij').textContent=gb(si.vrij);
    $('sAantal').textContent=si.snapshots.length+' van '+(inst.BEWAAR_AANTAL||'?');
    $('sLijst').innerHTML=si.snapshots.length?si.snapshots.slice().reverse().map(n=>{const m=n.match(/(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)/);
      return '<li><b>'+(m?dagNaam(m[1]+'-'+m[2]+'-'+m[3]+'T'+m[4]+':'+m[5]):n)+'</b><span>'+(m?m[4]+':'+m[5]:'')+'</span></li>'}).join('')
      :'<li><span>Nog geen backups op deze schijf.</span></li>';
  }
  $('voet').textContent='Backupknop '+s.versie;
  if(vorigeFase!==null&&vorigeFase!==s.fase)laadHist();
  vorigeFase=s.fase;
}
function renderHist(){
  toon('kaartHist',hist.length>0);toon('grafiek',hist.length>1);
  const r=hist.slice(0,14).reverse(),max=Math.max(1,...r.map(h=>h.nieuw_bytes||0));
  $('grafiek').innerHTML=r.map(h=>'<div class="'+(h.status==='klaar'?'ok':'fout')+'" style="height:'+Math.max(3,90*(h.nieuw_bytes||0)/max)+'px" title="'+gb(h.nieuw_bytes)+'"></div>').join('');
  $('hist').innerHTML=hist.slice(0,8).map(h=>'<li><span><b>'+dagNaam(h.tijd)+'</b> '+klok(h.tijd)+'</span><span>'+
    (h.status==='klaar'?gb(h.nieuw_bytes)+' · '+duur(h.duur_sec):'<span class="x">'+(h.status==='fout'?'mislukt':'gestopt')+'</span>')+'</span></li>').join('');
}
async function api(pad,data){const r=await fetch(pad,{method:data===undefined?'GET':'POST',headers:{'Content-Type':'application/json'},body:data===undefined?undefined:JSON.stringify(data)});let j={};try{j=await r.json()}catch(e){}return {ok:r.ok,...j}}
async function ververs(){try{render(await (await fetch('/api/status')).json())}catch(e){$('schijftekst').textContent='server niet bereikbaar';if(updateBusy)setTimeout(()=>location.reload(),2500)}}
async function laadHist(){try{hist=await (await fetch('/api/geschiedenis')).json();renderHist()}catch(e){}}
async function laadInst(){try{inst=await (await fetch('/api/instellingen')).json()}catch(e){}}
async function laadLog(){const l=await (await fetch('/api/log')).json();$('logboek').textContent=l.length?l.join('\n'):'(nog leeg)';$('logboek').scrollTop=1e9}
async function start(){$('knopStart').disabled=true;const r=await api('/api/start',{});if(!r.ok)toast(r.melding);ververs()}
async function stoppen(){if(confirm('Backup stoppen? Wat al gekopieerd is blijft staan; de volgende keer gaat hij verder.')){await api('/api/stop',{});ververs()}}
async function uitzetten(){const r=await api('/api/uitzetten',{});toast(r.melding||'Klaar');ververs()}
function velden(){return document.querySelectorAll('#laag [data-k]')}
function openInst(){
  velden().forEach(e=>{const v=inst[e.dataset.k];if(v===undefined)return;if(e.type==='checkbox')e.checked=v==='1';else e.value=v});
  document.querySelectorAll('#laag input[name=TEMPO]').forEach(e=>e.checked=e.value===inst.TEMPO);
  const i=inst._info||{};
  $('infoImmich').textContent=i.immich_pad||'';$('infoMc').textContent=i.mc_pad||'';$('infoNc').textContent=i.nc_pad||'';
  $('infoLabel').textContent=i.label||'';$('infoKoppel').textContent=i.koppelpunt||'';
  $('infoVersie').textContent=i.versie||'';$('infoRepo').textContent=i.repo||'';$('versieInfo').textContent='';
  toon('laag',true);document.body.style.overflow='hidden'}
function sluitInst(){toon('laag',false);document.body.style.overflow=''}
function verzamel(){const d={};velden().forEach(e=>d[e.dataset.k]=e.type==='checkbox'?(e.checked?'1':'0'):e.value.trim());
  const t=document.querySelector('#laag input[name=TEMPO]:checked');if(t)d.TEMPO=t.value;return d}
async function opslaan(sluiten=true){const r=await api('/api/instellingen',verzamel());toast(r.melding);
  if(r.ok){inst=r.instellingen;if(sluiten)sluitInst();ververs()}return r.ok}
async function testMelding(){if(!await opslaan(false))return;const r=await api('/api/testmelding',{});toast(r.melding)}
async function checkUpdate(){$('versieInfo').textContent='Bezig…';const r=await api('/api/update/check',{});
  $('versieInfo').textContent=r.update?r.update.versie+' beschikbaar':'Up-to-date';if(r.update){setTimeout(sluitInst,900);ververs()}}
async function updaten(){if(!confirm('Nieuwe versie installeren? Backupknop herstart even.'))return;
  updateBusy=true;$('updatetekst').textContent='Update installeren…';const r=await api('/api/update/installeer',{});toast(r.melding);
  if(r.ok)setTimeout(()=>location.reload(),6000);else updateBusy=false}
laadInst().then(()=>{ververs();laadHist()});setInterval(ververs,1500);
</script></body></html>"""


# ---------------------------------------------------------------- start

def opruimen_bij_start():
    # Minecraft-autosave weer aanzetten als we vorige keer middenin gestopt zijn.
    if os.path.exists(pad_state("mc-save-off")):
        log("Vorige keer gestopt tijdens Minecraft-kopie; save-on sturen")
        mc_save_on()
    if os.path.exists(pad_state("nc-onderhoud")):
        log("Vorige keer gestopt tijdens Nextcloud-kopie; onderhoudsmodus uitzetten")
        nc_onderhoud(False)
    # Schijf nog gekoppeld van een onderbroken backup? Netjes loskoppelen.
    if not TEST and os.path.ismount(C["KOPPELPUNT"]):
        log("Schijf was nog gekoppeld van een onderbroken backup; ontkoppelen")
        ontkoppel()


def bij_afsluiten(signum, frame):
    log("Afsluiten gevraagd")
    if S["fase"] == "bezig":
        stop_backup()
        t = backup_thread
        if t:
            t.join(timeout=60)  # laat finally (save-on, ontkoppelen) z'n werk doen
    os._exit(0)


def main():
    signal.signal(signal.SIGTERM, bij_afsluiten)
    signal.signal(signal.SIGINT, bij_afsluiten)
    S["laatste"] = lees_json("laatste.json", None)
    if S["laatste"] and not geschiedenis():  # overstap van 1.1: geschiedenis beginnen met de laatste backup
        S["laatste"].setdefault("status", "klaar")
        schrijf_json("geschiedenis.json", [S["laatste"]])
    opruimen_bij_start()
    for doel in (schijf_wachter, herinnering_wachter, update_wachter):
        threading.Thread(target=doel, daemon=True).start()
    poort = int(C["POORT"])
    log(f"Backupknop {VERSIE} gestart op poort {poort}")
    ThreadingHTTPServer(("0.0.0.0", poort), Handler).serve_forever()


if __name__ == "__main__":
    main()
