# Technik-Check Finanz-Medizin

Automatischer, nebenwirkungsfreier Technik-Check für finanz-medizin.com und die
angeschlossenen Systeme. Läuft als **Claude-Code-Routine in der Cloud** (unabhängig
von jedem offenen Rechner) und schickt den Bericht an `info@finanz-medizin.com`.

| | |
|---|---|
| Hauptlauf | Mo–Fr 07:10 Europe/Berlin – Kurzcheck; zusätzlich Wochencheck am ersten Arbeitstag der Woche, Monatscheck am ersten Arbeitstag des Monats |
| Wächter | Mo–Fr 09:40, 11:40, 13:40, 15:40, 17:40 – kritische Strecken + Heartbeat des Hauptlaufs; mailt nur bei Störung/Entwarnung |
| Feiertage (Berlin) | Lauf findet statt, Mail nur bei WARNUNG/FEHLER |
| Empfänger / Absender | info@finanz-medizin.com / info@finanz-medizin.com (Gmail-Connector) |
| Ablage | Google Drive, Ordner „Finanz-Medizin Technik-Check“ (Zustand, Bericht, Ergebnisse), 60 Tage |
| Code | dieses Verzeichnis, Branch `claude/bold-newton-88hjpt` von `webuildwealth/WBW` |

Das Repository ist öffentlich: **keine Geheimnisse und keine personenbezogenen Daten**
in diesem Verzeichnis. Berichte und Zustände liegen nur in Gmail und Drive.

## Aufbau

- `tc.py` – alle Prüfungen ohne Connector (HTTP, DNS, Zertifikat, Weiterleitungen,
  Links, Header, `/api/lead`-Validierung, `/api/slots`, Calendly-Seite, BA-API) sowie die
  **gesamte Bewertung**, der Vergleich mit dem letzten Lauf, Alarm-Entprellung und der Bericht.
- `browser.js` – Playwright: 7 Seiten × Desktop/Mobil, JS-/Konsolenfehler, fehlgeschlagene
  Requests, Überlauf, CTAs, Consent-Verhalten (vor/nach Einwilligung).
- `ROUTINE.md` – verbindlicher Ablauf für die Routine: Fakten aus Netlify, HubSpot, Make,
  Calendly, Supermetrics sammeln, `tc.py bericht` aufrufen, senden, Zustellung belegen, ablegen.
- `config.json` – URLs, Schwellen, IDs (keine Geheimnisse).

Claude bewertet nichts selbst; es liefert Fakten als JSON. Fehlt ein Fakt, wird der
Bereich **UNGEPRÜFT** – nie OK (Selbsttest prüft das).

## Systemübersicht (Stand 27.11.2026, verifiziert)

| System | Was geprüft wird | Quelle / Zugriff | Tiefe und Grenzen |
|---|---|---|---|
| Website finanz-medizin.com (Netlify `finanz-medizincom`, Repo `webuildwealth/finanz-medizin`, `main`) | Erreichbarkeit 7 Kernseiten, Desktop+Mobil, JS-Fehler, CTAs, Links, Header, Platzhalter | HTTP + Chromium | Keine optische Pixelprüfung |
| DNS / HTTPS | A, MX, Zertifikatslaufzeit | dns.google, crt.sh | Zertifikat aus CT-Log, nicht das ausgelieferte (Proxy terminiert TLS) |
| Leadstrecke `/api/lead` → **Close** (Ziel-CRM seit 26.10.2026) | Validierung (4 abgelehnte Testabsendungen), 5xx/Fehlerzeilen in Logs, Abgleich Netlify Forms ↔ Close, Erkennung von Anfragen, die noch in HubSpot landen | HTTP, Netlify-, Close- und HubSpot-Connector | **Kein aktiver Testlead** (abgewählt) – Ende-zu-Ende nur über echte Anfragen belegt |
| Terminstrecke | `/api/slots` (Google Kalender), Calendly Termintyp + freie Zeiten | HTTP, Calendly-Connector | Keine Testbuchung |
| Finanz-Befund | Make-Szenario am verwendeten Webhook | Make-Connector | Kein Webhook-Testaufruf (würde echte Mail auslösen) |
| Tracking/Consent | 0 Tracker vor Einwilligung; nach Statistik-Einwilligung GTM, GA4 (Treffer erzeugt, abgefangen), Clarity | Chromium + Cookiebot-API | Banner-Anzeige nicht automatisiert prüfbar; Dateneingang in GA4 nicht belegt |
| GA4-Daten, Search Console | Dateneingang/Auffälligkeiten | Supermetrics | **UNGEPRÜFT**: Testphase abgelaufen bzw. GSC nicht verbunden |
| Netlify | Production-Deploy, 5xx der letzten 24 h | Netlify-Connector | Logs nur 24 h (Tarif) |
| MFA-Pipeline | BA-API v6 live (≤ 2 Seiten à 25, Pause 1,5 s), Close-Ablage (Feld „MFA Status“): Frische, Pflichtfelder | HTTP, Close-Connector | Code/Logs liegen nur lokal auf dem Mac → nicht prüfbar |

## Befehle

Manuell auf jedem Rechner mit Python 3.11+, `requests`, Node 20+ und Playwright:

```bash
cd technik-check
python3 tc.py modus                                  # was ist heute fällig
python3 tc.py selbsttest                             # Bewertungslogik offline testen
python3 tc.py pruefen --modus kurz --out /tmp/tc     # nur Skript-Prüfungen
python3 tc.py bericht --out /tmp/tc --test           # Bericht ohne Connector-Fakten (→ viel UNGEPRÜFT)
```

Routine steuern (claude.ai/code → Routinen, oder im Claude-Chat sagen):

| Aktion | Wie |
|---|---|
| Manuell starten | Routine „Technik-Check Finanz-Medizin“ → *Run now* |
| Testlauf | *Run now* mit Text `TEST: check_fehler` (weitere Kennungen: `kein_zugriff`, `seite_kaputt`, `zertifikat`, `versandfehler`) |
| Status | Routine → letzter Lauf; Drive-Ordner; Posteingang `subject:"Technik-Check Finanz-Medizin"` |
| Pausieren | Routine → *Disable* (beide Routinen: Hauptlauf und Wächter) |
| Wiederaufnehmen | Routine → *Enable* |

## Exitcodes

`tc.py bericht`: 0 = OK/OK mit Lücken, 1 = WARNUNG, 2 = FEHLER, 3 = Skriptfehler.
`tc.py pruefen`: 0 wenn durchgelaufen, 3 bei Skriptfehler. Einzelne Prüfungen sind
gegeneinander isoliert; ein Absturz einer Prüfung wird als UNGEPRÜFT ausgewiesen.

## Robustheit

Zeitlimits je Abruf (20–45 s), bis zu 3 Versuche mit Pause bei 408/429/5xx, Pause
zwischen Abrufen (Rate Limit), kritische Fehler werden nach 60 s erneut gemessen und erst
dann gemeldet. Überlappung: jeder Lauf ist eine eigene Cloud-Sitzung mit eigenem
Arbeitsverzeichnis; Hauptlauf und Wächter liegen zeitlich 2,5 h auseinander.
Störungsmeldungen: einmal je Störung, Erinnerung frühestens nach 24 h, Entwarnung bei
Wiederherstellung. Ausbleibender Hauptlauf oder Versandfehler wird vom Wächter gemeldet.

## Grenzen (ehrlich)

- Hauptlauf und Wächter laufen auf derselben Plattform (Claude-Code-Routinen). Fällt die
  Plattform ganz aus, meldet niemand das Ausbleiben. Ein unabhängiger Heartbeat-Dienst
  (z. B. ein kostenloser Ping-Dienst) wäre die Ergänzung – nicht eingerichtet, braucht ein Konto.
- Zustellnachweis: Nachricht liegt im Posteingang von info@ (gleiches Konto). Das belegt die
  Ablage im Postfach, nicht eine externe SMTP-Zustellung.
- Wochenenden: kein Lauf; Netlify-Logs reichen nur 24 h zurück.

## Verifikation der Einrichtung (27.11.2026)

| Test | Ergebnis | Beleg |
|---|---|---|
| Vollständiger Erstlauf (Monatsumfang) mit Versand | 38 OK, 3 WARNUNG, 2 FEHLER, 4 UNGEPRÜFT; zugestellt | Gmail `1a21be91fcbc65b6`, Labels INBOX/SENT; Drive `zustand-2026-11-27-0829-hauptlauf.json` |
| Lauf über den Scheduler (Routine, frische Cloud-Sitzung) | Code geholt, `tc.py` vollständig ausgeführt (31 Prüfungen, gleiche Befunde); **Versand/Ablage scheiterten: keine Connectoren in der Routine** | Sitzungen `cse_01V9SV762N5kv7c2hiidAS6h`, `cse_01V9SV77egATkJUjH1g37kgV` |
| Fehlgeschlagener Check (simulierter Ausfall Startseite) | erkannt, nach 60 s bestätigt, als neue STÖRUNG gemeldet; bekannte Störungen nicht wiederholt | Gmail `1a21bebcf7dfc65a` ([TEST]) |
| Fehlender Zugriff (simuliert HubSpot) | Abgleich und Ende-zu-Ende als UNGEPRÜFT, nie OK | ebenda |
| Versandfehler (Adresse `.invalid`) | Gmail nimmt Auftrag an; Rückläufer des mailer-daemon erkannt; Quittung `fehler` | Gmail `1a21bebe5fca2c1a` / `1a21bebea6c7b280`, `1a21becad3cd7ed6` |
| Ausbleibender Hauptlauf / nicht zugestellter Bericht | Wächter meldet beides, je Tag nur einmal | `tc.py selbsttest` + Testlauf |
| Wiederherstellung | ENTWARNUNG nur für die behobene Strecke | Testlauf |

## Offene Blocker (Handlung nötig)

1. **Connectoren in beiden Routinen freischalten.** claude.ai/code → Routinen → „Technik-Check
   Finanz-Medizin (Hauptlauf)“ und „(Wächter)“ → Bearbeiten → Connectoren: Gmail, Google Drive,
   Netlify, Close, HubSpot, Make, Calendly (optional Supermetrics). Danach den Wächter wieder **aktivieren**
   (er ist bis dahin pausiert, damit er nicht 5× täglich nur Fehlmeldungen erzeugt).
2. GA4-Daten: Supermetrics-Testphase abgelaufen → kostenpflichtig verlängern oder anderen GA4-Zugang verbinden.
3. Search Console: in Supermetrics/Claude verbinden.
4. MFA-Pipeline-Code und -Logs: liegen nur lokal auf dem Mac; für Prüfung Repo `lead-sourcing-pipeline` vervollständigen
   oder den Mac-Ordner per Remote Control freigeben.

## Laufende Kosten

Keine neuen Dienste. Die Routinen verbrauchen Kontingent des Claude-Abos. Gemessen: Teil-Läufe
0,15–0,22 USD (Listenpreis-Äquivalent, Sonnet). Geschätzt mit Connectoren: Hauptlauf 0,5–1,0 USD,
Wächter 0,1–0,2 USD je Lauf → rund 25–45 USD/Monat Listenpreis-Äquivalent (22 Haupt- + 110 Wächterläufe).
Wer sparen will: Wächter auf 2 Läufe/Tag reduzieren.
