# Sicherheitsprüfung (November 2026)

Überprüft wurden Abhängigkeiten, Konfiguration, Authentifizierung, Docker-Setup
und typische Schwachstellenmuster im Code. Ziel war der Betrieb auf einem
Raspberry Pi im lokalen Netzwerk ([Anleitung](raspberry-pi.md)).

## Behoben

| Bereich | Befund | Maßnahme |
|---|---|---|
| Backend-Abhängigkeit | `python-jose 3.3.0`: bekannte Lücken (u. a. Token-Fälschung bei bestimmten Schlüsseltypen, ungepatcht bis 3.5.0) und unsichere Abhängigkeit `ecdsa` (Timing-Angriff) | Ersetzt durch **PyJWT 2.15.1** (gleiches HS256-Format, `aud`/`iss`/`exp`-Prüfung unverändert) |
| Backend-Abhängigkeit | `starlette 0.38.6` (über FastAPI 0.115.0): Speicher-/DoS-Lücken beim Verarbeiten von Formular-Uploads | FastAPI **0.116.2**, Starlette **≥ 0.47.2** (installiert 0.48.0) |
| Backend-Abhängigkeit | `python-multipart 0.0.12`: mehrere DoS-Lücken | **0.0.34**; Import auf `python_multipart` umgestellt |
| Frontend-Abhängigkeit | `axios` (über `follow-redirects`/`form-data`): Weitergabe von Zugangsdaten bei Weiterleitungen, CRLF-Injection | `axios` **1.21.1** |
| Frontend-Abhängigkeit | `i18next < 26.3.4`: DoS | **26.7.x** |
| Frontend-Abhängigkeit | `react-router 6.30.3` / `@remix-run/router 1.23.2`: Open Redirect | `react-router-dom` **6.30.6** / `@remix-run/router` **1.23.4** |
| Datenschutz / Offline | Schriftarten wurden von Google Fonts und einem CDN nachgeladen (IP-Übertragung an Dritte, DSGVO-relevant; im LAN ohne Internet nicht verfügbar) | Externe Importe entfernt, System-Schriften |
| Lieferkette | Backend-Image installierte Python-Pakete standardmäßig über einen chinesischen PyPI-Spiegel | Standard auf `https://pypi.org/simple` |
| Deployment | Entwicklungs-Compose veröffentlicht Datenbank, Redis, Neo4j und Backend mit Standardpasswörtern auf allen Netzwerkschnittstellen | Neues `docker-compose.pi.yml`: nur Web-Port nach außen, DB/Redis nur intern, Pflicht-Passwörter aus `.env`, Redis mit Passwort |
| Deployment | Backend-Container lief als `root` | Im Pi-Setup als unprivilegierter Benutzer (UID 10001) |
| Deployment | API-Dokumentation (`/docs`, `/openapi.json`) öffentlich erreichbar | Im Pi-Setup gesperrt |
| Deployment | Keine Content-Security-Policy; Anmelde-Token liegt im `localStorage` (bei XSS auslesbar) | Strikte CSP (nur eigene Quellen) und weitere Sicherheits-Header im Pi-Setup; HTTPS-Variante mit HSTS |

## Positiv aufgefallen (bereits vorhanden)

- `SECRET_KEY` mit Platzhalterwert wird beim Start abgelehnt.
- Passwortrichtlinie (Länge, Zeichenklassen), Administrator nur per privatem CLI-Befehl.
- Begrenzung von Anmeldeversuchen.
- Werks-/Mandantentrennung auf Zeilenebene (`check_factory_access`), umfangreiche Tests dazu.
- Excel-Import mit Schutz gegen Zip-Bomben, XML-Entitäten und übergroße Dateien.
- Dynamisches SQL verwendet nur feste Fragmente und gebundene Parameter; kein `eval`, kein `dangerouslySetInnerHTML`.
- Refresh-Tokens mit Sitzungsbindung und Widerruf.

## Offen / Empfehlungen

| Priorität | Punkt | Empfehlung |
|---|---|---|
| Hoch | Demodaten (`python -m app.seed`) legen Konten mit öffentlich bekannten Passwörtern an | Im Produktivbetrieb nicht ausführen bzw. Konten deaktivieren |
| Mittel | Anmelde-Token im `localStorage` statt `HttpOnly`-Cookie | Mittelfristig auf Cookie-basierte Sitzung umstellen; bis dahin CSP beibehalten |
| Mittel | Starlette 0.48 enthält noch Lücken, die erst in Starlette 1.x behoben sind (Host-/Pfad-Rekonstruktion von `request.url`, Grenzen bei URL-encoded Formularen) | Upgrade auf aktuelle FastAPI/Starlette 1.x in einem eigenen Schritt (größere Versionssprünge, vollständiger Testlauf nötig). Im Pi-Setup mindern Caddy als Reverse-Proxy und das Upload-Limit das Risiko |
| Niedrig | `react-router` v6: zwei mittlere Hinweise (Open Redirect über Backslash bei nicht vertrauenswürdigen Zielen, SSR-Hydration – SSR wird nicht genutzt) | Upgrade auf React Router v7 |
| Niedrig | HTTP ohne TLS im Standard-Pi-Setup | `CADDYFILE=./deploy/pi/Caddyfile.https` verwenden |
| Hinweis | Entwicklungs-Compose (`docker-compose.yml`) | Nur lokal zur Entwicklung verwenden |

## Nachprüfung (Dezember 2026)

Unabhängige zweite Prüfung mit Fokus auf den Pi-Betrieb im LAN. Geprüft:
Authentifizierung/Berechtigungen aller API-Routen (automatischer Abgleich der
Abhängigkeiten jeder Route), JWT/Refresh-Tokens, Passwort-Hashing und
Anmeldebegrenzung, Datei-Importe, SSRF in Konnektoren, dynamisches SQL, XSS im
Frontend, CORS/CSP/Header, Standardwerte und Geheimnisse, i18n-Middleware,
Abhängigkeiten (`pip-audit`, `npm audit`) und das Pi-Compose.

### Behoben

| Schwere | Befund | Maßnahme |
|---|---|---|
| Kritisch | `POST /api/spc/spc-data-ingestion` war nur durch den im Quelltext fest hinterlegten Schlüssel `spc-ingestion-key` geschützt: jeder im LAN konnte Messwerte in beliebige Prüfmerkmale (werksübergreifend) schreiben | Schlüssel aus `SPC_INGESTION_API_KEY` (leer = Schnittstelle abgeschaltet, Standard), Vergleich in konstanter Zeit (`backend/app/api/spc.py`, `backend/app/config.py`) |
| Hoch | Platzhalter `BITTE_AENDERN_…` aus `.env.pi.example` wurde als `SECRET_KEY` akzeptiert: wer die Vorlage nicht anpasst, signiert Tokens mit einem öffentlich bekannten Schlüssel (Token-Fälschung, Admin-Zugriff) | Start mit diesem Platzhalter wird abgelehnt (`backend/app/config.py`) |
| Mittel | i18n-Middleware: Musterabgleich jedes Textwerts einer JSON-Antwort mit Katalogmustern (`(.+?)`) hat bei langen, gezielt gebauten Benutzertexten quadratische Laufzeit (ca. 1,5 s CPU je 100 000 Zeichen und Wert, auf dem Pi mehr) – DoS durch gespeicherte Daten | Musterabgleich nur für Texte bis 1000 Zeichen; exakte Treffer unverändert (`backend/app/i18n/__init__.py`) |
| Mittel | Gespeicherte URLs (8D-D3-Nachweise, PPAP-Dateien) wurden ungeprüft als `href` gesetzt; `javascript:`-Links hätten beim Klick Skript im Kontext der Anwendung ausgeführt (Token im `localStorage`). Im Pi-Setup durch die CSP gemindert, im Entwicklungs-Setup nicht | Nur `http(s)`- und relative URLs werden verlinkt (`frontend/src/utils/safeUrl.ts`) |
| Niedrig | Passwörter über 72 Byte führten bei der Anmeldung zu HTTP 500 (bcrypt-Ausnahme) | `verify_password` lehnt sie ab; Passwortrichtlinie begrenzt auf 72 Byte |
| Niedrig | Benutzer-Enumeration über Antwortzeit: bei unbekanntem Benutzernamen wurde kein bcrypt-Vergleich ausgeführt | Vergleich gegen einen Dummy-Hash (`backend/app/core/security.py`, auch Plattform-Login) |
| Niedrig | Pi-Compose ohne Ressourcen- und Rechtebegrenzung | Alle Dienste: `no-new-privileges`, `pids_limit`, `mem_limit`; Backend zusätzlich `cap_drop: ALL`, schreibgeschütztes Dateisystem mit `tmpfs` für `/tmp` |

Regressionstests: `backend/tests/test_security_hardening.py`,
`frontend/src/utils/safeUrl.test.ts`.

### Geprüft ohne Befund

- Alle Routen außer Login/Refresh/Logout, Health, Import-Vorlagen und den per
  API-Schlüssel geschützten Ingest-Schnittstellen verlangen ein gültiges Token
  bzw. eine Berechtigung; Benutzerverwaltung nur mit `user_mgmt`-Admin-Recht.
- JWT: PyJWT mit fest vorgegebenem Algorithmus (`algorithms=[HS256]`, kein
  `none`), Typprüfung `access`/`refresh`, Refresh-Rotation mit Widerruf.
- Dynamisches SQL (`text(f"…")`) setzt nur feste Fragmente bzw. Platzhalter ein.
- Uploads nur als Excel-Import (Größen- und Zip-Bomben-Schutz vorhanden);
  Agenten-Anhänge sind standardmäßig deaktiviert.
- Caddy überschreibt `X-Forwarded-For` (vertraut keinen Clients), daher ist die
  IP-basierte Anmeldebegrenzung hinter dem Proxy nicht per Header umgehbar.

### Weiterhin offen

| Priorität | Punkt | Empfehlung |
|---|---|---|
| Mittel | `starlette 0.48.0`: `pip-audit` meldet 12 Einträge (u. a. PYSEC-2026-1942, behoben ab 0.49.1); FastAPI 0.116.2 erlaubt nur `< 0.49` | FastAPI/Starlette-Upgrade als eigener Schritt mit vollem Testlauf |
| Mittel | Ziel-URLs für MES-/LLM-/Embedding-Konnektoren dürfen auf interne Adressen zeigen (im LAN gewollt); wer Admin- bzw. MES-Freigaberechte hat, kann so Anfragen ins interne Netz auslösen | Diese Rechte restriktiv vergeben; ERP ist per `ERP_ALLOWED_ORIGINS` eingeschränkt |
| Mittel | Anmeldebegrenzung nur im Arbeitsspeicher und pro IP (keine Kontosperre); bei Neustart zurückgesetzt | Für den Einzelprozess auf dem Pi ausreichend; bei mehreren Workern Redis nutzen |
| Niedrig | Platzhalter-Passwörter für PostgreSQL/Redis werden nicht erzwungen | Werte in `.env` setzen (beide Dienste sind nur intern erreichbar) |
| Niedrig | Schreibgeschütztes Backend-Dateisystem wurde nicht im echten Container getestet (Image-Bau in der Prüfumgebung ohne Paketquelle nicht möglich) | Nach dem ersten Start `docker compose logs backend` prüfen; Agenten-Anhänge benötigen bei Aktivierung ein beschreibbares Volume |
| Niedrig | `react-router` v6 (2 mittlere Hinweise, s. oben) | unverändert |

Auch nach dieser Prüfung gilt: Sie reduziert bekannte Risiken, garantiert aber
keine vollständige Sicherheit. Regelmäßig `pip-audit`/`npm audit` ausführen,
Updates einspielen und den Pi nicht direkt ins Internet stellen.

## Prüfwerkzeuge

- `pip-audit -r backend/requirements.txt`
- `npm audit --omit=dev` (im Verzeichnis `frontend`)
