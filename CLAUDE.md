# CHRONOS – Projektkontext

**C**ontinuous **H**istorical **R**ecord **O**f **N**ational **O**pen-data **S**napshots:
tägliches, diffbares Git-Archiv der **Metadaten** (nicht der Nutzdaten) von data.gv.at,
plus statisches Dashboard zur Entwicklung der Datenbestände. Läuft vollständig auf GitHub
(Actions + Pages), kein eigener Server.

- Repo: `reicharm/chronos-gv-at`
- Dashboard: https://reicharm.github.io/chronos-gv-at/ (Infoseite: `about.html`)
- Doku, UI und Commit-Messages auf Deutsch.
- Der Maintainer arbeitet lokal mit Windows/PowerShell: Shell-Beispiele in PowerShell-Syntax.
  Die Workflows laufen auf `ubuntu-latest` (bash).
- Dateien als UTF-8 ohne BOM mit LF-Zeilenenden.

## Vorsicht beim Arbeiten im Repo

- `datasets/` enthält rund 77.500 JSON-Dateien (Stand 12/2026). Suchen auf einzelne Kataloge
  oder die Dateien im Root eingrenzen.
- `datasets/`, `applications/` und `stats/` werden vom Workflow gepflegt, nicht von Hand ändern.
- Der Workflow committet täglich auf `main`. Vor dem Pushen den Remote-Stand holen.

## Aufbau

```
.github/workflows/daily-archive.yml   Dump → Facetten → Anwendungen → Build → Commit → Tag → Pages
.github/workflows/pages.yml           nur Pages-Deploy (manuell oder Push auf docs/**, build_dashboard_data.py)
dump_data_gv_at_perfile.py            1 JSON je Datensatz: datasets/<katalog>/<id>.json
dump_data_gv_at_singlefile.py         ursprüngliches Skript (alles in eine Datei), nicht im Workflow
capture_facets.py                     alle Facetten → stats/facets/<YYYY-MM-DD>.json.gz
capture_applications.py               Anwendungen → applications/<id>.json, stats/applications/<YYYY-MM-DD>.json.gz
build_dashboard_data.py               stats/ → docs/data.json
docs/                                 index.html, about.html, Logo-Mark, Social-Bilder
docs/data.json                        nur gebaut und deployt, nicht committet (.gitignore)
facets.json                           Beispielantwort des Facetten-Endpunkts (08/2026)
```

## Datenquelle: Piveau Search API

Endpunkt: `https://www.data.gv.at/api/hub/search/search`

- Facetten: `?filters=dataset&limit=0` liefert `result.count` und alle Facetten mit Items
  `{id, title, count}`. Titel sind teils mehrsprachige Dicts (`de`, sonst `en`).
- Verhalten seit 12/2026 (laut Kommentaren im Dump-Skript):
  - Volle Dokumente kommen nur noch mit wenigen KB/s, ein Volllauf dauert Stunden.
  - Scroll verliert seit 18.12.2026 den Kontext beim ersten `/scroll`-Aufruf (500/404).
  - Offsets über 10.000 funktionieren mit `page`/`limit`.

## Entscheidungen, die bleiben sollen

**Dump**
- `DUMP_MODE`:
  - `delta` (Standard): schlanke Liste (`id`, `catalog.id`, `catalog_record.modified`), volle
    Dokumente nur für Neues und Geändertes. Über `DELTA_MAX_FETCH` (5000) Wechsel auf `paged`.
  - `paged`: Volllauf über sortierte Seiten (`sort=id+asc`).
  - `scroll`: nur Rückfallebene.
- Änderungen ohne neues `catalog_record.modified` erkennt `delta` nicht.
- JSON deterministisch (`sort_keys`, `indent=2`, Newline am Ende), geschrieben nur bei
  geändertem Inhalt. Das hält die Diffs klein.
- Verschwundene Datensätze werden gelöscht, aber nicht, wenn weniger als 50 % der erwarteten
  Menge ankam (`SWEEP_MIN_RATIO`). Bei `delta` und `paged` gibt es davor eine Gegenprobe
  gegen die ID-Liste.
- SSL und Proxy per Env: `REQUESTS_CA_BUNDLE`, `DUMP_INSECURE=1`, `DUMP_PROXY`.

**Anwendungen (`capture_applications.py`)**
- Abruf: `?filters=resource&resource=applications&sort=id+asc`, eine Seite mit 1000 reicht derzeit.
- Selbst auszählen: Die Facetten der API sind für Anwendungen bei 50 Einträgen gekappt.
- Kontaktdaten der Einreichenden (`contact_point`, `creator_user_id`) nie archivieren,
  E-Mail-Adressen in Texten werden ersetzt. Das Repo ist öffentlich, die Historie dauerhaft.
- Erst vollständig laden, dann schreiben. Unter 50 % des bisherigen Bestands: Abbruch.
- Typ, Thema und Stelle sind Mehrfachwerte, Summen darüber zählen Anwendungen mehrfach.
- Zeitreihe ab 2026-12-29. Dashboard-Serien: `app_total`, `app_type`, `app_theme`, `app_publisher`.

**Workflow `daily-archive.yml`**
- Cron `17 3 * * *` (UTC). Manueller Start mit Auswahl des Modus.
- Scheitert der Dump, werden halbfertige Änderungen in `datasets/` verworfen; Facetten, Commit
  und Pages laufen weiter, der Job endet trotzdem rot.
- Jeder Lauf committet (notfalls leer) und setzt den Tag `snapshot-YYYY-MM-DD` (mit `-f`).
- Commit-Message beginnt bewusst mit „data.gv.at snapshot“, nicht mit „CHRONOS“.
- Push abgelehnt: `git merge -X ours`, bis zu 5 Versuche. Nicht auf Rebase umstellen: Zwei
  Läufe am selben Tag ändern dieselben generierten Dateien, daran ist Rebase gescheitert.
- Warnung ab 4 GB Repo-Größe. Plan für später: jährlicher Rollover (siehe README).

**Dashboard**
- Neue Dimension: Facette in `DIMS` (`build_dashboard_data.py`) ergänzen und Button in
  `docs/index.html` anlegen. Wirkt rückwirkend, weil alle Facetten archiviert sind.
- `data.json`: `{generated, dates[], total[], <dim>: {id: [...]}, labels: {<dim>: {id: title}}}`,
  fehlende Werte sind `null`. Tage ohne Snapshot fehlen in `dates` ganz.
- Fehlt `data.json`, zeigt die Seite markierte Beispieldaten.
- Gestaltung: Paper `#ECEFEC`, Ink `#14201D`, Akzent `#0E7C6B`, Zahlen und Wortmarke in Monospace.
- Zugriffsstatistik über GoatCounter (Code `chronos-gv-at`, ohne Cookies). Das Snippet steht in
  beiden Seiten, der Hinweis dazu im Footer von `about.html`.
- `og:image` braucht eine absolute URL.

## Bekannte Lücken

Facetten-Snapshots fehlen für 2026-12-02, 2026-12-07, 2026-12-18 und 2026-12-19. Sie lassen
sich nicht nachträglich abrufen.

## Offen

- [ ] README: Hinweis auf GoatCounter ergänzen.
- [ ] Tagesdiffs auf Rauschfelder prüfen, ggf. `IGNORE_KEYS` füllen.
- [ ] Optional: `categories` und `format` als Dimensionen im Dashboard.
- [ ] Optional: Facetten-Sicherung in Release-Assets auslagern.
