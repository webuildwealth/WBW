#!/usr/bin/env node
/* =============================================================================
 *  Technik-Check Finanz-Medizin — Browserpruefungen (Playwright)
 *
 *  Aufruf:  node browser.js <config.json> <ausgabe.json> <modus> [simulation]
 *
 *  Prueft je Seite auf Desktop und Mobil: Ladestatus, JavaScript-Fehler,
 *  fehlgeschlagene Requests, Darstellung (horizontales Ueberlaufen, sichtbare
 *  Platzhalter), Sichtbarkeit der Handlungsaufforderungen. Dazu einmal das
 *  Consent-Verhalten: vor der Einwilligung darf kein Tracker laden, danach
 *  muessen GA4 und Clarity starten.
 *
 *  Nebenwirkungsfrei: Messtreffer an Google Analytics und Clarity sowie das
 *  Consent-Protokoll von Cookiebot werden im Browser abgefangen und nicht
 *  gesendet. Es wird kein Formular abgeschickt.
 * ========================================================================== */
'use strict';
const fs = require('fs');
const { chromium, devices } = require('playwright');

const [, , cfgPfad, ausPfad, modus = 'kurz', simulation = ''] = process.argv;
const cfg = JSON.parse(fs.readFileSync(cfgPfad, 'utf8'));
const BASIS = cfg.basis_url;
const ZEITLIMIT = 45000;

const TRACKER = /googletagmanager\.com|google-analytics\.com|analytics\.google\.com|clarity\.ms|c\.bing\.com|hs-scripts\.com|hs-analytics\.net|hubspot\.com|metricool\.com|facebook\.net|pinimg\.com/;
const ABFANGEN = /google-analytics\.com\/(g\/)?collect|analytics\.google\.com\/g\/collect|clarity\.ms\/collect|c\.clarity\.ms|c\.bing\.com|consent\.cookiebot\.com\/logconsent|hs-analytics\.net|hs-banner\.com|hubspot\.com|hscollectedforms|metricool\.com\/(?!resources\/be\.js)/;

/* Laedt eine Seite; ein haengender Teil-Request (Proxy) soll den Check nicht
   kippen, deshalb domcontentloaded und eine Wiederholung. */
async function lade(page, url) {
  let letzter;
  for (let i = 0; i < 2; i++) {
    try { return await page.goto(url, { waitUntil: 'domcontentloaded', timeout: ZEITLIMIT }); }
    catch (e) { letzter = e; await page.waitForTimeout(3000); }
  }
  throw letzter;
}

function viewports() {
  return [
    { name: 'desktop', opts: { viewport: { width: 1366, height: 900 } } },
    { name: 'mobil', opts: { ...devices['iPhone 13'] } }
  ];
}

async function pruefeSeite(browser, seite, vp) {
  const ctx = await browser.newContext({ ...vp.opts, userAgent: (vp.opts.userAgent || '') + ' ' + cfg.user_agent, locale: 'de-DE' });
  const page = await ctx.newPage();
  const r = { seite: seite.pfad, name: seite.name, viewport: vp.name, js_fehler: [], konsole_fehler: [],
              requests_fehlgeschlagen: [], antworten_fehler: [], tracker_vor_consent: [], ctas: [], api: {} };
  await page.route('**/*', (route) => {
    const u = route.request().url();
    if (ABFANGEN.test(u)) return route.abort('blockedbyclient');
    return route.continue();
  });
  page.on('pageerror', (e) => r.js_fehler.push(String(e.message || e).slice(0, 200)));
  page.on('console', (m) => { if (m.type() === 'error') r.konsole_fehler.push(m.text().slice(0, 200)); });
  page.on('requestfailed', (q) => {
    const f = (q.failure() && q.failure().errorText) || '';
    if (f.includes('BLOCKED_BY_CLIENT') || ABFANGEN.test(q.url())) return;
    r.requests_fehlgeschlagen.push({ url: q.url().slice(0, 160), grund: f.slice(0, 80) });
  });
  page.on('request', (q) => { if (TRACKER.test(q.url())) r.tracker_vor_consent.push(q.url().slice(0, 120)); });
  page.on('response', (a) => {
    const u = a.url();
    if (u.startsWith(BASIS) && a.status() >= 400) r.antworten_fehler.push({ url: u.slice(0, 160), status: a.status() });
    if (u.startsWith(BASIS + '/api/')) {
      const pfad = new URL(u).pathname;
      r.api[pfad] = a.status();
    }
  });
  const t0 = Date.now();
  try {
    let url = BASIS + seite.pfad;
    if (simulation.includes('seite_kaputt') && seite.pfad === '/') url = BASIS + '/technik-check-simulierter-fehler-404';
    const resp = await lade(page, url);
    r.status = resp ? resp.status() : null;
    await page.waitForTimeout(3500);
    r.ladezeit_ms = Date.now() - t0;
    r.titel = (await page.title()).slice(0, 120);
    const d = await page.evaluate(() => ({
      breite: document.documentElement.scrollWidth,
      fenster: window.innerWidth,
      platzhalter: /\[\[[A-Z_]+\]\]/.test(document.body.innerText),
      textlaenge: document.body.innerText.length,
      cookiebanner: !!document.querySelector('#CybotCookiebotDialog')
    }));
    r.ueberlauf_px = Math.max(0, d.breite - d.fenster);
    r.platzhalter_sichtbar = d.platzhalter;
    r.textlaenge = d.textlaenge;
    r.cookiebanner = d.cookiebanner;
    for (const sel of seite.ctas || []) {
      const n = await page.locator(sel).count();
      let sichtbar = 0;
      for (let i = 0; i < Math.min(n, 6); i++) if (await page.locator(sel).nth(i).isVisible().catch(() => false)) sichtbar++;
      // Formulare stehen weiter unten; vorhanden + im DOM genuegt dort.
      r.ctas.push({ selektor: sel, anzahl: n, sichtbar: sichtbar });
    }
  } catch (e) {
    r.fehler = String(e.message || e).split('\n')[0].slice(0, 200);
  }
  await ctx.close();
  return r;
}

async function pruefeConsent(browser) {
  const ctx = await browser.newContext({ viewport: { width: 1366, height: 900 }, userAgent: cfg.user_agent, locale: 'de-DE' });
  const page = await ctx.newPage();
  const vor = [], nach = [], abgefangen = [];
  let phase = 'vor';
  await page.route('**/*', (route) => {
    const u = route.request().url();
    if (ABFANGEN.test(u)) { abgefangen.push(u.replace(/\?.*/, '').slice(0, 100)); return route.abort('blockedbyclient'); }
    return route.continue();
  });
  page.on('request', (q) => { if (TRACKER.test(q.url())) (phase === 'vor' ? vor : nach).push(q.url().slice(0, 140)); });
  const r = { geprueft: false };
  try {
    await lade(page, BASIS + '/');
    await page.waitForTimeout(5000);
    r.cookiebot_geladen = await page.evaluate(() => typeof window.Cookiebot !== 'undefined');
    // Cookiebot blendet automatisierten Browsern das Banner aus. Die Anzeige
    // ist deshalb nicht automatisiert pruefbar; geprueft wird die Ladelogik.
    r.banner_sichtbar = await page.locator('#CybotCookiebotDialog').isVisible().catch(() => false);
    r.tracker_vor_einwilligung = [...new Set(vor)];
    if (r.cookiebot_geladen) {
      phase = 'nach';
      // Offizielle Cookiebot-API: nur Kategorie Statistik. Das Protokoll an
      // Cookiebot wird abgefangen; deshalb das Ereignis anschliessend selbst
      // ausloesen, auf das die Seite hoert.
      await page.evaluate(() => window.Cookiebot.submitCustomConsent(false, true, false));
      await page.waitForTimeout(2500);
      r.consent_nach_api = await page.evaluate(() => JSON.stringify(window.Cookiebot.consent));
      await page.evaluate(() => window.dispatchEvent(new Event('CookiebotOnAccept')));
      await page.waitForTimeout(8000);
      r.zustimmung_gesetzt = /"statistics":true/.test(r.consent_nach_api);
    } else {
      r.zustimmung_gesetzt = false;
    }
    r.tracker_nach_einwilligung = [...new Set(nach)];
    r.gtag_geladen = nach.some((u) => u.includes('gtag/js') && u.includes(cfg.ga4_mess_id));
    r.gtm_geladen = nach.some((u) => u.includes('gtm.js'));
    r.clarity_geladen = nach.some((u) => u.includes('clarity.ms/tag/' + cfg.clarity_id));
    r.ga4_treffer_erzeugt = abgefangen.some((u) => /collect/.test(u) && /google/.test(u));
    r.clarity_treffer_erzeugt = abgefangen.some((u) => /clarity\.ms\/collect/.test(u));
    r.abgefangen = [...new Set(abgefangen)];
    r.geprueft = true;
  } catch (e) {
    r.fehler = String(e.message || e).split('\n')[0].slice(0, 200);
  }
  await ctx.close();
  return r;
}

/* Marketing-Einwilligung: GTM, HubSpot-Tracking und Metricool muessen laden.
   Messtreffer werden abgefangen, geladen wird nur das Skript selbst. */
async function pruefeMarketing(browser) {
  const ctx = await browser.newContext({ viewport: { width: 1366, height: 900 }, userAgent: cfg.user_agent, locale: 'de-DE' });
  const page = await ctx.newPage();
  const vor = [], nach = [], antworten = {};
  let phase = 'vor';
  await page.route('**/*', (route) => {
    const u = route.request().url();
    if (ABFANGEN.test(u)) return route.abort('blockedbyclient');
    return route.continue();
  });
  page.on('request', (q) => { if (TRACKER.test(q.url())) (phase === 'vor' ? vor : nach).push(q.url().slice(0, 140)); });
  page.on('response', (a) => {
    const u = a.url();
    if (/gtm\.js|hs-scripts\.com\/\d+\.js|metricool\.com\/resources\/be\.js/.test(u)) antworten[u.replace(/\?.*/, '')] = a.status();
  });
  const r = { geprueft: false };
  try {
    await lade(page, BASIS + '/');
    await page.waitForTimeout(5000);
    r.tracker_vor_einwilligung = [...new Set(vor)];
    if (await page.evaluate(() => typeof window.Cookiebot !== 'undefined')) {
      phase = 'nach';
      await page.evaluate(() => window.Cookiebot.submitCustomConsent(false, false, true));
      await page.waitForTimeout(2500);
      await page.evaluate(() => window.dispatchEvent(new Event('CookiebotOnAccept')));
      await page.waitForTimeout(8000);
      r.geprueft = true;
    }
    r.angefordert = [...new Set(nach)];
    r.antworten = antworten;
    const status = (re) => { const k = Object.keys(antworten).find((u) => re.test(u)); return k ? antworten[k] : null; };
    r.gtm = status(/gtm\.js/);
    r.hubspot = status(/hs-scripts\.com/);
    r.metricool = status(/metricool\.com/);
    r.ga4_oder_clarity_ohne_statistik = nach.filter((u) => /gtag\/js|clarity\.ms\/tag/.test(u));
  } catch (e) {
    r.fehler = String(e.message || e).split('\n')[0].slice(0, 200);
  }
  await ctx.close();
  return r;
}

/* Cookiebot-Erklaerung auf der Cookie-Richtlinie: nach dem Scan stehen dort
   die gefundenen Cookies. Leer heisst: Scan fehlt oder Skript laedt nicht. */
async function pruefeCookieErklaerung(browser) {
  const ctx = await browser.newContext({ userAgent: cfg.user_agent, locale: 'de-DE' });
  const page = await ctx.newPage();
  const r = { geprueft: false };
  try {
    await lade(page, BASIS + '/cookie-richtlinie.html');
    await page.waitForTimeout(6000);
    const d = await page.evaluate(() => {
      const el = document.getElementById('CookieDeclaration') && document.querySelector('.CookieDeclaration, #CookieDeclaration + div, div.CookieDeclaration');
      const text = document.body.innerText;
      return {
        tabellen: document.querySelectorAll('.CookieDeclarationTable').length,
        zeilen: document.querySelectorAll('.CookieDeclarationTable tr').length,
        letzter_scan: (text.match(/(zuletzt aktualisiert|Letzte Aktualisierung|last updated)[^\n]{0,60}/i) || [''])[0],
        enthaelt_ga: /_ga\b/.test(text), enthaelt_clarity: /_clck/.test(text),
        element: !!el
      };
    });
    Object.assign(r, d, { geprueft: true });
  } catch (e) {
    r.fehler = String(e.message || e).split('\n')[0].slice(0, 200);
  }
  await ctx.close();
  return r;
}

(async () => {
  const aus = { gestartet: new Date().toISOString(), modus, seiten: [], consent: null };
  const browser = await chromium.launch();
  try {
    const seiten = modus === 'waechter' ? cfg.seiten_kritisch.slice(0, 5) : cfg.seiten_kritisch;
    const vps = modus === 'waechter' ? viewports().slice(0, 1) : viewports();
    for (const s of seiten) for (const vp of vps) aus.seiten.push(await pruefeSeite(browser, s, vp));
    if (modus !== 'waechter') {
      aus.consent = await pruefeConsent(browser);
      aus.marketing = await pruefeMarketing(browser);
      aus.cookie_erklaerung = await pruefeCookieErklaerung(browser);
    }
  } finally {
    await browser.close();
  }
  aus.beendet = new Date().toISOString();
  fs.writeFileSync(ausPfad, JSON.stringify(aus, null, 1));
})().catch((e) => { console.error('browser.js:', e.message); process.exit(3); });
