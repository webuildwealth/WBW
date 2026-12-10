#!/usr/bin/env python3
"""Technik-Check Finanz-Medizin.

Deterministische Pruefungen und Berichtslogik. Claude ruft dieses Skript nur
auf und reicht die Fakten aus den angebundenen Diensten (Netlify, HubSpot,
Make, Calendly, Gmail) als JSON herein; bewertet wird ausschliesslich hier.

  python3 tc.py pruefen  --out DIR [--modus auto|kurz|woche|monat|waechter] [--simuliere a,b]
  python3 tc.py bericht  --out DIR [--dienste dienste.json] [--vorher zustand.json]
                         [--hauptlauf-heute ja|nein] [--simuliere a,b] [--test]
  python3 tc.py quittung --zustand DIR/zustand.json --versand ok|fehler|nicht_noetig --beleg TEXT
  python3 tc.py modus                      (zeigt, was heute faellig ist)
  python3 tc.py selbsttest                 (Offline-Tests der Bewertungslogik)

Exitcodes:  0 = OK   1 = WARNUNG   2 = FEHLER   3 = Skriptfehler
            (pruefen endet mit 0, wenn alle Pruefungen ausgefuehrt wurden)

Keine Geheimnisse, keine personenbezogenen Daten. Formulartests sind
nebenwirkungsfrei: /api/lead wird nur mit Absendungen aufgerufen, die die
Function vor jedem CRM-Aufruf ablehnt.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

HIER = Path(__file__).resolve().parent
CFG = json.loads((HIER / "config.json").read_text(encoding="utf-8"))
TZ = ZoneInfo(CFG["zeitzone"])
BASIS = CFG["basis_url"].rstrip("/")
UA = CFG["user_agent"]

OK, WARN, FEHLER, UNGEPRUEFT = "OK", "WARNUNG", "FEHLER", "UNGEPRÜFT"
RANG = {OK: 0, UNGEPRUEFT: 1, WARN: 2, FEHLER: 3}

import ssl
import urllib.error
import urllib.parse
import urllib.request


# ----------------------------------------------------------------- Zeit/Kalender
def jetzt() -> dt.datetime:
    return dt.datetime.now(TZ)


def ostern(j: int) -> dt.date:
    a, b, c = j % 19, j // 100, j % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mon = (h + l - 7 * m + 114) // 31
    tag = ((h + l - 7 * m + 114) % 31) + 1
    return dt.date(j, mon, tag)


def feiertage_berlin(j: int) -> dict:
    o = ostern(j)
    t = {
        dt.date(j, 1, 1): "Neujahr", dt.date(j, 3, 8): "Internationaler Frauentag",
        o - dt.timedelta(days=2): "Karfreitag", o + dt.timedelta(days=1): "Ostermontag",
        dt.date(j, 5, 1): "Tag der Arbeit", o + dt.timedelta(days=39): "Christi Himmelfahrt",
        o + dt.timedelta(days=50): "Pfingstmontag", dt.date(j, 10, 3): "Tag der Deutschen Einheit",
        dt.date(j, 12, 25): "1. Weihnachtstag", dt.date(j, 12, 26): "2. Weihnachtstag",
    }
    return t


def arbeitstag(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in feiertage_berlin(d.year)


def faellig(d: dt.date) -> dict:
    """Was ist an diesem Tag faellig? Woche = erster Arbeitstag der Woche,
    Monat = erster Arbeitstag des Monats. Faellt der Tag aus, rueckt beides
    auf den naechsten Arbeitstag."""
    at = arbeitstag(d)
    frueher_woche = any(arbeitstag(d - dt.timedelta(days=i)) for i in range(1, d.weekday() + 1))
    frueher_monat = any(arbeitstag(d.replace(day=t)) for t in range(1, d.day))
    return {
        "datum": d.isoformat(),
        "arbeitstag": at,
        "feiertag": feiertage_berlin(d.year).get(d),
        "woche": at and not frueher_woche,
        "monat": at and not frueher_monat,
    }


def modus_aufloesen(wunsch: str, d: dt.date) -> tuple[str, dict]:
    f = faellig(d)
    if wunsch != "auto":
        return wunsch, f
    return ("monat" if f["monat"] else "woche" if f["woche"] else "kurz"), f


def tiefe_von(modus: str) -> int:
    return {"waechter": 0, "kurz": 1, "woche": 2, "monat": 3}[modus]


# ----------------------------------------------------------------- Ergebnisse
def ergebnis(id_, system, titel, status, pruefung, beleg, *, tiefe="", auswirkung="",
             schritt="", prio="", kritisch=False):
    if status not in RANG:
        raise ValueError(status)
    if status == OK:
        prio = prio or "–"
    return {
        "id": id_, "system": system, "titel": titel, "status": status,
        "pruefung": pruefung, "beleg": str(beleg)[:600], "tiefe": tiefe,
        "auswirkung": auswirkung, "schritt": schritt,
        "prio": prio or ("hoch" if status == FEHLER else "mittel" if status == WARN else "niedrig"),
        "kritisch": bool(kritisch), "zeit": jetzt().isoformat(timespec="seconds"),
    }


class Antwort:
    def __init__(self, status, headers, inhalt):
        self.status_code = status
        self.headers = headers
        self.content = inhalt
        self.text = inhalt.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)


class _OhneWeiterleitung(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Http:
    """Nur Standardbibliothek (frische Cloud-Sitzungen haben kein requests).
    Zeitlimit, begrenzte Wiederholung bei voruebergehenden Fehlern, kleine
    Pause zwischen Aufrufen (Rate Limit). Proxy und CA kommen aus der Umgebung
    (HTTPS_PROXY, SSL_CERT_FILE)."""

    VORUEBERGEHEND = {408, 425, 429, 500, 502, 503, 504}

    def __init__(self, pause=0.25):
        self.pause = pause
        self.zaehler = 0
        ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
        https = urllib.request.HTTPSHandler(context=ctx)
        proxy = urllib.request.ProxyHandler()
        self.mit = urllib.request.build_opener(proxy, https)
        self.ohne = urllib.request.build_opener(proxy, https, _OhneWeiterleitung())

    def _einmal(self, methode, url, params=None, json=None, headers=None, timeout=25, allow_redirects=True):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        kopf = {"User-Agent": UA, "Accept": "*/*"}
        kopf.update(headers or {})
        daten = None
        if json is not None:
            daten = __import__("json").dumps(json).encode()
            kopf["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=daten, headers=kopf, method=methode)
        oeffner = self.mit if allow_redirects else self.ohne
        try:
            with oeffner.open(req, timeout=timeout) as r:
                return Antwort(r.status, r.headers, r.read())
        except urllib.error.HTTPError as e:
            return Antwort(e.code, e.headers, e.read() or b"")

    def __call__(self, methode, url, versuche=3, **kw):
        letzter = None
        for i in range(versuche):
            if self.zaehler:
                time.sleep(self.pause)
            self.zaehler += 1
            try:
                r = self._einmal(methode, url, **kw)
                if r.status_code in self.VORUEBERGEHEND and i < versuche - 1:
                    time.sleep(2 * (i + 1))
                    letzter = r
                    continue
                return r
            except Exception as e:  # noqa: BLE001
                letzter = e
                time.sleep(2 * (i + 1))
        if isinstance(letzter, Exception):
            raise letzter
        return letzter


# ----------------------------------------------------------------- Einzelpruefungen
def p_dns(h: Http):
    aus = []
    for name in CFG["dns"]["namen"]:
        try:
            r = h("GET", "https://dns.google/resolve", params={"name": name, "type": "A"}).json()
            antw = r.get("Answer") or []
            a = [x["data"] for x in antw if x.get("type") == 1]
            cname = [x["data"] for x in antw if x.get("type") == 5]
            netlify = bool(set(a) & set(CFG["dns"]["erwartet_a"])) or any("netlify" in c for c in cname)
            st = OK if (r.get("Status") == 0 and a and netlify) else (FEHLER if not a else WARN)
            aus.append(ergebnis(f"dns_{name}", "DNS", f"DNS {name}", st, "A-Record per DNS-over-HTTPS (dns.google)",
                                f"Status {r.get('Status')}, A={a}, CNAME={cname}", tiefe="Aufloesung aus Sicht eines oeffentlichen Resolvers",
                                auswirkung="" if st == OK else "Seite ggf. nicht oder nicht ueber Netlify erreichbar",
                                schritt="" if st == OK else "DNS beim Registrar/Netlify pruefen", kritisch=st == FEHLER))
        except Exception as e:  # noqa: BLE001
            aus.append(ergebnis(f"dns_{name}", "DNS", f"DNS {name}", UNGEPRUEFT, "DNS-over-HTTPS", f"nicht abrufbar: {e}"[:200]))
    try:
        r = h("GET", "https://dns.google/resolve", params={"name": CFG["dns"]["mx_name"], "type": "MX"}).json()
        mx = [x["data"] for x in (r.get("Answer") or []) if x.get("type") == 15]
        st = OK if mx else FEHLER
        aus.append(ergebnis("dns_mx", "DNS", "Mail-Zustellung (MX)", st, "MX-Record von finanz-medizin.com",
                            f"MX={mx}", auswirkung="" if mx else "E-Mails an info@ kommen nicht an",
                            schritt="" if mx else "MX-Eintraege beim Registrar wiederherstellen", kritisch=not mx))
    except Exception as e:  # noqa: BLE001
        aus.append(ergebnis("dns_mx", "DNS", "Mail-Zustellung (MX)", UNGEPRUEFT, "MX-Record", f"nicht abrufbar: {e}"[:200]))
    return aus


def p_zertifikat(h: Http, simuliere=()):
    z = CFG["zertifikat"]
    pruefung = "Gueltige Zertifikate laut Certificate-Transparency-Log (crt.sh)"
    tiefe = ("Belegt ausgestellte Zertifikate, nicht das tatsaechlich ausgelieferte: Im Ausfuehrungsnetz "
             "wird TLS am Proxy neu terminiert. HTTPS-Erreichbarkeit wird separat geprueft.")
    daten, letzter_fehler = None, None
    for versuch in range(4):  # crt.sh liefert zeitweise leere Antworten
        try:
            r = h("GET", "https://crt.sh/", params={"q": z["domain"], "output": "json", "exclude": "expired"}, timeout=60)
            daten = r.json()
            break
        except Exception as e:  # noqa: BLE001
            letzter_fehler = e
            time.sleep(10 * (versuch + 1))
    if daten is None:
        return [ergebnis("zertifikat", "HTTPS", "TLS-Zertifikat", UNGEPRUEFT, pruefung, f"crt.sh nicht abrufbar (4 Versuche): {letzter_fehler}"[:200], tiefe=tiefe)]
    jetzt_utc = dt.datetime.now(dt.timezone.utc)
    bis = []
    for c in daten:
        namen = c.get("name_value", "").split("\n")
        if z["domain"] in namen:
            bis.append(dt.datetime.fromisoformat(c["not_after"]).replace(tzinfo=dt.timezone.utc))
    if "zertifikat" in simuliere:
        bis = [jetzt_utc + dt.timedelta(days=2)]
    bestaetigt = z.get("netlify_bestaetigt_bis")
    if not bis and bestaetigt and "zertifikat" not in simuliere:
        # crt.sh ist nachweislich lueckenhaft (Erneuerung vom 30.10.2026 fehlte dort).
        # Ein im Netlify-Dashboard abgelesenes Datum ersetzt dann den CT-Beleg.
        b = dt.datetime.fromisoformat(bestaetigt).replace(tzinfo=dt.timezone.utc)
        tage = (b - jetzt_utc).total_seconds() / 86400
        if tage > z["fehler_tage"]:
            st = OK if tage > z["warnung_tage"] else WARN
            return [ergebnis("zertifikat", "HTTPS", "TLS-Zertifikat", st, pruefung + " + Netlify-Dashboard",
                             f"crt.sh ohne Eintrag; laut Netlify-Dashboard ({z.get('netlify_bestaetigt_am', '')}) automatische Verlängerung vor {b:%d.%m.%Y}, noch {tage:.0f} Tage",
                             tiefe=tiefe + " CT-Log lueckenhaft, Datum von Hand aus Netlify uebernommen.",
                             auswirkung="" if st == OK else "Erneuerung steht an",
                             schritt="" if st == OK else "Netlify → Domain management → HTTPS pruefen und neues Datum in config.json (zertifikat.netlify_bestaetigt_bis) eintragen",
                             prio="" if st == OK else "mittel")]
    if not bis:
        letztes = ""
        try:
            alle = h("GET", "https://crt.sh/", params={"q": z["domain"], "output": "json"}, timeout=60).json()
            ende = max((c["not_after"] for c in alle if z["domain"] in c.get("name_value", "").split("\n")), default="")
            letztes = f"; letztes Zertifikat lief am {ende[:10]} {ende[11:16]} UTC ab, kein Folgezertifikat protokolliert" if ende else ""
        except Exception:  # noqa: BLE001
            pass
        return [ergebnis("zertifikat", "HTTPS", "TLS-Zertifikat", WARN, pruefung, "kein gültiges Zertifikat im CT-Log (crt.sh kann lückenhaft sein)" + letztes,
                         tiefe=tiefe, auswirkung=("Falls das Zertifikat wirklich abgelaufen ist, sehen Besucher eine Sicherheitswarnung und der Browser bricht ab, bevor die Seite lädt "
                                                  "(Website, Landingpages, Instagram-Einstiege, Formulare)"),
                         schritt=("Sofort: finanz-medizin.com im eigenen Browser öffnen. Bei Warnung: Netlify → Domain management → HTTPS → "
                                  "„Renew certificate“ bzw. „Verify DNS configuration“; DNS-Einträge (A 75.2.60.5, www CNAME) prüfen. "
                                  "Ist es gültig: Datum „Automatische Verlängerung vor“ in config.json eintragen"),
                         prio="hoch")]
    spaet = max(bis)
    tage = (spaet - jetzt_utc).total_seconds() / 86400
    st = OK if tage > z["warnung_tage"] else WARN if tage > z["fehler_tage"] else FEHLER
    return [ergebnis("zertifikat", "HTTPS", "TLS-Zertifikat", st, pruefung,
                     f"spaetestes Ablaufdatum {spaet:%d.%m.%Y %H:%M} UTC, noch {tage:.1f} Tage; {len(bis)} gueltige Eintraege",
                     tiefe=tiefe,
                     auswirkung="" if st == OK else "Laeuft das Zertifikat ab, zeigen Browser eine Sicherheitswarnung und Besucher brechen ab",
                     schritt="" if st == OK else "Netlify → Domain management → HTTPS: Status pruefen, ggf. 'Renew certificate'. Netlify erneuert normalerweise 30 Tage vor Ablauf – ein fehlendes Folgezertifikat deutet auf ein Problem bei der Erneuerung hin.",
                     prio="hoch" if st != OK else "", kritisch=st == FEHLER)]


def p_seiten(h: Http, simuliere=()):
    aus = []
    for s in CFG["seiten_kritisch"]:
        url = BASIS + s["pfad"]
        if "seite_kaputt" in simuliere and s["pfad"] == "/":
            url = BASIS + "/technik-check-simulierter-fehler-404"
        try:
            t0 = time.time()
            r = h("GET", url)
            ms = int((time.time() - t0) * 1000)
            titel = re.search(r"<title>(.*?)</title>", r.text or "", re.S)
            inhalt_ok = r.status_code == 200 and titel and len(r.text) > 3000
            st = OK if inhalt_ok else FEHLER
            aus.append(ergebnis(f"seite_{s['pfad']}", "Website", f"Erreichbarkeit {s['name']}", st,
                                f"GET {s['pfad']} (bis zu 3 Versuche)",
                                f"HTTP {r.status_code}, {len(r.content)//1024} KB, {ms} ms, Titel: {(titel.group(1).strip()[:70] if titel else '–')}",
                                tiefe="Server liefert die Seite aus; Darstellung/JS siehe Browserpruefung",
                                auswirkung="" if st == OK else "Seite fuer Besucher nicht erreichbar",
                                schritt="" if st == OK else "Netlify-Deploy und Logs pruefen", kritisch=True))
        except Exception as e:  # noqa: BLE001
            aus.append(ergebnis(f"seite_{s['pfad']}", "Website", f"Erreichbarkeit {s['name']}", FEHLER,
                                f"GET {s['pfad']}", f"keine Antwort: {e}"[:200], auswirkung="Seite nicht erreichbar",
                                schritt="Netlify-Status pruefen", kritisch=True))
    return aus


def p_weiterleitungen(h: Http):
    aus, fehl = [], []
    for w in CFG["weiterleitungen"]:
        try:
            r = h("GET", w["von"], allow_redirects=False)
            ziel = r.headers.get("Location", "")
            ziel_abs = urljoin(w["von"], ziel)
            passt = r.status_code in (301, 302, 308) and (ziel_abs == w.get("nach") if "nach" in w else w["nach_enthaelt"] in ziel_abs)
            if not passt:
                fehl.append(f"{w['von']} → {r.status_code} {ziel_abs or '–'}")
        except Exception as e:  # noqa: BLE001
            fehl.append(f"{w['von']} → {e}"[:120])
    st = OK if not fehl else WARN
    aus.append(ergebnis("weiterleitungen", "Website", "Weiterleitungen (www, Kurz-URLs)", st,
                        f"{len(CFG['weiterleitungen'])} Weiterleitungen ohne Folgen abgefragt",
                        "alle wie erwartet" if not fehl else "; ".join(fehl),
                        tiefe="http→https ist im Pruefnetz nicht abrufbar (nur Port 443 erlaubt); abgedeckt durch HSTS-Header",
                        auswirkung="" if st == OK else "Kurz-URL aus Instagram-Bio/Anzeigen fuehrt ins Leere oder verliert die Kampagnenkennung",
                        schritt="" if st == OK else "_redirects im Repo finanz-medizin pruefen"))
    return aus


def p_lead_api(h: Http, simuliere=()):
    """Nebenwirkungsfrei: Jede Absendung scheitert an einer Pruefung, die in
    lib/lead-core.js VOR jedem HubSpot-Aufruf steht."""
    url = BASIS + "/api/lead"
    if "lead_kaputt" in simuliere:
        url = BASIS + "/api/lead-simuliert-kaputt"
    faelle = [
        ("GET wird abgewiesen", "GET", None, 405, ""),
        ("Ungueltige E-Mail", "POST", {"funnel": "praxisinhaber", "email": "kein-format"}, 400, "E-Mail"),
        ("Name fehlt", "POST", {"funnel": "praxisinhaber", "email": "technik-check@finanz-medizin.invalid"}, 400, "Name"),
        ("Einwilligung fehlt", "POST", {"funnel": "praxisinhaber", "email": "technik-check@finanz-medizin.invalid",
                                        "vorname": "TECHCHECK", "nachname": "Testlauf"}, 400, "Einwilligung"),
    ]
    belege, schlecht = [], []
    kaputt_5xx = False
    for name, m, body, erwartet, text in faelle:
        try:
            r = h(m, url, json=body, versuche=2) if body is not None else h(m, url, versuche=2)
            ok = r.status_code == erwartet and (not text or text in r.text)
            belege.append(f"{name}: {r.status_code}")
            if not ok:
                schlecht.append(f"{name}: erwartet {erwartet}, erhalten {r.status_code} {r.text[:80]}")
            if r.status_code >= 500:
                kaputt_5xx = True
        except Exception as e:  # noqa: BLE001
            schlecht.append(f"{name}: {e}"[:120])
            kaputt_5xx = True
    st = OK if not schlecht else FEHLER
    return [ergebnis("lead_api", "Leadstrecke", "Formular-Endpunkt /api/lead (Validierung)", st,
                     "4 synthetische Absendungen, die vor jedem CRM-Aufruf abgelehnt werden",
                     "; ".join(belege) + ("" if not schlecht else " | ABWEICHUNG: " + "; ".join(schlecht)),
                     tiefe=("Belegt: Function ist deployt, laeuft und validiert serverseitig. NICHT belegt: HubSpot-Token, "
                            "Formular-ID und tatsaechlicher Eingang – dafuer siehe Abgleich echter Anfragen."),
                     auswirkung="" if st == OK else "Anfragen aus allen Checks/Formularen koennen nicht angenommen werden",
                     schritt="" if st == OK else "Netlify → Functions → lead: Logs pruefen; letzten Deploy pruefen",
                     kritisch=st == FEHLER)]


def p_slots(h: Http):
    try:
        r = h("GET", BASIS + "/api/slots", versuche=2)
        try:
            j = r.json()
        except ValueError:
            j = {}
        tage = j.get("tage") or j.get("slots") or []
        if r.status_code == 200 and j.get("ok") is not False and tage:
            st, beleg = OK, f"HTTP 200, {len(tage)} Tage mit freien Zeiten"
        elif r.status_code == 200:
            st, beleg = WARN, f"HTTP 200, aber {json.dumps(j)[:120]}"
        else:
            st, beleg = FEHLER, f"HTTP {r.status_code}: {r.text[:120]}"
    except Exception as e:  # noqa: BLE001
        st, beleg = FEHLER, f"keine Antwort: {e}"[:200]
    return [ergebnis("slots_api", "Terminstrecke", "Freie Zeiten /api/slots (Kurzcheck, Ueber uns)", st,
                     "GET /api/slots (liest nur Belegtzeiten aus Google Kalender)", beleg,
                     tiefe="Prueft die Kalenderanbindung; es wird nichts gebucht",
                     auswirkung="" if st == OK else ("Besucher sehen statt echter Uhrzeiten nur Tageszeiten (Rueckfall). "
                                                     "Anfragen gehen weiter ins CRM, die Terminwahl ist aber eingeschraenkt."),
                     schritt="" if st == OK else ("Netlify-Umgebungsvariablen GOOGLE_SERVICE_ACCOUNT/GOOGLE_CALENDAR_ID und "
                                                  "Kalenderfreigabe fuer das Dienstkonto pruefen; Function-Log von 'slots' ansehen"),
                     kritisch=st == FEHLER)]


def p_calendly_seite(h: Http):
    try:
        r = h("GET", CFG.get("calendly_link_website") or "https://calendly.com/finanz-medizin", versuche=2)
        st = OK if r.status_code == 200 else WARN
        beleg = f"HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001
        st, beleg = UNGEPRUEFT, f"nicht abrufbar: {e}"[:150]
    return [ergebnis("calendly_seite", "Terminstrecke", "Calendly-Buchungsseite erreichbar", st,
                     f"GET {CFG.get('calendly_link_website', '')} (Link aus Finanz-Befund und Close-Vorlage)", beleg,
                     tiefe="Nur Erreichbarkeit; freie Termine siehe Calendly-Abfrage; es wird nichts gebucht")]


def p_sitemap_links(h: Http, modus: str):
    aus = []
    try:
        sm = h("GET", BASIS + CFG["sitemap"]).text
        urls = re.findall(r"<loc>([^<]+)</loc>", sm)
        lastmod = dict(re.findall(r"<loc>([^<]+)</loc>\s*<lastmod>([^<]+)</lastmod>", sm))
    except Exception as e:  # noqa: BLE001
        return [ergebnis("links", "Website", "Interne Links", UNGEPRUEFT, "Sitemap lesen", f"Sitemap nicht abrufbar: {e}"[:150])]
    kaputt, geprueft, platzhalter, bekannt = [], 0, [], set()
    seiten_html = {}
    for u in urls:
        try:
            r = h("GET", u, versuche=2)
            geprueft += 1
            if r.status_code != 200:
                kaputt.append(f"{urlparse(u).path} → {r.status_code}")
                continue
            seiten_html[u] = r.text
            if re.search(r"\[\[[A-Z_]+\]\]", r.text):
                platzhalter.append(urlparse(u).path)
        except Exception as e:  # noqa: BLE001
            kaputt.append(f"{urlparse(u).path} → {e}"[:80])
    # Interne Links aus allen Seiten einsammeln
    for u, text in seiten_html.items():
        for href in re.findall(r"""href=["']?([^"' >]+)""", text):
            if href.startswith(("mailto:", "tel:", "#", "javascript:")):
                continue
            ziel = urljoin(u, html.unescape(href)).split("#")[0]
            if urlparse(ziel).netloc == urlparse(BASIS).netloc and ziel not in seiten_html:
                bekannt.add(ziel)
    for ziel in sorted(bekannt):
        try:
            r = h("GET", ziel, versuche=2, allow_redirects=True)
            geprueft += 1
            if r.status_code >= 400:
                kaputt.append(f"{urlparse(ziel).path} → {r.status_code}")
        except Exception as e:  # noqa: BLE001
            kaputt.append(f"{urlparse(ziel).path} → {e}"[:80])
    st = OK if not kaputt else WARN
    aus.append(ergebnis("links", "Website", "Sitemap-Seiten und interne Links", st,
                        f"{len(urls)} Sitemap-Seiten + {len(bekannt)} weitere interne Ziele abgerufen",
                        f"{geprueft} Abrufe, {len(kaputt)} fehlerhaft" + (": " + "; ".join(kaputt[:12]) if kaputt else ""),
                        tiefe="Externe Links werden nicht geprueft",
                        auswirkung="" if st == OK else "Besucher und Suchmaschinen laufen auf Fehlerseiten",
                        schritt="" if st == OK else "Links/Weiterleitungen im Repo finanz-medizin korrigieren (Freigabe noetig)"))
    aus.append(ergebnis("platzhalter", "Website", "Sichtbare Platzhalter [[...]] (u. a. Pflichtangaben)", OK if not platzhalter else WARN,
                        "Quelltext aller Sitemap-Seiten nach [[NAME]] durchsucht",
                        "keine" if not platzhalter else "Platzhalter auf: " + ", ".join(platzhalter),
                        auswirkung="" if not platzhalter else ("Unvollstaendige Pflichtangaben sind fuer Besucher gelb sichtbar; "
                                                               "im Impressum z. B. die Berufshaftpflicht nach VersVermV (Abmahnrisiko)"),
                        schritt="" if not platzhalter else "Angaben aus dem Versicherungsschein liefern; Aenderung im Repo finanz-medizin vorbereiten (Freigabe noetig)",
                        prio="hoch" if any(p in ("/impressum.html", "/datenschutz.html") for p in platzhalter) else ""))
    # Rechtsseiten: Registernummern muessen im Impressum stehen
    imp = seiten_html.get(BASIS + "/impressum.html") or ""
    if not imp:
        try:
            imp = h("GET", BASIS + "/impressum.html").text
        except Exception:  # noqa: BLE001
            imp = ""
    pflicht = ["D-5V3H-7KX3I-54", "D-F-107-RV51-31"]
    fehlt = [p for p in pflicht if p not in imp]
    aus.append(ergebnis("impressum", "Website", "Impressum mit Registernummern §34d/§34f", OK if imp and not fehlt else WARN,
                        "Impressum abgerufen, Registernummern gesucht",
                        "beide vorhanden" if imp and not fehlt else f"fehlt: {fehlt or 'Seite nicht abrufbar'}",
                        auswirkung="" if not fehlt else "Pflichtangaben unvollstaendig (Abmahnrisiko)"))
    if modus == "monat":
        alt, heute = [], jetzt().date()
        for u, lm in lastmod.items():
            try:
                tage = (heute - dt.date.fromisoformat(lm[:10])).days
                if tage > 180:
                    alt.append(f"{urlparse(u).path} ({lm[:10]})")
            except ValueError:
                pass
        aus.append(ergebnis("aktualitaet", "Website", "Aktualitaet wichtiger Seiten (lastmod)", OK if not alt else WARN,
                            "lastmod aller Sitemap-Eintraege, Grenze 180 Tage",
                            f"{len(lastmod)} Eintraege mit Datum; aelter als 180 Tage: " + (", ".join(alt[:10]) or "keine"),
                            schritt="" if not alt else "Inhalte pruefen und ggf. aktualisieren"))
    return aus


def _seo_werte(text: str) -> dict:
    def eins(muster):
        m = re.search(muster, text, flags=re.I | re.S)
        return html.unescape(m.group(1)).strip() if m else ""
    return {
        "title": eins(r"<title[^>]*>(.*?)</title>"),
        "description": eins(r'<meta\s+name=["\']description["\']\s+content=["\'](.*?)["\']'),
        "canonical": eins(r'<link\s+rel=["\']canonical["\']\s+href=["\'](.*?)["\']'),
        "robots": eins(r'<meta\s+name=["\']robots["\']\s+content=["\'](.*?)["\']').lower(),
        "h1": len(re.findall(r"<h1\b", text, flags=re.I)),
        "img_ohne_alt": len([t for t in re.findall(r"<img\b[^>]*>", text, flags=re.I) if not re.search(r"\salt=", t)]),
    }


def p_seo_crawl(h: Http):
    """Technischer SEO-Crawl der Live-Seite: nur GET-Abrufe, keine Nebenwirkungen."""
    try:
        sm = h("GET", BASIS + CFG["sitemap"]).text
        urls = re.findall(r"<loc>([^<]+)</loc>", sm)
    except Exception as e:  # noqa: BLE001
        return [ergebnis("seo_crawl", "SEO", "Technischer SEO-Crawl", UNGEPRUEFT, "Sitemap lesen", f"nicht abrufbar: {e}"[:150])]
    fehler, hinweise, titel = [], [], {}
    for u in urls:
        pfad = urlparse(u).path or "/"
        try:
            r = h("GET", u, versuche=2)
        except Exception as e:  # noqa: BLE001
            fehler.append(f"{pfad}: nicht abrufbar ({e})"[:90])
            continue
        if r.status_code != 200:
            fehler.append(f"{pfad}: HTTP {r.status_code} (Sitemap darf nur 200-Seiten enthalten)")
            continue
        w = _seo_werte(r.text)
        if "noindex" in w["robots"]:
            fehler.append(f"{pfad}: noindex, steht aber in der Sitemap")
        if w["canonical"] != u:
            fehler.append(f"{pfad}: Canonical {w['canonical'] or 'fehlt'}")
        if not w["title"]:
            fehler.append(f"{pfad}: Title fehlt")
        else:
            titel.setdefault(w["title"], []).append(pfad)
        if not w["description"]:
            hinweise.append(f"{pfad}: Meta-Description fehlt")
        if w["h1"] != 1:
            hinweise.append(f"{pfad}: {w['h1']} H1")
        if w["img_ohne_alt"]:
            hinweise.append(f"{pfad}: {w['img_ohne_alt']} Bild(er) ohne alt")
    for t, pfade in titel.items():
        if len(pfade) > 1:
            hinweise.append("doppelter Title: " + ", ".join(pfade))
    # robots.txt darf die Seite nicht sperren und soll auf die Sitemap zeigen
    try:
        rob = h("GET", BASIS + "/robots.txt").text
        gruppe = re.split(r"(?im)^user-agent:\s*\*\s*$", rob)
        if len(gruppe) > 1 and re.search(r"(?im)^disallow:\s*/\s*$", gruppe[1].split("User-agent")[0]):
            fehler.append("robots.txt sperrt die ganze Seite (Disallow: /)")
        if "sitemap:" not in rob.lower():
            hinweise.append("robots.txt nennt keine Sitemap")
    except Exception as e:  # noqa: BLE001
        hinweise.append(f"robots.txt nicht abrufbar ({e})"[:90])
    st = FEHLER if fehler else WARN if hinweise else OK
    return [ergebnis("seo_crawl", "SEO", "Technischer SEO-Crawl (Indexierung, Canonical, Title, H1, Alt-Texte)", st,
                     f"{len(urls)} Sitemap-Seiten und robots.txt abgerufen",
                     "alle Seiten indexierbar, selbstreferenzielles Canonical, Title/Description/H1 vorhanden"
                     if st == OK else "; ".join((fehler + hinweise)[:12]),
                     auswirkung="" if st == OK else "Seiten werden falsch oder gar nicht bei Google indexiert",
                     schritt="" if st == OK else "Im Repo finanz-medizin korrigieren; tools/seo_audit.py zeigt dieselben Punkte lokal (Freigabe noetig)")]


def p_gtm(h: Http):
    """Prueft den veroeffentlichten GTM-Container (oeffentliche Datei gtm.js, nur lesen)."""
    gid = CFG.get("gtm_id", "")
    if not gid:
        return [ergebnis("gtm", "Tracking", "GTM-Container", UNGEPRUEFT, "–", "gtm_id fehlt in config.json")]
    try:
        r = h("GET", f"https://www.googletagmanager.com/gtm.js?id={gid}", versuche=2)
    except Exception as e:  # noqa: BLE001
        return [ergebnis("gtm", "Tracking", "GTM-Container", UNGEPRUEFT, "gtm.js abrufen", str(e)[:150])]
    if r.status_code != 200:
        return [ergebnis("gtm", "Tracking", "GTM-Container veroeffentlicht", FEHLER, "gtm.js abrufen", f"HTTP {r.status_code}",
                         auswirkung="Kein Tracking ueber GTM", schritt="Container in GTM veroeffentlichen")]
    t = r.text
    ver = re.search(r'"version"\s*:\s*"(\d+)"', t)
    ga4 = CFG.get("ga4_mess_id", "") in t
    lead = CFG.get("gtm_konversion_event", "fm_lead") in t
    st = OK if ga4 and lead else WARN
    fehlt = [n for n, ok in (("GA4-Tag " + CFG.get("ga4_mess_id", ""), ga4),
                              ("Trigger fuer Ereignis " + CFG.get("gtm_konversion_event", "fm_lead"), lead)) if not ok]
    return [ergebnis("gtm", "Tracking", "GTM-Container: GA4 und Lead-Konversion", st, f"gtm.js?id={gid} gelesen",
                     f"Version {ver.group(1) if ver else '?'}; " + ("GA4 und Lead-Trigger vorhanden" if st == OK else "fehlt: " + ", ".join(fehlt)),
                     auswirkung="" if st == OK else "Anfragen werden nicht als Konversion gemessen (wichtig fuer Ads)",
                     schritt="" if st == OK else "In GTM: Trigger Benutzerdefiniertes Ereignis 'fm_lead' + GA4-Ereignis/Ads-Konversion anlegen und veroeffentlichen")]


def p_header(h: Http):
    try:
        r = h("GET", BASIS + "/")
        fehlt = [k for k in ("Strict-Transport-Security", "Content-Security-Policy", "X-Frame-Options", "X-Content-Type-Options")
                 if k not in r.headers]
        return [ergebnis("header", "Website", "Sicherheits-Header", OK if not fehlt else WARN, "Antwort-Header der Startseite",
                         "alle vorhanden" if not fehlt else f"fehlt: {fehlt}",
                         schritt="" if not fehlt else "netlify.toml im Repo finanz-medizin pruefen")]
    except Exception as e:  # noqa: BLE001
        return [ergebnis("header", "Website", "Sicherheits-Header", UNGEPRUEFT, "Antwort-Header", str(e)[:150])]


def p_ba_api(h: Http, modus: str, simuliere=()):
    b = CFG["ba_api"]
    kopf = {b["key_header"]: b["key_wert_oeffentlich"]}
    seiten = 1 if modus in ("kurz", "waechter") else b["seiten"]
    alle, dauer, status = [], [], []
    url = b["url"] + ("-simuliert" if "ba_kaputt" in simuliere else "")
    try:
        for p in range(1, seiten + 1):
            if p > 1:
                time.sleep(b["pause_sek"])
            t0 = time.time()
            r = h("GET", url, params={**b["parameter"], "page": str(p)}, headers=kopf, timeout=20, versuche=2)
            dauer.append(int((time.time() - t0) * 1000))
            status.append(r.status_code)
            if r.status_code == 429:
                return [ergebnis("ba_api", "MFA-Pipeline", "BA-Jobsuche-API", WARN, "Begrenzter Live-Abruf",
                                 f"429 Rate Limit (Retry-After {r.headers.get('Retry-After')})",
                                 schritt="Abrufrate der Pipeline pruefen")]
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:100]}")
            j = r.json()
            liste = j.get("ergebnisliste")
            if liste is None:
                raise RuntimeError(f"Antwortstruktur geaendert, Schluessel: {list(j)[:8]}")
            alle.append((j, liste))
    except Exception as e:  # noqa: BLE001
        return [ergebnis("ba_api", "MFA-Pipeline", "BA-Jobsuche-API (Datenquelle der MFA-Pipeline)", FEHLER,
                         f"GET /pc/v6/jobs, {seiten} Seite(n) à {b['parameter']['size']}", str(e)[:250],
                         auswirkung="Die MFA-Pipeline bekommt keine neuen Stellenanzeigen",
                         schritt="Endpunkt/Antwortformat der BA pruefen (zuletzt v4→v6 am 05.09.2026)")]
    eintraege = [x for _, l in alle for x in l]
    refs = [x.get("referenznummer") for x in eintraege]
    eindeutig = len(set(r for r in refs if r))
    arbeitgeber = len({x.get("arbeitgeberKundennummerHash") or x.get("firma") for x in eintraege})
    ohne_hash = sum(1 for x in eintraege if not x.get("arbeitgeberKundennummerHash"))
    mfa = sum(1 for x in eintraege if re.search(r"Medizinische|MFA|Arzthelfer", str(x.get("hauptberuf", "")) + str(x.get("stellenangebotsTitel", "")), re.I))
    pflicht_fehlt = sum(1 for x in eintraege for f in b["pflichtfelder"] if not x.get(f))
    neueste = max((x.get("aenderungsdatum", "") for x in eintraege), default="")
    paginierung = "–"
    if len(alle) > 1:
        s1 = {x.get("referenznummer") for x in alle[0][1]}
        s2 = {x.get("referenznummer") for x in alle[1][1]}
        paginierung = "Seiten ueberschneidungsfrei" if not (s1 & s2) else f"{len(s1 & s2)} Dubletten zwischen Seite 1 und 2"
    max_erg = alle[0][0].get("maxErgebnisse")
    probleme = []
    if not eintraege or not max_erg:
        probleme.append("keine Treffer")
    if pflicht_fehlt:
        probleme.append(f"{pflicht_fehlt} fehlende Pflichtfelder")
    if "Dubletten" in paginierung and len(s1 & s2) > 2:
        probleme.append(paginierung)
    elif "Dubletten" in paginierung:
        paginierung += " (nachrutschende Live-Daten; Pipeline dedupliziert ueber referenznummer)"
    if eintraege and mfa / len(eintraege) < 0.5:
        probleme.append(f"nur {mfa}/{len(eintraege)} MFA-relevant")
    st = OK if not probleme else WARN
    return [ergebnis("ba_api", "MFA-Pipeline", "BA-Jobsuche-API (Datenquelle der MFA-Pipeline)", st,
                     f"Begrenzter Live-Abruf: {seiten} Seite(n) à {b['parameter']['size']}, Pause {b['pause_sek']} s, Zeitlimit 20 s",
                     (f"HTTP {status}, {dauer} ms; maxErgebnisse={max_erg}; {len(eintraege)} roh, {eindeutig} eindeutige Anzeigen, "
                      f"{mfa} MFA-relevant, {arbeitgeber} eindeutige Arbeitgeber ({ohne_hash} ohne Hash); "
                      f"neueste Aenderung {neueste[:10]}; Pflichtfelder fehlend: {pflicht_fehlt}; Paginierung: {paginierung}"),
                     tiefe="Prueft Quelle, Authentifizierung (oeffentliche Client-ID), Struktur, Paginierung. Nicht die Pipeline selbst.",
                     auswirkung="" if st == OK else "Datenqualitaet der Quelle eingeschraenkt",
                     schritt="" if st == OK else "Filter der Pipeline pruefen")]


def p_cookiebot(h: Http):
    """Ist die Domain in der Cookiebot-Domaingruppe freigeschaltet? Ohne
    Freigabe zeigt Cookiebot weder Banner noch Cookie-Erklaerung – dann kann
    kein Besucher einwilligen und kein Tracking startet."""
    cbid = CFG.get("cookiebot_cbid", "dc9e5b3c-0d46-44ba-9432-5a00df77d01b")
    domain = urlparse(BASIS).netloc
    befunde, fehl = [], []
    for name, pfad in (("Banner", f"/{cbid}/cc.js?renew=false&referer={domain}&dnt=false&init=false"),
                       ("Cookie-Erklaerung", f"/{cbid}/cdreport.js?referer={domain}")):
        try:
            r = h("GET", "https://consent.cookiebot.com" + pfad, headers={"Referer": BASIS + "/"})
            gesperrt = "not authorized" in r.text
            befunde.append(f"{name}: HTTP {r.status_code}, {'NICHT freigeschaltet' if gesperrt else 'freigeschaltet'}")
            if gesperrt or r.status_code != 200:
                fehl.append(name)
        except Exception as e:  # noqa: BLE001
            return [ergebnis("cookiebot", "Tracking", "Cookiebot: Domain freigeschaltet", UNGEPRUEFT, "Abruf cc.js/cdreport.js", str(e)[:150])]
    st = OK if not fehl else FEHLER
    return [ergebnis("cookiebot", "Tracking", "Cookiebot: Banner und Cookie-Erklärung für die Domain freigeschaltet", st,
                     f"cc.js und cdreport.js von Cookiebot mit Referer {domain} abgerufen",
                     "; ".join(befunde) + ("" if not fehl else f" – Cookiebot meldet: Domain {domain.upper()} ist nicht in der Domaingruppe {cbid} freigeschaltet"),
                     tiefe="Prüft die Antwort von Cookiebot für genau diese Domain, unabhängig von der Bot-Erkennung im Browser",
                     auswirkung="" if st == OK else ("Besucher sehen kein Cookie-Banner und können nicht einwilligen: GA4, Clarity, Metricool und "
                                                     "HubSpot-Tracking starten bei niemandem, die Cookie-Erklärung ist leer. Es entstehen praktisch keine Messdaten."),
                     schritt="" if st == OK else ("Cookiebot Manager → Einstellungen → Domains & Aliasse: finanz-medizin.com (und www.finanz-medizin.com) "
                                                  "zur Domaingruppe hinzufügen; danach Scan auslösen. Prüfen, ob das Cookiebot-Abo aktiv ist."),
                     prio="hoch" if fehl else "")]


def p_browser(modus: str, out: Path, simuliere=()):
    ziel = out / "browser.json"
    try:
        subprocess.run(["node", str(HIER / "browser.js"), str(HIER / "config.json"), str(ziel), modus, ",".join(simuliere)],
                       check=True, timeout=900, capture_output=True, text=True)
        return json.loads(ziel.read_text())
    except subprocess.CalledProcessError as e:
        return {"fehler": (e.stderr or str(e))[-300:]}
    except Exception as e:  # noqa: BLE001
        return {"fehler": str(e)[:300]}


def bewerte_browser(b: dict, h: Http):
    if not b or b.get("fehler"):
        return [ergebnis("browser", "Website", "Browserpruefung Desktop/Mobil", UNGEPRUEFT, "Playwright (Chromium)",
                         f"Browserlauf gescheitert: {(b or {}).get('fehler', 'keine Daten')}"[:300])]
    aus = []
    # Fehlgeschlagene eigene Ressourcen nachpruefen: Im Ausfuehrungsnetz brechen
    # einzelne Requests am Proxy ab. Was beim Nachladen 200 liefert, ist kein Befund der Website.
    nachpruef = {}
    for s in b["seiten"]:
        for a in s.get("antworten_fehler", []):
            u = a["url"]
            if u in nachpruef or "/api/" in u:
                continue
            try:
                nachpruef[u] = h("GET", u, versuche=3).status_code
            except Exception:  # noqa: BLE001
                nachpruef[u] = None
    for s in b["seiten"]:
        sid = f"browser_{s['viewport']}_{s['seite']}"
        probleme, hinweise = [], []
        st = OK
        if s.get("fehler") or (s.get("status") or 0) >= 400:
            st = FEHLER
            probleme.append(f"Seite nicht geladen: {s.get('fehler') or s.get('status')}")
        echte = [f"{urlparse(a['url']).path} {a['status']}" for a in s.get("antworten_fehler", [])
                 if "/api/" not in a["url"] and nachpruef.get(a["url"]) not in (200, 304)]
        flak = [a for a in s.get("antworten_fehler", []) if "/api/" not in a["url"] and nachpruef.get(a["url"]) in (200, 304)]
        if echte:
            st = max(st, WARN, key=RANG.get)
            probleme.append("Ressourcen fehlerhaft: " + ", ".join(echte[:5]))
        if flak:
            hinweise.append(f"{len(flak)} Ressource(n) nur im Testnetz kurz fehlgeschlagen, beim Nachladen 200")
        if s.get("js_fehler"):
            st = max(st, WARN, key=RANG.get)
            probleme.append("JavaScript-Fehler: " + " | ".join(sorted(set(s["js_fehler"]))[:3]))
        csp_alle = sorted({re.sub(r".*Loading the script '([^']+)'.*", r"\1", k) for k in s.get("konsole_fehler", []) if "Content Security Policy" in k})
        csp = [u for u in csp_alle if not any(x in u for x in CFG.get("csp_nur_automatisiert", []))]
        if len(csp_alle) > len(csp):
            hinweise.append("CSP blockiert ein Cookiebot-Zusatzskript, das nur fuer automatisierte Browser nachgeladen wird")
        if csp:
            st = max(st, WARN, key=RANG.get)
            probleme.append("Von CSP blockiert: " + ", ".join(csp[:3]))
        if s.get("tracker_vor_consent"):
            st = FEHLER
            probleme.append("Tracker ohne Einwilligung geladen: " + ", ".join(s["tracker_vor_consent"][:3]))
        if s["viewport"] == "mobil" and (s.get("ueberlauf_px") or 0) > 4:
            st = max(st, WARN, key=RANG.get)
            probleme.append(f"horizontales Ueberlaufen {s['ueberlauf_px']} px")
        if s.get("platzhalter_sichtbar"):
            st = max(st, WARN, key=RANG.get)
            probleme.append("Platzhalter [[...]] sichtbar")
        for c in s.get("ctas", []):
            if c["anzahl"] == 0:
                st = FEHLER
                probleme.append(f"Handlungsaufforderung fehlt: {c['selektor']}")
        api = s.get("api", {})
        if api.get("/api/slots") and api["/api/slots"] >= 500:
            hinweise.append(f"/api/slots im Browser: {api['/api/slots']}")
        ctas_txt = ", ".join(f"{c['selektor']}: {c['anzahl']} ({c['sichtbar']} sichtbar)" for c in s.get("ctas", [])) or "–"
        aus.append(ergebnis(sid, "Website", f"{s['name']} – {s['viewport']}", st,
                            "Chromium laedt die Seite, sammelt JS-/Konsolenfehler, fehlgeschlagene Requests, prueft Ueberlauf und CTAs",
                            (f"HTTP {s.get('status')}, {s.get('ladezeit_ms')} ms; CTAs: {ctas_txt}"
                             + ("; " + "; ".join(probleme) if probleme else "") + ("; Hinweis: " + "; ".join(hinweise) if hinweise else "")),
                            tiefe="Kein Absenden von Formularen; optische Pruefung nur ueber Messwerte, kein Bildvergleich",
                            auswirkung="" if st == OK else "Besucher sehen Fehler oder koennen nicht handeln",
                            schritt="" if st == OK else "Befund im Browser nachstellen, Korrektur im Repo finanz-medizin vorbereiten (Freigabe noetig)",
                            kritisch=st == FEHLER))
    c = b.get("consent") or {}
    if not c.get("geprueft"):
        aus.append(ergebnis("consent", "Tracking", "Consent und Tracking-Einbindung", UNGEPRUEFT, "Playwright",
                            f"nicht ausgefuehrt: {c.get('fehler', 'keine Daten')}"[:200]))
    else:
        vor = c.get("tracker_vor_einwilligung") or []
        if vor:
            st, beleg = FEHLER, "Tracker VOR Einwilligung: " + ", ".join(vor[:3])
        elif not c.get("zustimmung_gesetzt"):
            st, beleg = UNGEPRUEFT, "Cookiebot nicht geladen oder Einwilligung nicht setzbar"
        else:
            fehlt = [n for n, k in (("GTM", "gtm_geladen"), ("GA4 gtag", "gtag_geladen"), ("Clarity", "clarity_geladen"),
                                    ("GA4-Messtreffer", "ga4_treffer_erzeugt")) if not c.get(k)]
            st = OK if not fehlt else WARN
            beleg = ("vor Einwilligung 0 Tracker-Requests; nach Statistik-Einwilligung geladen: "
                     + ", ".join(n for n, k in (("GTM", "gtm_geladen"), ("GA4", "gtag_geladen"), ("Clarity", "clarity_geladen")) if c.get(k))
                     + ("; GA4 erzeugt Messtreffer (abgefangen, nicht gesendet)" if c.get("ga4_treffer_erzeugt") else "")
                     + (f"; FEHLT: {fehlt}" if fehlt else ""))
        aus.append(ergebnis("consent", "Tracking", "Consent-Verhalten und Tracking-Einbindung (GA4, Clarity, GTM)", st,
                            "Frische Sitzung ohne Einwilligung, danach Statistik-Einwilligung ueber die Cookiebot-API",
                            beleg,
                            tiefe=("Belegt: Ladelogik und dass GA4 einen Treffer erzeugt. NICHT belegt: Eingang der Daten in GA4/Clarity "
                                   "(Messtreffer werden bewusst abgefangen). Ob Besucher das Banner sehen, prüft die Cookiebot-Domainfreigabe."),
                            auswirkung="" if st == OK else "Messung faellt aus oder verstoesst gegen die Einwilligungspflicht",
                            schritt="" if st == OK else "Consent-Block in den Seiten pruefen (SETUP.md Abschnitt 5)",
                            kritisch=st == FEHLER))
    m = b.get("marketing") or {}
    if m:
        if not m.get("geprueft"):
            aus.append(ergebnis("consent_marketing", "Tracking", "Marketing-Einwilligung (GTM, HubSpot-Tracking, Metricool)", UNGEPRUEFT,
                                "Playwright", f"nicht ausgefuehrt: {m.get('fehler', 'Cookiebot nicht geladen')}"[:200]))
        else:
            fehlt = [n for n, k in (("GTM", "gtm"), ("HubSpot-Tracking", "hubspot"), ("Metricool", "metricool")) if m.get(k) != 200]
            falsch = m.get("ga4_oder_clarity_ohne_statistik") or []
            vor = m.get("tracker_vor_einwilligung") or []
            st = FEHLER if (vor or falsch) else OK if not fehlt else WARN
            aus.append(ergebnis("consent_marketing", "Tracking", "Marketing-Einwilligung (GTM, HubSpot-Tracking, Metricool)", st,
                                "Frische Sitzung, nur Kategorie Marketing über die Cookiebot-API",
                                f"GTM {m.get('gtm')}, HubSpot-Skript {m.get('hubspot')}, Metricool {m.get('metricool')}"
                                + (f"; FEHLT: {fehlt}" if fehlt else "") + (f"; GA4/Clarity trotz fehlender Statistik-Einwilligung: {falsch}" if falsch else "")
                                + (f"; Tracker vor Einwilligung: {vor[:2]}" if vor else ""),
                                tiefe="Messtreffer werden abgefangen; belegt Ladelogik und Erreichbarkeit der Skripte",
                                auswirkung="" if st == OK else "Social-Media-/CRM-Tracking misst nicht oder verstößt gegen die Einwilligung",
                                schritt="" if st == OK else "Consent-Block in den Seiten pruefen"))
    ce = b.get("cookie_erklaerung") or {}
    if ce:
        st = UNGEPRUEFT if not ce.get("geprueft") else OK if ce.get("tabellen") else WARN
        aus.append(ergebnis("cookie_erklaerung", "Tracking", "Cookie-Erklärung auf der Cookie-Richtlinie befüllt", st,
                            "Seite /cookie-richtlinie.html im Browser, Cookiebot-Tabellen gezählt",
                            f"{ce.get('tabellen', 0)} Tabellen, {ce.get('zeilen', 0)} Zeilen" + (f"; {ce.get('fehler')}" if ce.get("fehler") else ""),
                            auswirkung="" if st == OK else "Die Cookie-Erklärung ist leer – die Datenschutzzusage gegenüber Besuchern ist nicht eingelöst",
                            schritt="" if st == OK else "Siehe Cookiebot-Domainfreigabe; danach Scan in Cookiebot auslösen"))
    return aus


# ----------------------------------------------------------------- Kommando: pruefen
def kmd_pruefen(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    sim = tuple(x for x in (a.simuliere or "").split(",") if x)
    modus, f = modus_aufloesen(a.modus, jetzt().date())
    h = Http()
    log = []
    ergebnisse = []

    def lauf(name, fn, *args):
        t0 = time.time()
        try:
            r = fn(*args)
        except Exception as e:  # noqa: BLE001  Fehlerisolierung: ein Check reisst die anderen nicht mit
            r = [ergebnis(f"intern_{name}", "Technik-Check", f"Pruefung {name}", UNGEPRUEFT, name, f"Skriptfehler: {type(e).__name__}: {e}"[:250])]
        log.append(f"{jetzt():%H:%M:%S} {name}: {len(r)} Ergebnis(se), {time.time()-t0:.1f} s")
        ergebnisse.extend(r)

    lauf("seiten", p_seiten, h, sim)
    lauf("lead_api", p_lead_api, h, sim)
    lauf("slots", p_slots, h)
    if modus != "waechter":
        lauf("dns", p_dns, h)
        lauf("zertifikat", p_zertifikat, h, sim)
        lauf("weiterleitungen", p_weiterleitungen, h)
        lauf("calendly_seite", p_calendly_seite, h)
        lauf("cookiebot", p_cookiebot, h)
        lauf("ba_api", p_ba_api, h, modus, sim)
        b = p_browser(modus, out, sim)
        lauf("browser", bewerte_browser, b, h)
    if tiefe_von(modus) >= 2:
        lauf("links", p_sitemap_links, h, modus)
        lauf("header", p_header, h)
        lauf("seo_crawl", p_seo_crawl, h)
        lauf("gtm", p_gtm, h)

    # Bestaetigung: kritische Fehler nach 60 s erneut messen
    kritisch = [e for e in ergebnisse if e["kritisch"] and e["status"] == FEHLER]
    if kritisch and not a.ohne_bestaetigung:
        time.sleep(60)
        neu = {}
        for fn, args in ((p_seiten, (h, sim)), (p_lead_api, (h, sim)), (p_slots, (h,))):
            try:
                for e in fn(*args):
                    neu[e["id"]] = e
            except Exception:  # noqa: BLE001
                pass
        for e in ergebnisse:
            if e["id"] in neu and e["status"] == FEHLER:
                if neu[e["id"]]["status"] == FEHLER:
                    e["bestaetigt"] = True
                    e["beleg"] += " | 2. Messung nach 60 s: weiterhin FEHLER"
                else:
                    e["status"] = WARN
                    e["kritisch"] = False
                    e["beleg"] += f" | 2. Messung nach 60 s: {neu[e['id']]['status']} (voruebergehend)"
        log.append(f"{jetzt():%H:%M:%S} Bestaetigungsmessung fuer {len(kritisch)} kritische Befunde")

    daten = {"version": 1, "modus": modus, "faellig": f, "simuliert": list(sim), "gestartet": log[0][:8] if log else "",
             "erzeugt": jetzt().isoformat(timespec="seconds"), "http_aufrufe": h.zaehler, "log": log, "ergebnisse": ergebnisse}
    (out / "skript.json").write_text(json.dumps(daten, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"modus": modus, "ergebnisse": len(ergebnisse),
                      "status": {s: sum(1 for e in ergebnisse if e["status"] == s) for s in RANG}}, ensure_ascii=False))
    return 0


# ----------------------------------------------------------------- Dienste-Fakten bewerten
def _ts(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def bewerte_dienste(d: dict, modus: str, vorher: dict, simuliere=()):
    aus = []
    jetzt_utc = dt.datetime.now(dt.timezone.utc)
    if "kein_zugriff" in simuliere:
        d = dict(d)
        d["close"] = {"ok": False, "grund": "SIMULIERT: Zugriff verweigert (Test 'fehlender Zugriff')"}

    def block(name):
        b = d.get(name)
        if not isinstance(b, dict):
            return None, "nicht erhoben (Routine hat keine Daten geliefert)"
        if not b.get("ok"):
            return None, b.get("grund") or "kein Zugriff"
        return b, ""

    # Netlify Deploy
    n, grund = block("netlify")
    if not n:
        aus.append(ergebnis("netlify_deploy", "Netlify", "Produktiver Deploy", UNGEPRUEFT, "Netlify-Connector", grund,
                            schritt="Netlify-Connector in Claude pruefen"))
    else:
        st = OK if n.get("deploy_state") == "ready" and not n.get("deploy_fehler") else FEHLER
        aus.append(ergebnis("netlify_deploy", "Netlify", "Produktiver Deploy (finanz-medizincom)", st,
                            "Aktueller Production-Deploy ueber Netlify-API",
                            f"Status {n.get('deploy_state')}, veroeffentlicht {n.get('published_at', '–')[:16]}, Commit {str(n.get('commit'))[:8]}, "
                            f"Fehlermeldung: {n.get('deploy_fehler') or 'keine'}",
                            auswirkung="" if st == OK else "Letzte Aenderungen nicht live oder Seite defekt",
                            schritt="" if st == OK else "Netlify → Deploys: Build-Log ansehen", kritisch=st == FEHLER))
        # Function-Logs 24 h
        lead5 = n.get("lead_5xx_24h")
        hs_fehl = n.get("lead_hubspot_fehlerzeilen_24h")
        if lead5 is None:
            aus.append(ergebnis("netlify_lead_logs", "Leadstrecke", "Fehler der Lead-Function (24 h)", UNGEPRUEFT,
                                "Netlify-Observability", "nicht erhoben"))
        else:
            st = FEHLER if lead5 else (WARN if hs_fehl else OK)
            aus.append(ergebnis("netlify_lead_logs", "Leadstrecke", "Fehler der Lead-Function in echten Anfragen (24 h)", st,
                                "Netlify-Request-Logs /api/lead: HTTP-5xx und Logzeilen 'fehlgeschlagen'",
                                f"/api/lead-Aufrufe 24 h: {n.get('lead_aufrufe_24h', '–')}, davon 5xx: {lead5}; "
                                f"Logzeilen mit HubSpot-Fehler: {hs_fehl if hs_fehl is not None else '–'}",
                                tiefe="Netlify-Logs reichen im aktuellen Tarif nur 24 h zurueck; Wochenenden sind montags nicht abgedeckt",
                                auswirkung="" if st == OK else ("Mindestens eine echte Anfrage ist NICHT im CRM angekommen" if lead5
                                                                 else "Ein Weg ins CRM (Kontakt oder Formular) ist ausgefallen"),
                                schritt="" if st == OK else "Netlify-Forms-Mail pruefen und die Anfrage von Hand in Close anlegen; Zugangsdaten der Function pruefen",
                                kritisch=bool(lead5)))
        fuenf = n.get("site_5xx_24h") or []
        andere = [x for x in fuenf if "/api/slots" not in x.get("url", "")]
        aus.append(ergebnis("netlify_5xx", "Netlify", "Serverfehler (5xx) der Website, 24 h", OK if not andere else WARN,
                            "Netlify-Request-Logs StatusCode ≥ 500 (ohne /api/slots, das separat bewertet wird)",
                            f"{len(fuenf)} 5xx gesamt, davon ohne /api/slots: {len(andere)}" + (": " + "; ".join(f"{x.get('url','')[-60:]} {x.get('zeit','')[11:16]}" for x in andere[:5]) if andere else "")))
    # Leadabgleich Netlify Forms <-> Close (Ziel-CRM seit der Umstellung)
    cl_, cgrund_ = block("close")
    hs, hgrund = block("hubspot")
    seit_close = _ts(CFG["crm"]["close_seit"])
    if not n or not cl_:
        aus.append(ergebnis("leadabgleich", "Leadstrecke", "Abgleich echte Anfragen ↔ Close", UNGEPRUEFT,
                            "Netlify-Forms-Zeitstempel gegen Close-Leads", cgrund_ or grund,
                            auswirkung="Ob echte Anfragen in Close ankommen, ist heute nicht belegt",
                            schritt="Close-/Netlify-Connector in der Routine pruefen"))
        aus.append(ergebnis("lead_e2e", "Leadstrecke", "Leadübergabe Ende-zu-Ende (Website → Close)", UNGEPRUEFT, "–", cgrund_ or grund))
    else:
        tol = dt.timedelta(minutes=CFG["abgleich_toleranz_min"])
        seit = _ts(vorher.get("erzeugt")) if vorher else None
        seit = seit or (jetzt_utc - dt.timedelta(days=3))
        leads = [_ts(k.get("created_at")) for k in cl_.get("website_leads", [])] + \
                [_ts(k.get("updated_at")) for k in cl_.get("website_leads", [])]
        leads = [k for k in leads if k]
        hs_zeiten = []
        if hs:
            for k in hs.get("website_kontakte", []):
                hs_zeiten += [t for t in (_ts(k.get("createdate")), _ts(k.get("lastmodifieddate"))) if t]
        ohne, mit, ohne_crm_pfad, falsch = [], [], [], []
        # Wechselt das Ziel-CRM, gelten alte Belege und gesehene Eingaenge nicht mehr.
        crm_wechsel = (vorher or {}).get("crm_ziel") != CFG["crm"]["ziel"]
        letzter_beleg = None if crm_wechsel else _ts((vorher or {}).get("lead_letzter_beleg"))
        gesehen = set() if crm_wechsel else set((vorher or {}).get("abgleich_gesehen", []))
        erst_lauf = not vorher or crm_wechsel
        for f in n.get("forms", []):
            t = _ts(f.get("last_submission_at"))
            if not t:
                continue
            treffer = any(abs(k - t) <= tol for k in leads)
            if treffer and (not letzter_beleg or t > letzter_beleg):
                letzter_beleg = t
            schluessel = f"{f['name']}@{t.isoformat()}"
            # Beim ersten Lauf alles seit der Umstellung auf Close nachpruefen.
            grenze = seit_close if erst_lauf else seit
            if t < grenze or schluessel in gesehen:
                continue
            gesehen.add(schluessel)
            if treffer:
                mit.append(f"{f['name']} {t:%d.%m. %H:%M}")
            elif f["name"] in CFG["netlify_forms_ohne_crm"] and not f.get("submission_count"):
                ohne_crm_pfad.append(f"{f['name']} {t:%d.%m. %H:%M} UTC (von Netlify nicht als gueltig gezaehlt)")
            elif any(abs(k - t) <= tol for k in hs_zeiten):
                if any(u and abs((u - t).total_seconds()) <= tol.total_seconds() for u in
                       (_ts(x) for x in CFG["crm"].get("fehlleitung_uebernommen", []))):
                    mit.append(f"{f['name']} {t:%d.%m. %H:%M} (von Hand nach Close uebernommen)")
                else:
                    falsch.append(f"{f['name']} {t:%d.%m. %H:%M} UTC")
            else:
                ohne.append(f"{f['name']} {t:%d.%m. %H:%M} UTC")
        st = FEHLER if (ohne or falsch) else WARN if ohne_crm_pfad else OK
        aus.append(ergebnis("leadabgleich", "Leadstrecke", "Abgleich neue Anfragen (Netlify Forms) ↔ Close", st,
                            f"Neue Einsendungen seit {(seit_close if erst_lauf else seit).astimezone(TZ):%d.%m. %H:%M} gegen Close-Leads (±{CFG['abgleich_toleranz_min']} min)",
                            (f"in Close angekommen: {', '.join(mit) or 'keine'}"
                             + (f"; NUR IN HUBSPOT (falsches CRM): {', '.join(falsch)}" if falsch else "")
                             + (f"; in KEINEM CRM: {', '.join(ohne)}" if ohne else "")
                             + (f"; nur Netlify (kein CRM-Weg, vermutlich Spam): {', '.join(ohne_crm_pfad)}" if ohne_crm_pfad else "")),
                            tiefe="Netlify meldet je Formular nur die letzte Einsendung; zwischen zwei Laeufen koennen mehrere liegen",
                            auswirkung=("" if st == OK else
                                        "Website-Anfragen landen nicht in Close, wo das Team arbeitet – sie bleiben unbearbeitet" if (falsch or ohne)
                                        else "Native Formularabsendung ohne JavaScript erreicht kein CRM"),
                            schritt=("" if st == OK else
                                     "Betroffene Anfragen aus HubSpot bzw. Netlify Forms von Hand in Close uebernehmen; "
                                     "Website-Anbindung auf Close umstellen (vorbereiteter Patch, Freigabe noetig)" if (falsch or ohne)
                                     else "Netlify → Forms → 'frage' (auch Spam) ansehen; falls echt: in Close anlegen"),
                            prio="hoch" if st != OK else "", kritisch=bool(falsch or ohne)))
        aus.append(ergebnis("lead_e2e", "Leadstrecke", "Leadübergabe Ende-zu-Ende (Website → Close)",
                            OK if letzter_beleg and (jetzt_utc - letzter_beleg).days <= CFG["lead_beleg_max_tage"] else UNGEPRUEFT,
                            "Passiv: letzte echte Anfrage, deren Eingang in Close zeitgleich belegt ist (aktiver Testlead abgewaehlt)",
                            f"letzter Beleg: {letzter_beleg.astimezone(TZ):%d.%m.%Y %H:%M}" if letzter_beleg else "noch kein Beleg fuer einen Eingang in Close",
                            tiefe=f"OK nur, wenn der Beleg hoechstens {CFG['lead_beleg_max_tage']} Tage alt ist",
                            schritt="" if letzter_beleg and (jetzt_utc - letzter_beleg).days <= CFG["lead_beleg_max_tage"] else
                            "Ohne aktuelle echte Anfrage ist der Eingang ungeprueft. Optional woechentlichen Testlead freigeben."))
        d["_abgleich_gesehen"] = sorted(gesehen)[-60:]
        d["_lead_letzter_beleg"] = letzter_beleg.isoformat() if letzter_beleg else None
    # Fehlleitung: Website-Kontakte, die nach der Umstellung in HubSpot entstanden sind
    if hs:
        uebernommen = {_ts(x) for x in CFG["crm"].get("fehlleitung_uebernommen", [])}
        def _uebernommen(k):
            t = _ts(k.get("createdate"))
            return bool(t) and any(u and abs((t - u).total_seconds()) < 120 for u in uebernommen)
        neu_hs = [k for k in hs.get("website_kontakte", [])
                  if (_ts(k.get("createdate")) or jetzt_utc) >= seit_close and not _uebernommen(k)]
        st = FEHLER if neu_hs else OK
        aus.append(ergebnis("crm_fehlleitung", "Leadstrecke", "Website-Anfragen im falschen CRM (HubSpot statt Close)", st,
                            f"HubSpot-Kontakte mit Website-Herkunft, angelegt seit Umstellung auf Close ({seit_close.astimezone(TZ):%d.%m.%Y})",
                            (f"{len(neu_hs)} Kontakt(e) in HubSpot: " + ", ".join(
                                f"{(k.get('quelle') or '–')[:40]} {_ts(k.get('createdate')).astimezone(TZ):%d.%m. %H:%M}" for k in neu_hs[:6]))
                            if neu_hs else "keine",
                            tiefe="Zeigt das Ziel des produktiven Website-Codes anhand echter Eingaenge",
                            auswirkung="" if st == OK else "Die Website schreibt weiter nach HubSpot; in Close kommt nichts an",
                            schritt="" if st == OK else "Website-Anbindung auf Close umstellen (Patch liegt bereit) und die genannten Anfragen nach Close uebernehmen",
                            prio="hoch" if neu_hs else "", kritisch=bool(neu_hs)))
    # MFA-Pipeline (Ablage in Close)
    m = (cl_ or {}).get("mfa")
    if tiefe_von(modus) >= 1 and cl_ and m:
        neu = _ts(m.get("neueste_created_at"))
        alter = (jetzt_utc - neu).days if neu else None
        pc = CFG["mfa_pipeline"]
        st = OK if alter is not None and alter <= pc["frische_warnung_tage"] else WARN if alter is not None and alter <= pc["frische_fehler_tage"] else FEHLER
        aus.append(ergebnis("mfa_close", "MFA-Pipeline", "MFA-Leads in Close: Frische und Pflichtfelder", st,
                            "Close-Leads mit gesetztem Feld 'MFA Status'",
                            (f"{m.get('gesamt')} Leads; neuester {neu.astimezone(TZ):%d.%m.%Y} ({alter} Tage alt); "
                             f"ohne Telefon: {m.get('ohne_telefon', '–')}; ohne E-Mail: {m.get('ohne_email', '–')}") if neu else "keine Datensaetze",
                            tiefe="Belegt den letzten Schreibvorgang nach Close. Code und Laufprotokolle liegen nur lokal auf dem Mac.",
                            auswirkung="" if st == OK else "Keine frischen MFA-Leads; Stellenanzeigen veralten schnell",
                            schritt="" if st == OK else "Pipeline auf dem Mac laufen lassen oder Grund fuer die Pause festhalten"))
    # Outbound-Aktivitaeten (Close)
    ob, ogrund = block("outbound")
    if not ob:
        aus.append(ergebnis("outbound", "Vertrieb", "Outbound-Aktivitäten (Close, 7 Tage)", UNGEPRUEFT, "Close-Connector", ogrund))
    else:
        anrufe = ob.get("anrufe_7t") or 0
        mit_outcome = ob.get("anrufe_mit_outcome_7t") or 0
        quote = (mit_outcome / anrufe) if anrufe else None
        probleme = []
        if anrufe == 0:
            probleme.append("keine ausgehenden Anrufe in 7 Tagen")
        if quote is not None and quote < 0.8:
            probleme.append(f"nur {mit_outcome} von {anrufe} Anrufen mit Anruf-Ergebnis ({quote:.0%})")
        st = WARN if probleme else OK
        aus.append(ergebnis("outbound", "Vertrieb", "Outbound-Aktivitäten und Datenpflege (Close, 7 Tage)", st,
                            "Ausgehende Anrufe, Gespräche ≥ 60 s, Anruf-Ergebnisse, Statuswechsel, Termine, E-Mails der letzten 7 Tage",
                            "; ".join(probleme) or "Anrufe und Ergebnispflege im Rahmen",
                            tiefe="Zahlen aus Close; ein Gespräch ≥ 60 s ist eine Annäherung an „Entscheider/Praxis erreicht“",
                            auswirkung="" if st == OK else ("Ohne Anruf-Ergebnis laufen die Close-Workflows (Status, Wiedervorlagen, Mailserien) nicht an "
                                                            "und Erfolgsquoten sind nicht messbar" if quote is not None and quote < 0.8 else "Keine Vertriebsaktivität"),
                            schritt="" if st == OK else "Nach jedem Anruf im Power Dialer das Anruf-Ergebnis (Outcome) setzen"))
        d["_kennzahlen"] = ob
    # Make
    mk, mgrund = block("make")
    if not mk:
        aus.append(ergebnis("make", "Finanz-Befund", "Make-Szenario Finanz-Befund", UNGEPRUEFT, "Make-Connector", mgrund))
    else:
        probleme = []
        for s in mk.get("szenarien", []):
            if s.get("id") in CFG["make_szenarien_live"]:
                if not s.get("isActive") or s.get("isPaused") or s.get("isinvalid"):
                    probleme.append(f"{s.get('name')}: aktiv={s.get('isActive')}, pausiert={s.get('isPaused')}, ungueltig={s.get('isinvalid')}")
                if s.get("dlqCount"):
                    probleme.append(f"{s.get('name')}: {s['dlqCount']} unvollstaendige Ausfuehrungen")
                alt = ((vorher or {}).get("make_fehler") or {}).get(str(s.get("id")), s.get("errors", 0))
                if (s.get("errors") or 0) > alt:
                    probleme.append(f"{s.get('name')}: neue Fehler ({alt} → {s.get('errors')})")
        d["_make_fehler"] = {str(s.get("id")): s.get("errors", 0) for s in mk.get("szenarien", [])}
        st = OK if not probleme else FEHLER
        live = [s for s in mk.get("szenarien", []) if s.get("id") in CFG["make_szenarien_live"]]
        aus.append(ergebnis("make", "Finanz-Befund", "Make-Szenario Finanz-Befund (PDF-Mail)", st,
                            "Status des Szenarios am Webhook, den finanz-befund.html aufruft",
                            "; ".join(probleme) or "; ".join(f"{s.get('name')}: aktiv, {s.get('executions')} Ausfuehrungen, {s.get('errors')} Fehler" for s in live),
                            tiefe="Kein Testaufruf des Webhooks (wuerde eine echte Mail ausloesen)",
                            auswirkung="" if st == OK else "Finanz-Befund-PDF wird nicht verschickt",
                            schritt="" if st == OK else "Make → Szenario → Verlauf ansehen", kritisch=st == FEHLER))
    # Calendly
    cl, cgrund = block("calendly")
    if not cl:
        aus.append(ergebnis("calendly", "Terminstrecke", "Calendly freie Termine", UNGEPRUEFT, "Calendly-Connector", cgrund))
    else:
        frei = cl.get("freie_zeiten_7t")
        st = OK if cl.get("event_aktiv") and frei else WARN
        aktuell = str(cl.get("scheduling_url") or "").rstrip("/")
        verlinkt = CFG.get("calendly_link_website", "").rstrip("/")
        # Feste Termin-Links (calendly.com/d/...) gehoeren nicht zur Konto-Adresse, kein Vergleich.
        if aktuell and verlinkt and "/d/" not in verlinkt and aktuell != verlinkt:
            aus.append(ergebnis("calendly_link", "Terminstrecke", "Calendly-Link auf der Website passt zum Konto", WARN,
                                "Calendly-Adresse des Kontos gegen den Link im Finanz-Befund",
                                f"Konto: {aktuell}; Website/Vorlagen verlinken: {verlinkt}",
                                tiefe="Calendly antwortet auch für alte Adressen mit HTTP 200; ob die alte Adresse noch bucht, ist nur im echten Browser sichtbar",
                                auswirkung="Wer im Finanz-Befund oder in einer Close-Mail auf „Termin buchen“ klickt, landet ggf. auf einer leeren Calendly-Seite",
                                schritt="Link einmal im Browser testen; falls tot: Calendly-Adresse zurück auf finanz-medizin stellen oder Links in finanz-befund.html und in den Close-Vorlagen anpassen",
                                prio="hoch"))
        aus.append(ergebnis("calendly", "Terminstrecke", "Calendly: Termintyp aktiv und buchbar", st,
                            "Termintyp und verfuegbare Zeiten der naechsten 7 Tage (nur lesend, keine Buchung)",
                            f"Termintyp aktiv: {cl.get('event_aktiv')}, Dauer {cl.get('dauer_min')} min, freie Zeiten 7 Tage: {frei}",
                            tiefe="Keine Testbuchung (wuerde einen echten Termin anlegen)",
                            auswirkung="" if st == OK else "Ueber den Finanz-Befund ist kein Termin buchbar",
                            schritt="" if st == OK else "Calendly-Verfuegbarkeit pruefen"))
    # GA4 / Search Console (Daten)
    if tiefe_von(modus) >= 3 or d.get("ga4") or d.get("search_console"):
        for key, titel, schritt in (("ga4", "GA4-Daten (Eingang der Messung)", "GA4-Datenzugriff einrichten (Supermetrics-Testphase am 27.10.2026 abgelaufen) oder GA4-Connector verbinden"),
                                    ("search_console", "Search Console (Indexierung, Auffaelligkeiten)", "Search Console in Supermetrics/Claude verbinden")):
            b, g = block(key)
            if not b:
                aus.append(ergebnis(key, "Analytics", titel, UNGEPRUEFT, "Datenabruf", g, schritt=schritt,
                                    auswirkung="Ob Messdaten bzw. Suchdaten aktuell eingehen, ist nicht belegt"))
            else:
                st = OK if b.get("frisch") else WARN
                aus.append(ergebnis(key, "Analytics", titel, st, b.get("pruefung", "Datenabruf"), b.get("beleg", "")))
    # Automation selbst
    if vorher:
        v = vorher.get("versand") or {}
        alter_h = (jetzt_utc - (_ts(vorher.get("erzeugt")) or jetzt_utc)).total_seconds() / 3600
        st = OK if v.get("status") in ("ok", "nicht_noetig") else WARN if not v else FEHLER
        aus.append(ergebnis("automation_vorlauf", "Technik-Check", "Vorheriger Lauf und dessen Versand", st,
                            "Zustand des letzten Laufs aus der Ablage",
                            f"letzter Lauf {(_ts(vorher.get('erzeugt')) or jetzt_utc).astimezone(TZ):%d.%m. %H:%M} ({alter_h:.0f} h her), "
                            f"Gesamtstatus {vorher.get('gesamt')}, Versand: {v.get('status', 'nicht quittiert')} – {v.get('beleg', '')}"[:300],
                            schritt="" if st == OK else "Versandweg pruefen (Gmail-Connector)"))
    else:
        aus.append(ergebnis("automation_vorlauf", "Technik-Check", "Vorheriger Lauf und dessen Versand", UNGEPRUEFT,
                            "Zustand des letzten Laufs aus der Ablage", "kein vorheriger Zustand gefunden (erster Lauf oder Ablage nicht lesbar)"))
    return aus


# ----------------------------------------------------------------- Kommando: bericht
def gesamtstatus(erg):
    st = max((e["status"] for e in erg), key=RANG.get, default=OK)
    if st == UNGEPRUEFT:
        return "OK MIT LÜCKEN"
    return st


def vergleiche(erg, vorher):
    alt = {e["id"]: e["status"] for e in (vorher or {}).get("ergebnisse_kurz", [])}
    neu, fort, behoben = [], [], []
    for e in erg:
        if e["status"] in (WARN, FEHLER):
            (fort if alt.get(e["id"]) in (WARN, FEHLER) else neu).append(e)
    jetzt_ids = {e["id"]: e for e in erg}
    neu_bedeutung = set()
    if (vorher or {}).get("crm_ziel") != CFG["crm"]["ziel"]:
        neu_bedeutung = {"leadabgleich", "lead_e2e"}
    for i, s in alt.items():
        if s in (WARN, FEHLER) and jetzt_ids.get(i, {}).get("status") == OK and i not in neu_bedeutung:
            behoben.append(jetzt_ids[i])
    return neu, fort, behoben


def alarm_entscheidung(erg, vorher, modus, hauptlauf_heute, f):
    """Begrenzte Stoerungsmeldungen: einmal pro Stoerung, Erinnerung fruehestens
    nach 24 h, Entwarnung bei Wiederherstellung."""
    alt = dict((vorher or {}).get("alarme", {}))
    jetzt_iso = jetzt().isoformat(timespec="seconds")
    neu_alarme, entwarnungen, erinnerungen = [], [], []
    aktiv = {e["id"]: e for e in erg if e["kritisch"] and e["status"] == FEHLER}
    for i, e in aktiv.items():
        if i not in alt:
            alt[i] = {"seit": jetzt_iso, "gemeldet": jetzt_iso, "titel": e["titel"]}
            neu_alarme.append(e)
        else:
            gem = _ts(alt[i]["gemeldet"])
            if gem and (jetzt() - gem).total_seconds() >= CFG["alarm"]["erinnerung_stunden"] * 3600:
                alt[i]["gemeldet"] = jetzt_iso
                erinnerungen.append(e)
    gepruefte = {e["id"]: e for e in erg}
    for i in list(alt):
        if i.startswith("hauptlauf_"):
            continue
        if i not in aktiv and gepruefte.get(i, {}).get("status") in (OK, WARN):
            entwarnungen.append(dict(gepruefte[i], titel=alt[i].get("titel", i)))
            del alt[i]
    # Heartbeat: Hauptlauf heute ausgeblieben?
    fehlt_haupt = (modus == "waechter" and f["arbeitstag"] and hauptlauf_heute in ("nein", "versandfehler"))
    hb_key = f"hauptlauf_{f['datum']}"
    if fehlt_haupt and hb_key not in alt:
        titel = "Hauptlauf heute ausgeblieben" if hauptlauf_heute == "nein" else "Bericht des Hauptlaufs nicht zugestellt"
        alt[hb_key] = {"seit": jetzt_iso, "gemeldet": jetzt_iso, "titel": titel}
        neu_alarme.append(ergebnis("hauptlauf", "Technik-Check", titel, FEHLER,
                                   "Waechter sucht den Zustand des heutigen 07:10-Laufs in der Drive-Ablage und dessen Versandquittung",
                                   f"Stand {f['datum']}: " + ("kein Hauptlauf-Zustand gefunden" if hauptlauf_heute == "nein" else "Versand als fehlgeschlagen quittiert"),
                                   schritt="Routine 'Technik-Check Finanz-Medizin' pruefen (claude.ai/code → Routinen) bzw. Gmail-Connector pruefen",
                                   kritisch=True))
    for k in [k for k in alt if k.startswith("hauptlauf_") and k != hb_key]:
        del alt[k]
    return alt, neu_alarme, erinnerungen, entwarnungen


ZEICHEN = {OK: "✅", WARN: "⚠️", FEHLER: "❌", UNGEPRUEFT: "◻️"}
FARBE = {OK: "#1b7f3b", WARN: "#a66300", FEHLER: "#b00020", UNGEPRUEFT: "#555"}


def render(erg, meta, neu, fort, behoben, ang, alarm_txt):
    d = meta["datum_lesbar"]
    gesamt = meta["gesamt"]
    zaehl = {s: sum(1 for e in erg if e["status"] == s) for s in RANG}
    wichtig = sorted([e for e in erg if e["status"] in (FEHLER, WARN)], key=lambda e: (-RANG[e["status"]], {"hoch": 0, "mittel": 1, "niedrig": 2}.get(e["prio"], 3)))
    ungeprueft = [e for e in erg if e["status"] == UNGEPRUEFT]
    zeilen = []
    zeilen.append(f"Technik-Check Finanz-Medizin – {d} – {gesamt}")
    zeilen.append(f"Lauf: {meta['modus_lesbar']}, erzeugt {meta['erzeugt_lesbar']} ({CFG['zeitzone']})" + (" – TESTLAUF" if meta["test"] else ""))
    zeilen.append(f"Ergebnis: {zaehl[OK]} OK, {zaehl[WARN]} WARNUNG, {zaehl[FEHLER]} FEHLER, {zaehl[UNGEPRUEFT]} UNGEPRÜFT")
    if alarm_txt:
        zeilen += ["", alarm_txt]
    zeilen += ["", "WICHTIGSTES UND AUSWIRKUNG AUFS BUSINESS"]
    if not wichtig:
        zeilen.append("  Keine Fehler oder Warnungen. Ungepruefte Bereiche siehe unten.")
    for e in wichtig[:8]:
        zeilen.append(f"  [{e['status']}] [{e['prio']}] {e['titel']}: {e['auswirkung'] or e['beleg'][:120]}")
        if e["schritt"]:
            zeilen.append(f"      → Naechster Schritt: {e['schritt']}")
    zeilen += ["", f"VERAENDERUNG ZUM LETZTEN LAUF: neu {len(neu)}, fortbestehend {len(fort)}, behoben {len(behoben)}"]
    for t, l in (("neu", neu), ("fortbestehend", fort), ("behoben", behoben)):
        for e in l:
            zeilen.append(f"  {t}: {e['titel']} ({e['status']})")
    zeilen += ["", "UNGEPRUEFTE BEREICHE (fehlender Zugang oder bewusst ausgelassen – NICHT OK)"]
    for e in ungeprueft:
        zeilen.append(f"  {e['titel']}: {e['beleg'][:160]}" + (f" → {e['schritt']}" if e["schritt"] else ""))
    zeilen += ["", "ALLE PRUEFUNGEN"]
    system = None
    for e in sorted(erg, key=lambda e: (e["system"], e["id"])):
        if e["system"] != system:
            system = e["system"]
            zeilen.append(f"\n  {system}")
        zeilen.append(f"  [{e['status']}] {e['titel']} – {e['zeit'][11:16]}")
        zeilen.append(f"      Pruefung: {e['pruefung']}")
        zeilen.append(f"      Beleg: {e['beleg']}")
        if e["tiefe"]:
            zeilen.append(f"      Prueftiefe: {e['tiefe']}")
    zeilen += ["", "LAUFSTATUS DER AUTOMATION", f"  {meta['laufstatus']}", "",
               "Dieser Bericht wurde automatisch erzeugt (Technik-Check, Routine in Claude Code). "
               "Er enthaelt keine Kundendaten. Anleitung: github.com/webuildwealth/WBW/tree/claude/bold-newton-88hjpt/technik-check"]
    text = "\n".join(zeilen)

    def zeile(e):
        return (f"<tr><td style='padding:4px 8px;color:{FARBE[e['status']]};font-weight:600;white-space:nowrap'>{ZEICHEN[e['status']]} {e['status']}</td>"
                f"<td style='padding:4px 8px'><b>{html.escape(e['titel'])}</b><br><span style='color:#444'>{html.escape(e['beleg'])}</span>"
                + (f"<br><span style='color:#777;font-size:12px'>Prüfung: {html.escape(e['pruefung'])}" + (f" · Tiefe: {html.escape(e['tiefe'])}" if e['tiefe'] else "") + "</span>")
                + (f"<br><span style='color:#b00020'>→ {html.escape(e['schritt'])}</span>" if e["schritt"] and e["status"] != OK else "")
                + f"</td><td style='padding:4px 8px;color:#777;white-space:nowrap'>{e['zeit'][11:16]}</td></tr>")

    h = [f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#111;max-width:860px'>",
         f"<h2 style='margin:0 0 4px'>Technik-Check Finanz-Medizin – {d}</h2>",
         f"<div style='font-size:18px;font-weight:700;color:{FARBE.get(gesamt, '#555') if gesamt in FARBE else '#555'}'>Gesamtstatus: {gesamt}</div>",
         f"<p>{meta['modus_lesbar']} · erzeugt {meta['erzeugt_lesbar']} ({CFG['zeitzone']}){' · <b>TESTLAUF</b>' if meta['test'] else ''}<br>"
         f"{zaehl[OK]} OK · {zaehl[WARN]} WARNUNG · {zaehl[FEHLER]} FEHLER · {zaehl[UNGEPRUEFT]} UNGEPRÜFT</p>"]
    if alarm_txt:
        h.append(f"<p style='background:#fdecea;padding:8px'>{html.escape(alarm_txt)}</p>")
    h.append("<h3>Wichtigstes und Auswirkung aufs Business</h3><ul>")
    if not wichtig:
        h.append("<li>Keine Fehler oder Warnungen. Ungeprüfte Bereiche siehe unten.</li>")
    for e in wichtig[:8]:
        h.append(f"<li><b style='color:{FARBE[e['status']]}'>{e['status']}</b> [{e['prio']}] <b>{html.escape(e['titel'])}</b>: "
                 f"{html.escape(e['auswirkung'] or e['beleg'][:160])}" + (f"<br>→ <i>{html.escape(e['schritt'])}</i>" if e["schritt"] else "") + "</li>")
    h.append("</ul>")
    h.append(f"<h3>Veränderung zum letzten Lauf</h3><p>Neu: {len(neu)} · fortbestehend: {len(fort)} · behoben: {len(behoben)}</p><ul>")
    for t, l in (("neu", neu), ("fortbestehend", fort), ("behoben", behoben)):
        for e in l:
            h.append(f"<li>{t}: {html.escape(e['titel'])} ({e['status']})</li>")
    h.append("</ul><h3>Ungeprüfte Bereiche (fehlender Zugang oder bewusst ausgelassen – nicht OK)</h3><ul>")
    for e in ungeprueft:
        h.append(f"<li><b>{html.escape(e['titel'])}</b>: {html.escape(e['beleg'][:200])}" + (f" → {html.escape(e['schritt'])}" if e["schritt"] else "") + "</li>")
    h.append("</ul><h3>Alle Prüfungen</h3><table style='border-collapse:collapse;font-size:13px'>")
    system = None
    for e in sorted(erg, key=lambda e: (e["system"], e["id"])):
        if e["system"] != system:
            system = e["system"]
            h.append(f"<tr><td colspan=3 style='padding:10px 8px 2px;font-weight:700;border-bottom:1px solid #ccc'>{html.escape(system)}</td></tr>")
        h.append(zeile(e))
    h.append(f"</table><h3>Laufstatus der Automation</h3><p>{html.escape(meta['laufstatus'])}</p>"
             "<p style='color:#777;font-size:12px'>Automatisch erzeugt (Technik-Check, Routine in Claude Code). Enthält keine Kundendaten. "
             "Anleitung: github.com/webuildwealth/WBW/tree/claude/bold-newton-88hjpt/technik-check</p></div>")
    return text, "".join(h)


def kennzahlen_text(k):
    if not k:
        return [], ""
    z = [("Ausgehende Anrufe", k.get("anrufe_7t")), ("davon Gespräche ≥ 60 s", k.get("gespraeche_7t")),
         ("erreichte Leads (eindeutig)", k.get("leads_angerufen_7t")), ("Gesprächszeit (Min.)", k.get("gespraechsminuten_7t")),
         ("Anrufe mit Anruf-Ergebnis", k.get("anrufe_mit_outcome_7t")), ("E-Mails gesendet", k.get("emails_gesendet_7t")),
         ("E-Mails eingegangen", k.get("emails_eingang_7t")), ("Termine (Meetings) im Zeitraum", k.get("termine_7t")),
         ("Termine kommende 7 Tage", k.get("termine_naechste_7t")), ("Statuswechsel → Termin gelegt", k.get("status_termin_7t")),
         ("Statuswechsel → Interesse/will Mail", k.get("status_interesse_7t")), ("Statuswechsel → Kunde", k.get("status_kunde_7t")),
         ("Offene Opportunities", k.get("opportunities_offen"))]
    z = [(a, b) for a, b in z if b is not None]
    text = ["", f"OUTBOUND-KENNZAHLEN (Close, {k.get('zeitraum', 'letzte 7 Tage')})"] + [f"  {a}: {b}" for a, b in z]
    if k.get("anrufe_je_tag"):
        text.append("  Anrufe je Tag: " + ", ".join(f"{t}: {n}" for t, n in k["anrufe_je_tag"].items()))
    htm = (f"<h3>Outbound-Kennzahlen (Close, {html.escape(str(k.get('zeitraum', 'letzte 7 Tage')))})</h3><table style='border-collapse:collapse;font-size:13px'>"
           + "".join(f"<tr><td style='padding:2px 10px 2px 0'>{html.escape(a)}</td><td style='padding:2px 0;font-weight:600;text-align:right'>{html.escape(str(b))}</td></tr>" for a, b in z)
           + "</table>" + (("<p style='font-size:12px;color:#555'>Anrufe je Tag: " + html.escape(", ".join(f"{t}: {n}" for t, n in k["anrufe_je_tag"].items())) + "</p>") if k.get("anrufe_je_tag") else ""))
    return text, htm


def render_kurz(erg, meta, neu, fort, behoben, alarm_txt):
    """Mailtext: alles Entscheidungsrelevante; Details stehen im Anhang."""
    zaehl = {s: sum(1 for e in erg if e["status"] == s) for s in RANG}
    nicht_ok = sorted([e for e in erg if e["status"] != OK], key=lambda e: (-RANG[e["status"]], e["system"]))
    ok = [e for e in erg if e["status"] == OK]
    t = [f"Technik-Check Finanz-Medizin – {meta['datum_lesbar']} – Gesamtstatus: {meta['gesamt']}",
         f"{meta['modus_lesbar']}, {meta['erzeugt_lesbar']} {CFG['zeitzone']}" + (" – TESTLAUF" if meta["test"] else ""),
         f"{zaehl[OK]} OK · {zaehl[WARN]} WARNUNG · {zaehl[FEHLER]} FEHLER · {zaehl[UNGEPRUEFT]} UNGEPRÜFT", ""]
    if alarm_txt:
        t += [alarm_txt, ""]
    t.append(f"Veränderung: neu {len(neu)}, fortbestehend {len(fort)}, behoben {len(behoben)}"
             + ("; behoben: " + ", ".join(e["titel"] for e in behoben) if behoben else ""))
    t += ["", "BEFUNDE UND UNGEPRÜFTES (mit Beleg und nächstem Schritt)"]
    for e in nicht_ok:
        mark = " [neu]" if e in neu else " [fortbestehend]" if e in fort else ""
        t.append(f"- {e['status']} [{e['prio']}] {e['system']}: {e['titel']}{mark}")
        t.append(f"    Beleg ({e['zeit'][11:16]}): {e['beleg'][:260]}")
        if e["auswirkung"]:
            t.append(f"    Auswirkung: {e['auswirkung']}")
        if e["schritt"]:
            t.append(f"    Nächster Schritt: {e['schritt']}")
    kt, kh = kennzahlen_text(meta.get("kennzahlen"))
    t += kt
    t += ["", f"OK ({len(ok)}): " + "; ".join(e["titel"] for e in ok), "",
          "Laufstatus: " + meta["laufstatus"][:700], "",
          "Anhang: bericht.html (alle Prüfungen mit Prüftiefe) und ergebnisse.json. Keine Kundendaten."]
    text = "\n".join(t)
    h = [f"<div style='font-family:Arial,sans-serif;font-size:14px;max-width:820px'>",
         f"<h2 style='margin:0'>Technik-Check Finanz-Medizin – {meta['datum_lesbar']}</h2>",
         f"<p style='font-size:17px;font-weight:700;color:{FARBE.get(meta['gesamt'], '#555')}'>Gesamtstatus: {html.escape(meta['gesamt'])}</p>",
         f"<p>{html.escape(meta['modus_lesbar'])} · {meta['erzeugt_lesbar']} {CFG['zeitzone']}{' · <b>TESTLAUF</b>' if meta['test'] else ''}<br>"
         f"{zaehl[OK]} OK · {zaehl[WARN]} WARNUNG · {zaehl[FEHLER]} FEHLER · {zaehl[UNGEPRUEFT]} UNGEPRÜFT<br>"
         f"Veränderung: neu {len(neu)}, fortbestehend {len(fort)}, behoben {len(behoben)}</p>"]
    if alarm_txt:
        h.append(f"<p style='background:#fdecea;padding:8px'><b>{html.escape(alarm_txt)}</b></p>")
    h.append("<h3>Befunde und Ungeprüftes</h3><table style='border-collapse:collapse;font-size:13px'>")
    for e in nicht_ok:
        mark = " <i>(neu)</i>" if e in neu else " <i>(fortbestehend)</i>" if e in fort else ""
        h.append(f"<tr><td style='padding:5px 8px;vertical-align:top;color:{FARBE[e['status']]};font-weight:700;white-space:nowrap'>{ZEICHEN[e['status']]} {e['status']}<br><span style='font-weight:400;color:#777'>{e['prio']}</span></td>"
                 f"<td style='padding:5px 8px'><b>{html.escape(e['system'])}: {html.escape(e['titel'])}</b>{mark}<br>"
                 f"<span style='color:#444'>{html.escape(e['beleg'][:260])}</span>"
                 + (f"<br>Auswirkung: {html.escape(e['auswirkung'])}" if e["auswirkung"] else "")
                 + (f"<br><span style='color:#b00020'>→ {html.escape(e['schritt'])}</span>" if e["schritt"] else "") + "</td></tr>")
    h.append("</table>" + kh)
    h.append(f"<h3>OK ({len(ok)})</h3><p style='color:#1b7f3b'>" + html.escape("; ".join(e["titel"] for e in ok)) + "</p>"
             f"<p style='color:#777;font-size:12px'>Laufstatus: {html.escape(meta['laufstatus'][:700])}<br>"
             "Anhang: bericht.html (alle Prüfungen mit Prüftiefe) und ergebnisse.json. Automatisch erzeugt, keine Kundendaten.</p></div>")
    return text, "".join(h)


def kmd_bericht(a):
    out = Path(a.out)
    skript = json.loads((out / "skript.json").read_text(encoding="utf-8"))
    dienste = json.loads(Path(a.dienste).read_text(encoding="utf-8")) if a.dienste and Path(a.dienste).exists() else {}
    vorher = json.loads(Path(a.vorher).read_text(encoding="utf-8")) if a.vorher and Path(a.vorher).exists() else {}
    sim = tuple(x for x in (a.simuliere or "").split(",") if x) + tuple(skript.get("simuliert", []))
    modus, f = skript["modus"], skript["faellig"]
    erg = list(skript["ergebnisse"])
    erg += bewerte_dienste(dienste, modus, vorher, sim)
    if "check_fehler" in sim:
        erg.append(ergebnis("simulation_fehler", "Technik-Check", "SIMULIERTER Fehler (Test)", FEHLER, "Testlauf",
                            "absichtlich erzeugter Fehler zur Pruefung der Meldekette", schritt="keiner – Test", kritisch=True))
    gesamt = gesamtstatus(erg)
    neu, fort, behoben = vergleiche(erg, vorher)
    alarme, neu_al, erinn, entw = alarm_entscheidung(erg, vorher, modus, a.hauptlauf_heute, f)
    n = jetzt()
    modus_lesbar = {"waechter": "Wächter (Kurzprüfung kritischer Strecken)", "kurz": "Täglicher Kurzcheck",
                    "woche": "Wochencheck (inkl. Kurzcheck)", "monat": "Monatscheck (inkl. Wochen- und Kurzcheck)"}[modus]
    if f.get("feiertag"):
        modus_lesbar += f" – Feiertag ({f['feiertag']})"
    vorlauf = ""
    if vorher:
        v = vorher.get("versand") or {}
        vorlauf = f"Vorheriger Lauf {(_ts(vorher.get('erzeugt')) or n).astimezone(TZ):%d.%m. %H:%M}: Versand {v.get('status', 'nicht quittiert')} ({v.get('beleg', '')})"
    laufstatus = (f"Modus {modus}; {skript.get('http_aufrufe')} HTTP-Abrufe; Schritte: " + " | ".join(skript.get("log", []))
                  + (f". {vorlauf}" if vorlauf else ". Kein vorheriger Lauf in der Ablage.")
                  + " Versand dieses Berichts wird im naechsten Bericht belegt.")
    alarm_txt = ""
    if neu_al:
        alarm_txt = "STÖRUNG (bestätigt): " + "; ".join(e["titel"] for e in neu_al)
    elif erinn:
        alarm_txt = "STÖRUNG besteht weiter (Erinnerung): " + "; ".join(e["titel"] for e in erinn)
    if entw:
        alarm_txt += (" · " if alarm_txt else "") + "ENTWARNUNG, wieder in Ordnung: " + "; ".join(e["titel"] for e in entw)
    meta = {"datum_lesbar": n.strftime("%d.%m.%Y"), "gesamt": gesamt, "modus_lesbar": modus_lesbar,
            "erzeugt_lesbar": n.strftime("%d.%m.%Y %H:%M"), "test": a.test, "laufstatus": laufstatus,
            "kennzahlen": dienste.get("_kennzahlen")}
    text, htm = render(erg, meta, neu, fort, behoben, None, alarm_txt)
    praefix = "[TEST] " if a.test else ""
    if modus == "waechter":
        betreff = f"{praefix}Technik-Check Finanz-Medizin – {meta['datum_lesbar']} – " + ("STÖRUNG" if (neu_al or erinn) else "ENTWARNUNG")
        versenden = bool(neu_al or erinn or entw)
    else:
        betreff = f"{praefix}Technik-Check Finanz-Medizin – {meta['datum_lesbar']} – {gesamt}"
        versenden = True
        if f.get("feiertag") and not any(e["status"] in (WARN, FEHLER) for e in erg):
            versenden = False
    if neu_al and modus != "waechter":
        betreff += " – STÖRUNG"
    zustand = {
        "version": 1, "art": "waechter" if modus == "waechter" else "hauptlauf", "test": a.test,
        "crm_ziel": CFG["crm"]["ziel"],
        "erzeugt": n.isoformat(timespec="seconds"), "modus": modus, "gesamt": gesamt, "betreff": betreff,
        "ergebnisse_kurz": [{"id": e["id"], "status": e["status"]} for e in erg],
        "alarme": alarme,
        "abgleich_gesehen": dienste.get("_abgleich_gesehen", (vorher or {}).get("abgleich_gesehen", [])),
        "lead_letzter_beleg": dienste.get("_lead_letzter_beleg", (vorher or {}).get("lead_letzter_beleg")),
        "make_fehler": dienste.get("_make_fehler", (vorher or {}).get("make_fehler", {})),
        "versand": None,
    }
    if modus == "waechter":
        # Der Waechter vergleicht nicht inhaltlich; er uebernimmt den Vergleichsstand des Hauptlaufs.
        zustand["ergebnisse_kurz"] = (vorher or {}).get("ergebnisse_kurz", zustand["ergebnisse_kurz"])
        zustand["abgleich_gesehen"] = (vorher or {}).get("abgleich_gesehen", [])
        zustand["lead_letzter_beleg"] = (vorher or {}).get("lead_letzter_beleg")
    ktext, khtml = render_kurz(erg, meta, neu, fort, behoben, alarm_txt)
    (out / "mail.txt").write_text(ktext, encoding="utf-8")
    (out / "mail.html").write_text(khtml, encoding="utf-8")
    (out / "bericht.txt").write_text(text, encoding="utf-8")
    (out / "bericht.html").write_text(htm, encoding="utf-8")
    (out / "betreff.txt").write_text(betreff, encoding="utf-8")
    (out / "zustand.json").write_text(json.dumps(zustand, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "ergebnisse.json").write_text(json.dumps({"meta": meta, "ergebnisse": erg, "log": skript.get("log")}, ensure_ascii=False, indent=1), encoding="utf-8")
    entscheidung = {"betreff": betreff, "versenden": versenden, "gesamt": gesamt,
                    "zustand_speichern": modus != "waechter" or bool(neu_al or erinn or entw),
                    "neue_alarme": [e["titel"] for e in neu_al], "entwarnungen": [e["titel"] for e in entw]}
    (out / "entscheidung.json").write_text(json.dumps(entscheidung, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(entscheidung, ensure_ascii=False))
    return {OK: 0, "OK MIT LÜCKEN": 0, WARN: 1, FEHLER: 2}[gesamt]


def kmd_quittung(a):
    p = Path(a.zustand)
    z = json.loads(p.read_text(encoding="utf-8"))
    z["versand"] = {"status": a.versand, "beleg": a.beleg[:300], "zeit": jetzt().isoformat(timespec="seconds")}
    p.write_text(json.dumps(z, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(z["versand"], ensure_ascii=False))
    return 0 if a.versand in ("ok", "nicht_noetig") else 2


def kmd_modus(_a):
    d = jetzt().date()
    m, f = modus_aufloesen("auto", d)
    print(json.dumps({"heute": f, "modus_auto": m}, ensure_ascii=False))
    return 0


# ----------------------------------------------------------------- Selbsttest (offline)
def kmd_selbsttest(_a):
    fehler = 0

    def soll(bed, text):
        nonlocal fehler
        print(("ok   " if bed else "FAIL ") + text)
        fehler += 0 if bed else 1

    soll(ostern(2026) == dt.date(2026, 4, 5), "Ostern 2026 = 05.04.")
    soll(not arbeitstag(dt.date(2026, 12, 25)), "25.12. kein Arbeitstag")
    soll(faellig(dt.date(2026, 11, 30))["woche"], "Mo 30.11.2026 Wochencheck")
    soll(faellig(dt.date(2026, 12, 1))["monat"], "Di 01.12.2026 Monatscheck")
    soll(faellig(dt.date(2026, 4, 7))["woche"], "Di nach Ostermontag 2026 Wochencheck")
    soll(not faellig(dt.date(2026, 12, 2))["monat"], "02.12. kein Monatscheck")
    soll(faellig(dt.date(2027, 1, 4))["monat"], "Mo 04.01.2027 Monatscheck (01.01. Feiertag)")
    e1 = [ergebnis("a", "X", "A", OK, "", ""), ergebnis("b", "X", "B", UNGEPRUEFT, "", "")]
    soll(gesamtstatus(e1) == "OK MIT LÜCKEN", "UNGEPRÜFT macht Gesamtstatus nie zu OK")
    e2 = e1 + [ergebnis("c", "X", "C", FEHLER, "", "", kritisch=True)]
    soll(gesamtstatus(e2) == FEHLER, "FEHLER dominiert")
    v = {"ergebnisse_kurz": [{"id": "c", "status": FEHLER}, {"id": "d", "status": WARN}]}
    e3 = [ergebnis("c", "X", "C", FEHLER, "", ""), ergebnis("d", "X", "D", OK, "", ""), ergebnis("e", "X", "E", WARN, "", "")]
    n, fo, b = vergleiche(e3, v)
    soll([x["id"] for x in n] == ["e"] and [x["id"] for x in fo] == ["c"] and [x["id"] for x in b] == ["d"], "Vergleich neu/fortbestehend/behoben")
    f = faellig(dt.date(2026, 11, 27))
    alt, neu_al, er, en = alarm_entscheidung(e2, {}, "kurz", "ja", f)
    soll(len(neu_al) == 1 and "c" in alt, "neuer kritischer Fehler loest genau eine Meldung aus")
    alt2, neu_al2, er2, en2 = alarm_entscheidung(e2, {"alarme": alt}, "waechter", "ja", f)
    soll(not neu_al2 and not er2, "gleiche Stoerung wird nicht wiederholt gemeldet")
    alt3, _, _, en3 = alarm_entscheidung([ergebnis("c", "X", "C", OK, "", "")], {"alarme": alt}, "waechter", "ja", f)
    soll(len(en3) == 1 and "c" not in alt3, "Wiederherstellung erzeugt Entwarnung")
    _, nh, _, _ = alarm_entscheidung([], {}, "waechter", "nein", f)
    soll(any(x["id"] == "hauptlauf" for x in nh), "ausgebliebener Hauptlauf wird erkannt")
    a4, nv, _, _ = alarm_entscheidung([], {}, "waechter", "versandfehler", f)
    soll(any("nicht zugestellt" in x["titel"] for x in nv), "Versandfehler des Hauptlaufs wird erkannt")
    _, nv2, _, _ = alarm_entscheidung([], {"alarme": a4}, "waechter", "versandfehler", f)
    soll(not nv2, "Heartbeat-Alarm wird pro Tag nur einmal gemeldet")
    d = bewerte_dienste({}, "kurz", {}, ())
    soll(all(x["status"] == UNGEPRUEFT for x in d if x["id"] != "automation_vorlauf") and d, "fehlende Dienstdaten → UNGEPRÜFT, nie OK")
    d2 = bewerte_dienste({"close": {"ok": True}, "netlify": {"ok": True, "deploy_state": "ready"}}, "kurz", {}, ("kein_zugriff",))
    soll(any(x["id"] == "leadabgleich" and x["status"] == UNGEPRUEFT and "SIMULIERT" in x["beleg"] for x in d2), "simulierter fehlender Zugriff → UNGEPRÜFT")
    fakten = {"netlify": {"ok": True, "deploy_state": "ready", "lead_5xx_24h": 0,
                          "forms": [{"name": "vermoegens-check", "last_submission_at": "2026-11-20T09:00:01Z", "submission_count": 1}]},
              "close": {"ok": True, "website_leads": []},
              "hubspot": {"ok": True, "website_kontakte": [{"createdate": "2026-11-20T09:00:00Z", "quelle": "Vermögens-Check"}]}}
    d3 = {x["id"]: x for x in bewerte_dienste(fakten, "kurz", {}, ())}
    soll(d3["leadabgleich"]["status"] == FEHLER and "NUR IN HUBSPOT" in d3["leadabgleich"]["beleg"], "Anfrage nur in HubSpot → FEHLER (falsches CRM)")
    soll(d3["crm_fehlleitung"]["status"] == FEHLER and d3["crm_fehlleitung"]["kritisch"], "Website-Kontakt in HubSpot nach Umstellung → kritischer FEHLER")
    quitt = {"netlify": dict(fakten["netlify"], forms=[{"name": "vermoegens-check", "last_submission_at": "2026-11-09T11:11:44Z", "submission_count": 1}]),
             "close": {"ok": True, "website_leads": []},
             "hubspot": {"ok": True, "website_kontakte": [{"createdate": "2026-11-09T11:11:43Z"}]}}
    d5 = {x["id"]: x for x in bewerte_dienste(quitt, "kurz", {}, ())}
    soll(d5["crm_fehlleitung"]["status"] == OK and d5["leadabgleich"]["status"] == OK, "von Hand nach Close uebernommene Altfaelle → kein Fehlalarm")
    fakten["close"]["website_leads"] = [{"created_at": "2026-11-20T09:00:02Z"}]
    fakten["hubspot"]["website_kontakte"] = []
    d4 = {x["id"]: x for x in bewerte_dienste(fakten, "kurz", {}, ())}
    soll(d4["leadabgleich"]["status"] == OK and d4["crm_fehlleitung"]["status"] == OK, "Anfrage in Close angekommen → OK")
    print(f"\n{fehler} Fehler")
    return 0 if not fehler else 2


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="kmd", required=True)
    p = sp.add_parser("pruefen")
    p.add_argument("--out", required=True)
    p.add_argument("--modus", default="auto", choices=["auto", "kurz", "woche", "monat", "waechter"])
    p.add_argument("--simuliere", default="")
    p.add_argument("--ohne-bestaetigung", action="store_true")
    b = sp.add_parser("bericht")
    b.add_argument("--out", required=True)
    b.add_argument("--dienste")
    b.add_argument("--vorher")
    b.add_argument("--hauptlauf-heute", default="ja", choices=["ja", "nein", "versandfehler"])
    b.add_argument("--simuliere", default="")
    b.add_argument("--test", action="store_true")
    q = sp.add_parser("quittung")
    q.add_argument("--zustand", required=True)
    q.add_argument("--versand", required=True, choices=["ok", "fehler", "nicht_noetig"])
    q.add_argument("--beleg", required=True)
    sp.add_parser("modus")
    sp.add_parser("selbsttest")
    a = ap.parse_args()
    try:
        return {"pruefen": kmd_pruefen, "bericht": kmd_bericht, "quittung": kmd_quittung,
                "modus": kmd_modus, "selbsttest": kmd_selbsttest}[a.kmd](a)
    except Exception as e:  # noqa: BLE001
        print(f"tc.py: Skriptfehler: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
