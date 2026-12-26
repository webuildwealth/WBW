/* ==========================================================================
   finanz-medizin.com — CookieConsent v3
   Selbst gehostet (vanilla-cookieconsent 3.3.1). Steuert Banner, Consent Mode
   v2 und das Nachladen von GTM, GA4 und Microsoft Clarity.
   ========================================================================== */
(function (w, d) {
  'use strict';

  var GTM_ID = 'GTM-T2KGZ25V';
  var GA4_ID = 'G-HXRCEKDVBD';
  var CLARITY_ID = 'yd2puqee2j';

  var gtmGestartet = false;
  var ga4Gestartet = false;
  var clarityGestartet = false;

  function gtag() {
    w.dataLayer = w.dataLayer || [];
    w.dataLayer.push(arguments);
  }

  function kategorieAkzeptiert(name) {
    return typeof w.CookieConsent !== 'undefined' &&
      typeof w.CookieConsent.acceptedCategory === 'function' &&
      w.CookieConsent.acceptedCategory(name);
  }

  /* Consent Mode v2 an die aktuelle Auswahl anbinden. security_storage bleibt
     granted: notwendige Sicherheitsfunktionen brauchen keine Einwilligung. */
  function aktualisiereConsentMode() {
    var statistik = kategorieAkzeptiert('analytics');
    var marketing = kategorieAkzeptiert('marketing');
    var notwendig = kategorieAkzeptiert('necessary');

    gtag('consent', 'update', {
      ad_storage: marketing ? 'granted' : 'denied',
      ad_user_data: marketing ? 'granted' : 'denied',
      ad_personalization: marketing ? 'granted' : 'denied',
      analytics_storage: statistik ? 'granted' : 'denied',
      functionality_storage: notwendig ? 'granted' : 'denied',
      personalization_storage: marketing ? 'granted' : 'denied',
      security_storage: 'granted'
    });
  }

  function starteGtm() {
    if (gtmGestartet) return;
    gtmGestartet = true;
    w.dataLayer = w.dataLayer || [];
    w.dataLayer.push({ 'gtm.start': new Date().getTime(), event: 'gtm.js' });
    var f = d.getElementsByTagName('script')[0];
    var j = d.createElement('script');
    j.async = true;
    j.src = 'https://www.googletagmanager.com/gtm.js?id=' + GTM_ID;
    f.parentNode.insertBefore(j, f);
  }

  function starteGa4() {
    if (ga4Gestartet) return;
    ga4Gestartet = true;
    var g = d.createElement('script');
    g.async = true;
    g.src = 'https://www.googletagmanager.com/gtag/js?id=' + GA4_ID;
    d.getElementsByTagName('script')[0].parentNode.insertBefore(g, null);
    gtag('js', new Date());
    gtag('config', GA4_ID);
  }

  function starteClarity() {
    if (clarityGestartet) {
      if (typeof w.clarity === 'function') w.clarity('consent');
      return;
    }
    clarityGestartet = true;
    w.clarity = w.clarity || function () {
      (w.clarity.q = w.clarity.q || []).push(arguments);
    };
    var t = d.createElement('script');
    t.async = true;
    t.src = 'https://www.clarity.ms/tag/' + CLARITY_ID;
    var y = d.getElementsByTagName('script')[0];
    y.parentNode.insertBefore(t, y);
    w.clarity('consent');
  }

  function widerrufeClarity() {
    if (typeof w.clarity === 'function') w.clarity('consent', false);
  }

  /* HubSpot, Metricool und vergleichbare Marketing-Skripte sind in diesem
     Repository nicht eingebunden. Falls später welche dazukommen, gehören
     sie hinter kategorieAkzeptiert('marketing'). */

  function synchronisiereDienste() {
    aktualisiereConsentMode();

    var statistik = kategorieAkzeptiert('analytics');
    var marketing = kategorieAkzeptiert('marketing');

    if (statistik || marketing) starteGtm();
    if (statistik) {
      starteGa4();
      starteClarity();
    } else {
      widerrufeClarity();
    }
  }

  function oeffneEinstellungen(ev) {
    if (ev) ev.preventDefault();
    if (w.CookieConsent && typeof w.CookieConsent.showPreferences === 'function') {
      w.CookieConsent.showPreferences();
    }
  }

  function bindeWiderruf() {
    var knoepfe = d.querySelectorAll('[data-cookie-renew]');
    Array.prototype.forEach.call(knoepfe, function (knopf) {
      knopf.hidden = false;
      knopf.addEventListener('click', oeffneEinstellungen);
    });
  }

  function starteBanner() {
    if (!w.CookieConsent || typeof w.CookieConsent.run !== 'function') return;

    w.CookieConsent.run({
      revision: 1,
      autoShow: true,
      manageScriptTags: true,
      hideFromBots: false,
      cookie: {
        name: 'cc_cookie',
        expiresAfterDays: 182,
        sameSite: 'Lax'
      },
      guiOptions: {
        consentModal: {
          layout: 'box',
          position: 'bottom left',
          equalWeightButtons: true,
          flipButtons: false
        },
        preferencesModal: {
          layout: 'box',
          equalWeightButtons: true,
          flipButtons: false
        }
      },
      categories: {
        necessary: {
          enabled: true,
          readOnly: true
        },
        analytics: {
          enabled: false,
          autoClear: {
            cookies: [
              { name: /^_ga/ },
              { name: '_gid' },
              { name: /^_gat/ },
              { name: /^_clck/ },
              { name: /^_clsk/ },
              { name: 'CLID' },
              { name: 'MUID' },
              { name: 'ANONCHK' },
              { name: 'MR' },
              { name: 'SM' },
              { name: 'SRM_B' }
            ]
          }
        },
        marketing: {
          enabled: false,
          autoClear: {
            cookies: [
              { name: /^_gcl/ },
              { name: '_fbp' },
              { name: '_fbc' }
            ]
          }
        }
      },
      language: {
        default: 'de',
        translations: {
          de: {
            consentModal: {
              title: 'Cookies auf finanz-medizin.com',
              description:
                'Wir verwenden notwendige Cookies, damit die Website funktioniert. ' +
                'Statistik- und Marketing-Cookies setzen wir nur mit Ihrer Einwilligung. ' +
                '„Alle akzeptieren“ und „Nur notwendige“ sind gleichwertig. Ihre Auswahl ' +
                'können Sie jederzeit über „Cookie-Einstellungen“ am Seitenende ändern. ' +
                'Mehr dazu in der <a href="cookie-richtlinie.html">Cookie-Richtlinie</a> ' +
                'und in der <a href="datenschutz.html">Datenschutzerklärung</a>.',
              acceptAllBtn: 'Alle akzeptieren',
              acceptNecessaryBtn: 'Nur notwendige',
              showPreferencesBtn: 'Einstellungen',
              footer:
                '<a href="cookie-richtlinie.html">Cookie-Richtlinie</a>\n' +
                '<a href="datenschutz.html">Datenschutz</a>'
            },
            preferencesModal: {
              title: 'Cookie-Einstellungen',
              acceptAllBtn: 'Alle akzeptieren',
              acceptNecessaryBtn: 'Nur notwendige',
              savePreferencesBtn: 'Auswahl speichern',
              closeIconLabel: 'Schließen',
              sections: [
                {
                  title: 'Ihre Auswahl',
                  description:
                    'Hier entscheiden Sie, welche Kategorien wir verwenden dürfen. ' +
                    'Notwendige Cookies bleiben aktiv, weil die Website sonst nicht ' +
                    'funktioniert. Statistik und Marketing sind standardmäßig aus.'
                },
                {
                  title: 'Notwendig',
                  description:
                    'Diese Cookies und vergleichbaren Speicherungen sind erforderlich, ' +
                    'damit die Website funktioniert: Ihre Einwilligungsentscheidung, ' +
                    'der Sitzungszustand der Online-Checks und der Schutz der Formulare. ' +
                    'Rechtsgrundlage ist § 25 Abs. 2 Nr. 2 TDDDG.',
                  linkedCategory: 'necessary',
                  cookieTable: {
                    headers: {
                      name: 'Name',
                      domain: 'Anbieter',
                      description: 'Zweck',
                      expiration: 'Ablauf'
                    },
                    body: [
                      {
                        name: 'cc_cookie',
                        domain: 'finanz-medizin.com',
                        description: 'Speichert Ihre Cookie-Auswahl.',
                        expiration: '182 Tage'
                      }
                    ]
                  }
                },
                {
                  title: 'Statistik',
                  description:
                    'Hilft uns zu verstehen, wie die Website genutzt wird. Dazu gehören ' +
                    'Google Analytics 4, der Google Tag Manager und Microsoft Clarity ' +
                    '(Sitzungsaufzeichnung und Heatmaps). Ohne Ihre Einwilligung werden ' +
                    'diese Dienste nicht geladen.',
                  linkedCategory: 'analytics',
                  cookieTable: {
                    headers: {
                      name: 'Name',
                      domain: 'Anbieter',
                      description: 'Zweck',
                      expiration: 'Ablauf'
                    },
                    body: [
                      {
                        name: '_ga',
                        domain: 'Google Analytics',
                        description: 'Unterscheidet Besucher für die Reichweitenmessung.',
                        expiration: 'bis zu 2 Jahre'
                      },
                      {
                        name: '_ga_*',
                        domain: 'Google Analytics',
                        description: 'Hält den Sitzungszustand der GA4-Messung.',
                        expiration: 'bis zu 2 Jahre'
                      },
                      {
                        name: '_clck',
                        domain: 'Microsoft Clarity',
                        description: 'Ordnet Seitenaufrufe einer Clarity-Sitzung zu.',
                        expiration: '1 Jahr'
                      },
                      {
                        name: '_clsk',
                        domain: 'Microsoft Clarity',
                        description: 'Verbindet Seitenaufrufe zu einer Aufzeichnung.',
                        expiration: '1 Tag'
                      }
                    ]
                  }
                },
                {
                  title: 'Marketing',
                  description:
                    'Für Werbung und deren Erfolgsmessung. Derzeit setzt diese Website ' +
                    'selbst keine Marketing-Cookies. Die Kategorie bleibt vorhanden, ' +
                    'damit eine spätere Einbindung nur nach Einwilligung starten kann. ' +
                    'Der Google Tag Manager lädt bei Zustimmung zu Statistik oder Marketing.',
                  linkedCategory: 'marketing'
                },
                {
                  title: 'Weitere Informationen',
                  description:
                    'Fragen zu Cookies beantworten wir unter ' +
                    '<a href="mailto:info@finanz-medizin.com">info@finanz-medizin.com</a>. ' +
                    'Die ausführliche Übersicht steht in der ' +
                    '<a href="cookie-richtlinie.html">Cookie-Richtlinie</a>.'
                }
              ]
            }
          }
        }
      },
      onFirstConsent: synchronisiereDienste,
      onConsent: synchronisiereDienste,
      onChange: synchronisiereDienste
    });
  }

  function start() {
    bindeWiderruf();
    starteBanner();
  }

  if (d.readyState === 'loading') {
    d.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})(window, document);
