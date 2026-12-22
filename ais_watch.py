"""
Strážca termínov skúšky v AIS2 (UPJŠ).

Každé spustenie:
  1. prihlási sa do AIS (údaje z premenných prostredia AIS_LOGIN, AIS_PASSWORD),
  2. načíta termíny predmetu (PREDMET, napr. TPPIII) v rozsahu OD..DO,
  3. ak je voľný termín NESKORŠÍ ako ten, na ktorom si prihlásený,
     odhlási ťa z aktuálneho a hneď prihlási na najneskorší voľný.
     Ak by prihlásenie na nový zlyhalo, skúsi ťa vrátiť späť na pôvodný.

DRY_RUN=1  -> iba vypíše, čo by spravil (nič nemení).
"""

import os
import sys
import json
import time
from datetime import datetime, date
from zoneinfo import ZoneInfo

import requests

BASE = "https://ais2.upjs.sk"
TZ = ZoneInfo("Europe/Bratislava")

LOGIN = os.environ["AIS_LOGIN"]
PASSWORD = os.environ["AIS_PASSWORD"]
ZL = os.environ.get("AIS_ZL", "356368")          # id zápisného listu 2026/2027
PREDMET = os.environ.get("PREDMET", "TPPIII")
OD = date.fromisoformat(os.environ.get("OD", "2026-12-10"))
DO = date.fromisoformat(os.environ.get("DO", "2026-12-22"))
NEVRACAT_NA = os.environ.get("NEVRACAT_NA", "2026-12-10")  # bez prihlásenia: len termíny PO tomto dni
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"
TEST_NOTIFY = os.environ.get("TEST_NOTIFY", "") == "true"
LOOP_MIN = float(os.environ.get("LOOP_MIN", "0"))        # ako dlho má jeden beh kontrolovať (0 = len raz)
INTERVAL_MIN = float(os.environ.get("INTERVAL_MIN", "7"))  # rozostup kontrol v rámci behu
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()   # voliteľné notifikácie na mobil
# Ak sa do tohto času (SK čas, napr. 2026-12-14T10:30) neuvoľní neskorší termín, odhlási ťa
# z aktuálneho termínu (len ak je to termín najviac NEVRACAT_NA) a sleduje ďalej.
AUTO_ODHLASIT = os.environ.get("AUTO_ODHLASIT", "").strip()
# SMER=skor -> hľadá SKORŠÍ termín ako aktuálny (z viacerých voľných ten najskorší);
# inak NESKORŠÍ (z viacerých ten najneskorší). NEVRACAT_NA potom platí opačne.
SKOR = os.environ.get("SMER", "neskor") == "skor"

# Hlavička, ktorú posiela webová aplikácia AIS pri získavaní tokenu.
TOKEN_HEADER = {"1lWgbIBjRKNgrgH": "2llVM1Fl3M"}


def log(msg):
    print(f"[{datetime.now(TZ):%d.%m. %H:%M:%S}] {msg}", flush=True)


def notify(msg, title="AIS termín"):
    log("NOTIFIKÁCIA: " + msg)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"- {msg}\n")
    # E-mail: vytvorí issue v repozitári -> GitHub pošle e-mail (a push v GitHub appke).
    gh_token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if gh_token and repo:
        try:
            r = requests.post(f"https://api.github.com/repos/{repo}/issues",
                              headers={"Authorization": f"Bearer {gh_token}",
                                       "Accept": "application/vnd.github+json"},
                              json={"title": f"{title}: {msg[:80]}", "body": msg}, timeout=15)
            if not r.ok:
                log(f"Vytvorenie issue zlyhalo: {r.status_code} {r.text[:200]}")
        except Exception as e:
            log(f"Vytvorenie issue zlyhalo: {e}")
    if NTFY_TOPIC:
        try:
            requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=msg.encode("utf-8"),
                          headers={"Title": "AIS termin"}, timeout=10)
        except Exception as e:  # notifikácia nesmie zhodiť beh
            log(f"ntfy zlyhalo: {e}")


def parse_sk(s):
    """'13.12.2026, 12.00' alebo '09.12.2026 11:00' -> datetime v SK čase."""
    s = s.replace(",", "").replace(".", " ", 2).replace(":", ".").strip()
    d, m, rest = s.split(" ", 2)
    y, hm = rest.split()
    h, mi = hm.split(".")
    return datetime(int(y), int(m), int(d), int(h), int(mi), tzinfo=TZ)


class Ais:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "Mozilla/5.0 (X11; Linux x86_64) Chrome/130 Safari/537.36"
        self.token = None

    def login(self):
        self.s.get(f"{BASE}/ais/start.do", timeout=30)
        self.s.post(f"{BASE}/ais/login.do",
                    data={"login": LOGIN, "password": PASSWORD}, timeout=30)
        r = self.s.post(f"{BASE}/ais/rest/apps/get-access-token",
                        headers=TOKEN_HEADER, timeout=30)
        self.token = r.headers.get("AISAuth")
        if not self.token:
            raise SystemExit("Prihlásenie do AIS zlyhalo (zlé meno/heslo alebo sa zmenil systém).")

    def _req(self, method, path, **kw):
        r = self.s.request(method, f"{BASE}{path}",
                           headers={"AISAuth": self.token},
                           params={"lng": "SK", **kw.pop("params", {})},
                           timeout=30, **kw)
        return r

    def skusky(self):
        r = self._req("GET", f"/ais/rest/portal/student-predmety/skusky/{ZL}/v2")
        r.raise_for_status()
        return r.json()

    def detail(self, termin_id):
        r = self._req("GET", f"/ais/rest/portal/student-predmety/termin-detail/{termin_id}")
        r.raise_for_status()
        return r.json()

    def odhlasit(self, t):
        return self._req("DELETE", f"/ais/rest/portal/student-predmety/termin/{t['id']}/student/{t['idPredmetZl']}")

    def prihlasit(self, t, id_predmet_zl):
        return self._req("POST", f"/ais/rest/portal/student-predmety/termin/{t['id']}/student/{id_predmet_zl}",
                         params={"zverejnit": "false"})


def err_text(r):
    try:
        return r.json().get("message") or r.text[:300]
    except Exception:
        return r.text[:300]


def main():
    """Jeden beh = niekoľko kontrol: každých INTERVAL_MIN minút počas LOOP_MIN minút."""
    if TEST_NOTIFY:
        notify("Toto je skúšobné upozornenie – ak ti prišiel e-mail, upozornenia fungujú.", title="TEST")
        return
    start = time.monotonic()
    kolo = 1
    while True:
        log(f"--- kontrola č. {kolo} ---")
        try:
            check_once()
        except SystemExit:
            raise
        except Exception as e:  # dočasná chyba siete/AIS – skúsime v ďalšom kole
            log(f"Chyba pri kontrole: {e}")
        if time.monotonic() - start + INTERVAL_MIN * 60 > LOOP_MIN * 60:
            break
        time.sleep(INTERVAL_MIN * 60)
        kolo += 1


def mozno_auto_odhlasit(ais, aktualny, now):
    """Po čase AUTO_ODHLASIT ťa odhlási z termínu <= NEVRACAT_NA, keď sa nič neskoršie neuvoľnilo."""
    if not (AUTO_ODHLASIT and aktualny):
        return
    if now < datetime.fromisoformat(AUTO_ODHLASIT).replace(tzinfo=TZ):
        return
    if aktualny["datumEn"] > NEVRACAT_NA:
        log(f"Si na {aktualny['datumSk']} (neskôr ako {NEVRACAT_NA}) – automaticky neodhlasujem.")
        return
    odhlas_do = ais.detail(aktualny["id"]).get("datumOdhlasDo")
    if odhlas_do and parse_sk(odhlas_do) <= now:
        log(f"Z termínu {aktualny['datumSk']} sa už nedá odhlásiť (do {odhlas_do}).")
        return
    if DRY_RUN:
        notify(f"[TEST] Neskorší termín sa neuvoľnil, odhlásil by som ťa z {aktualny['datumSk']}.")
        return
    r = ais.odhlasit(aktualny)
    if r.ok:
        notify(f"Neskorší termín sa neuvoľnil, tak som ťa odhlásil z {aktualny['datumSk']}. "
               f"Teraz nie si prihlásený na žiadny termín. Sledujem ďalej termíny po {aktualny['datumSk']} "
               f"a hneď ako sa niektorý uvoľní, prihlásim ťa.")
    else:
        notify(f"POZOR: automatické odhlásenie z {aktualny['datumSk']} zlyhalo ({err_text(r)}). "
               f"Stále si prihlásený na {aktualny['datumSk']}.")


def check_once():
    now = datetime.now(TZ)
    if now.date() > DO:
        log("Obdobie sledovania skončilo, nič nerobím.")
        return

    ais = Ais()
    ais.login()
    vsetky = [t for t in ais.skusky() if t["predmetSkratka"] == PREDMET]
    terminy = [t for t in vsetky if OD <= date.fromisoformat(t["datumEn"]) <= DO]
    terminy.sort(key=lambda t: t["datumEn"])

    for t in terminy:
        stav = "PRIHLÁSENÝ" if t["datumPrihlasenia"] else ("plný" if t["terminNaplneny"] else "VOĽNÝ")
        log(f"  {t['datumSk']}  {stav}")

    aktualny = next((t for t in vsetky if t["datumPrihlasenia"]), None)
    if aktualny and date.fromisoformat(aktualny["datumEn"]) < OD:
        log("Si prihlásený na termín pred sledovaným obdobím – nič nemením.")
        return

    # Kandidáti: voľné, neskoršie ako aktuálny, prihlasovanie ešte otvorené.
    # Ak nie si prihlásený nikde (napr. si sa sám odhlásil), berieme len termíny
    # PO dátume NEVRACAT_NA (predvolene 10.12.) a nikdy nie termín, z ktorého
    # si sa odhlásil – teda ťa nevráti späť.
    od_datumu = aktualny["datumEn"] if aktualny else NEVRACAT_NA
    lepsi = (lambda d: d < od_datumu) if SKOR else (lambda d: d > od_datumu)
    kandidati = [t for t in terminy
                 if not t["datumPrihlasenia"] and not t["terminNaplneny"] and t["bude"]
                 and lepsi(t["datumEn"])
                 and (aktualny or not t.get("odhlasil"))
                 and parse_sk(t["datumPrihlasDoSk"]) > now]
    if not kandidati:
        log("Žiadny skorší voľný termín." if SKOR else "Žiadny neskorší voľný termín.")
        mozno_auto_odhlasit(ais, aktualny, now)
        return

    # Overíme, či sa ešte dá odhlásiť z aktuálneho.
    if aktualny:
        det_akt = ais.detail(aktualny["id"])
        odhlas_do = det_akt.get("datumOdhlasDo")
        if odhlas_do and parse_sk(odhlas_do) <= now:
            log(f"Z termínu {aktualny['datumSk']} sa už nedá odhlásiť (do {odhlas_do}). Končím.")
            return

    # Najlepší voľný (najskorší / najneskorší) – overíme ešte reálny počet prihlásených.
    ciel = None
    for t in (kandidati if SKOR else reversed(kandidati)):
        d = ais.detail(t["id"])
        if d["pocetPrihlasenych"] < d["maxPocet"]:
            ciel = t
            break
        log(f"{t['datumSk']}: podľa detailu plný ({d['pocetPrihlasenych']}/{d['maxPocet']}).")
    if not ciel:
        mozno_auto_odhlasit(ais, aktualny, now)
        return

    id_predmet_zl = (aktualny or ciel).get("idPredmetZl") or ciel["idPredmetZl"]
    popis = f"{aktualny['datumSk']} -> {ciel['datumSk']}" if aktualny else f"-> {ciel['datumSk']}"

    if DRY_RUN:
        notify(f"[TEST] Uvoľnilo sa miesto, presunul by som ťa: {popis}")
        return

    # 1) odhlásiť z aktuálneho (až teraz, tesne pred prihlásením)
    if aktualny:
        r = ais.odhlasit(aktualny)
        if not r.ok:
            notify(f"Odhlásenie z {aktualny['datumSk']} zlyhalo: {err_text(r)}. Nič som nezmenil.")
            sys.exit(1)

    # 2) prihlásiť na nový
    r = ais.prihlasit(ciel, id_predmet_zl)
    if r.ok:
        notify(f"Hotovo! Prihlásený na {ciel['datumSk']} (predtým {aktualny['datumSk'] if aktualny else 'nič'}).")
        return

    # 3) nepodarilo sa -> späť na pôvodný
    chyba = err_text(r)
    if aktualny:
        r2 = ais.prihlasit(aktualny, id_predmet_zl)
        if r2.ok:
            notify(f"Prihlásenie na {ciel['datumSk']} zlyhalo ({chyba}), vrátil som ťa na {aktualny['datumSk']}.")
        else:
            notify(f"POZOR: prihlásenie na {ciel['datumSk']} zlyhalo ({chyba}) a návrat na "
                   f"{aktualny['datumSk']} tiež ({err_text(r2)}). SKONTROLUJ AIS!")
        sys.exit(1)
    notify(f"Prihlásenie na {ciel['datumSk']} zlyhalo: {chyba}")
    sys.exit(1)


if __name__ == "__main__":
    main()
