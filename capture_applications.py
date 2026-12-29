#!/usr/bin/env python3
"""
Taeglicher Abzug der Anwendungen von data.gv.at (https://www.data.gv.at/applications).

Schreibt:
    applications/<id>.json                    eine Datei je Anwendung (diffbar)
    stats/applications/<YYYY-MM-DD>.json.gz   {date, count, dims:{<feld>:{wert:anzahl}}}

Quelle ist die Piveau Search API, Ressourcentyp "applications". Die Zaehlungen
entstehen aus den vollen Dokumenten, weil die Facetten der API hier nach 50
Eintraegen abschneiden.

Datenschutz: Kontaktangaben (Name, E-Mail) der Einreichenden werden NICHT
archiviert, E-Mail-Adressen in anderen Feldern werden ersetzt. Was einmal in der
Git-Historie steht, laesst sich praktisch nicht mehr loeschen.

Geschrieben wird erst, wenn alle Seiten vollstaendig geladen sind. Bricht der
Abruf ab, bleibt das Archiv unveraendert.

Nur Abhaengigkeit: requests
"""
import collections
import datetime as dt
import gzip
import json
import os
import re
import sys
import time

import requests

BASE      = "https://www.data.gv.at/api/hub/search/search"
PAGE_SIZE = 1000
OUT_DIR   = "applications"
STATS_DIR = os.path.join("stats", "applications")
MAX_RETRIES = 6
# Faellt der Bestand gegenueber dem Archiv unter diesen Anteil, gilt die Antwort
# als fehlerhaft: Abbruch statt Massenloeschung.
MIN_RATIO = 0.5

# Personenbezogen bzw. technisches Rauschen (z.B. aendert sich "catalog.issued"
# in allen Dokumenten gleichzeitig).
DROP_KEYS = ("contact_point", "creator_user_id", "catalog", "accessControlPermissions")
EMAIL = re.compile(r"(?:mailto:)?[\w.%+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")

# Zaehl-Dimension -> Feld im Dokument
DIMS = {"type": "application_type", "theme": "themes", "publisher": "publisher"}

# SSL/Proxy wie in den anderen Skripten
VERIFY_SSL = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True
if os.environ.get("DUMP_INSECURE") == "1":
    VERIFY_SSL = False
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
_p = os.environ.get("DUMP_PROXY")
PROXIES = {"http": _p, "https": _p} if _p else None


def fetch_page(page):
    # "sort" steht direkt in der URL, damit das "+" nicht kodiert wird
    url = (f"{BASE}?filters=resource&resource=applications&aggregation=false"
           f"&sort=id+asc&limit={PAGE_SIZE}&page={page}")
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.get(url, timeout=180, verify=VERIFY_SSL, proxies=PROXIES,
                             headers={"User-Agent": "chronos-applications/1.0"})
            r.raise_for_status()
            return r.json()["result"]
        except (requests.RequestException, ValueError, KeyError) as e:
            if attempt == MAX_RETRIES:
                raise
            wait = min(5 * 2 ** (attempt - 1), 120)
            print(f"  ! Fehler ({e}); Retry {attempt}/{MAX_RETRIES} in {wait}s",
                  file=sys.stderr)
            time.sleep(wait)


def fetch_all():
    docs, page = {}, 0
    while True:
        res = fetch_page(page)
        results = res.get("results", [])
        docs.update((d["id"], d) for d in results)
        if len(results) < PAGE_SIZE:
            break
        page += 1
    if len(docs) != res.get("count"):
        raise SystemExit(f"Unvollstaendig: {len(docs)} von {res.get('count')} Anwendungen.")
    return list(docs.values())


def scrub(value):
    """E-Mail-Adressen in allen Texten ersetzen."""
    if isinstance(value, str):
        return EMAIL.sub("[E-Mail entfernt]", value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


def clean(doc):
    return scrub({k: v for k, v in doc.items() if k not in DROP_KEYS})


def value_id(value):
    """ID eines Feldwerts; vereinzelt liefert die API Objekte ohne "id"."""
    if isinstance(value, dict):
        return value.get("id") or (value.get("resource") or "").rsplit("/", 1)[-1] or None
    return value


def build_snapshot(docs, date):
    dims = {}
    for dim, field in DIMS.items():
        counter = collections.Counter()
        for doc in docs:
            values = {value_id(v) for v in doc.get(field) or []}
            counter.update(values - {None})
        dims[dim] = dict(counter)
    return {"date": date, "count": len(docs), "dims": dims}


def save(docs, date):
    os.makedirs(OUT_DIR, exist_ok=True)
    existing = {f for f in os.listdir(OUT_DIR) if f.endswith(".json")}
    if len(docs) < len(existing) * MIN_RATIO:
        raise SystemExit(f"Nur {len(docs)} Anwendungen geliefert, {len(existing)} "
                         f"archiviert - Abbruch, nichts geaendert.")

    docs = [clean(d) for d in docs]
    stats = collections.Counter()
    current = set()
    for doc in docs:
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", doc["id"]) + ".json"
        current.add(name)
        path = os.path.join(OUT_DIR, name)
        new = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        old = None
        if name in existing:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        if new != old:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(new)
            stats["neu" if old is None else "geaendert"] += 1
    for name in existing - current:
        os.remove(os.path.join(OUT_DIR, name))
        stats["geloescht"] += 1

    os.makedirs(STATS_DIR, exist_ok=True)
    raw = json.dumps(build_snapshot(docs, date), ensure_ascii=False, sort_keys=True)
    with open(os.path.join(STATS_DIR, f"{date}.json.gz"), "wb") as f:
        f.write(gzip.compress(raw.encode("utf-8"), mtime=0))

    print(f"{date}: {len(docs)} Anwendungen (neu {stats['neu']}, "
          f"geaendert {stats['geaendert']}, geloescht {stats['geloescht']})", file=sys.stderr)


def main():
    save(fetch_all(), dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))


if __name__ == "__main__":
    main()
