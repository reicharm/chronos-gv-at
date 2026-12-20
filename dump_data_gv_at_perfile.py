#!/usr/bin/env python3
"""
Vollabzug der Piveau Search API von data.gv.at als *diffbare* Ablage:
eine JSON-Datei pro Datensatz, gruppiert in Unterordner je Katalog.

Layout:
    <OUT_DIR>/<katalog>/<dataset-id>.json
    <OUT_DIR>/_index.json          (optional: {katalog: anzahl}, sortiert)

Ziel ist eine Git-Historie, in der ein Tagescommit genau die geaenderten,
neuen und geloeschten Datensaetze zeigt - und dank Ordnerstruktur auch,
in welchem Katalog sich etwas bewegt hat.

Wichtig fuer saubere Diffs:
  * JSON wird deterministisch geschrieben (sort_keys + indent) -> Zeilendiffs
  * Dateien werden nur bei tatsaechlich geaendertem Inhalt neu geschrieben
  * verschwundene Datensaetze werden geloescht (mark & sweep), damit der
    Commit die Entfernung zeigt - mit Schutz gegen Massenloeschung bei
    abgebrochenem Lauf

Abruf (FETCH_MODE, Env DUMP_MODE):
  * "delta" (Standard): schlanke Liste aller Datensaetze (nur id, catalog.id,
    catalog_record.modified - wenige MB), Vergleich mit den lokalen Dateien,
    volle Dokumente nur fuer neue/geaenderte Datensaetze (je 1 Request per
    Offset, identisches Format wie im Volllauf). Hintergrund: seit 12/2026
    liefert die API volle Dokumente nur noch mit wenigen KB/s; ein Volllauf
    dauert Stunden. catalog_record.modified hat in der Historie jede inhaltliche
    Aenderung angezeigt. Bei sehr vielen Aenderungen (> DELTA_MAX_FETCH, z.B.
    leeres Archiv) automatisch Volllauf "paged".
  * "paged": Volllauf ueber zustandslose Seiten mit stabiler Sortierung (sort=id+asc,
    page/limit, ohne Aggregation). Jede Seite ist einzeln wiederholbar; ein
    Fehler kostet nur diese Seite, nicht den ganzen Lauf. (Seit 12/2026 liefert
    data.gv.at auch Offsets > 10.000 korrekt.)
  * "scroll": Elasticsearch-Scroll wie bisher. Seit 18.12.2026 verliert die API
    den Scroll-Kontext bereits beim ersten /scroll-Aufruf (500/404) - daher nur
    noch als Rueckfallebene.

Nur Abhaengigkeit: requests  ->  pip install requests
"""

import hashlib
import json
import os
import re
import sys
import time
import requests

# ---------------------------------------------------------------------------
# Konfiguration (Fetch)
# ---------------------------------------------------------------------------
BASE        = "https://www.data.gv.at/api/hub/search"
SEARCH_PATH = "/search"
SCROLL_PATH = "/scroll"
FILTER_PARAM = "filters"      # aktuelle Piveau-Versionen: "filters"; aeltere ggf. "filter"
FILTER_VALUE = "dataset"
FETCH_MODE   = os.environ.get("DUMP_MODE", "delta")   # "delta" | "paged" | "scroll"
DELTA_MAX_FETCH = int(os.environ.get("DUMP_DELTA_MAX", "5000"))  # darueber -> Volllauf
CHANGE_KEY   = ("catalog_record", "modified")   # Aenderungsindikator fuer "delta"
PAGE_SIZE    = int(os.environ.get("DUMP_PAGE_SIZE", "250"))  # 1..1000; klein = robuster
SORT         = "id+asc"       # stabile Reihenfolge fuer "paged"
INCLUDES     = ""             # nur bestimmte Felder holen -> kleinere Files; leer = voll

DELAY        = 0.2
TIMEOUT      = 120
MAX_RETRIES  = 6
HEADERS      = {"User-Agent": "data-gv-at-dump/1.0 (+kontakt)"}

# SSL: True | "/pfad/ca.pem" | False   (Env: REQUESTS_CA_BUNDLE, DUMP_INSECURE=1)
VERIFY_SSL = True
# Proxy: None | "http://proxy:3128" | {"http": ..., "https": ...}  (Env: DUMP_PROXY)
PROXY = None

# ---------------------------------------------------------------------------
# Konfiguration (Ablage / Diff)
# ---------------------------------------------------------------------------
OUT_DIR            = "datasets"
GROUP_BY_CATALOGUE = True
# In dieser Reihenfolge wird der Katalog-Schluessel im Dokument gesucht.
# Wert kann ein String oder ein Objekt mit "id" sein. Nach dem 1. Lauf die
# erzeugten Ordnernamen pruefen und hier ggf. auf den echten Schluessel fixieren.
CATALOGUE_KEYS = ["catalog", "catalogue", "is_part_of"]
UNKNOWN_CATALOGUE = "_unknown"

# Volatile Top-Level-Felder, die jeden Harvest wechseln und Diffs verrauschen
# wuerden, hier vor dem Schreiben entfernen. Z.B. ["count"]. Leer = nichts entfernen.
IGNORE_KEYS = []

WRITE_INDEX     = True        # _index.json mit {katalog: anzahl}
SWEEP_DELETES   = True        # verschwundene Datensaetze loeschen
SWEEP_MIN_RATIO = 0.5         # Loesch-Kehrung nur, wenn >= 50% der erwarteten Menge
                              # geschrieben wurde (Schutz vor Massenloeschung)

# ---------------------------------------------------------------------------
# SSL / Proxy Setup (identisch zum Single-File-Skript)
# ---------------------------------------------------------------------------
_ca_env = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")
if _ca_env:
    VERIFY_SSL = _ca_env
if os.environ.get("DUMP_INSECURE") == "1":
    VERIFY_SSL = False
if VERIFY_SSL is False:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    print("  ! WARNUNG: SSL-Verifizierung ist deaktiviert (verify=False).",
          file=sys.stderr)

_proxy_env = os.environ.get("DUMP_PROXY")
if _proxy_env:
    PROXY = _proxy_env
PROXIES = {"http": PROXY, "https": PROXY} if isinstance(PROXY, str) else PROXY
if PROXIES:
    print(f"  i Nutze Proxy: {PROXIES}", file=sys.stderr)

# ---------------------------------------------------------------------------

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(value, maxlen=180):
    """Dateisystem-sicherer, deterministischer Name. Bei Kuerzung Hash-Suffix,
    damit unterschiedliche lange IDs nicht kollidieren."""
    raw = str(value)
    name = _SAFE.sub("_", raw).strip("._") or "_"
    if len(name) > maxlen:
        h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
        name = name[: maxlen - 11].rstrip("._") + "-" + h
    return name


def catalogue_of(doc):
    """Katalog-Slug aus dem Dokument extrahieren (defensiv ueber mehrere Keys)."""
    if not GROUP_BY_CATALOGUE:
        return ""
    for key in CATALOGUE_KEYS:
        val = doc.get(key)
        if isinstance(val, dict):
            val = val.get("id") or val.get("originalId")
        if isinstance(val, list) and val:
            val = val[0].get("id") if isinstance(val[0], dict) else val[0]
        if val:
            return safe_name(val)
    return UNKNOWN_CATALOGUE


SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def get_json(url, params=None, retries=MAX_RETRIES):
    for attempt in range(1, retries + 1):
        try:
            r = SESSION.get(url, params=params, timeout=TIMEOUT,
                            verify=VERIFY_SSL, proxies=PROXIES)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            if attempt == retries:
                raise
            wait = min(5 * 2 ** (attempt - 1), 120)
            print(f"  ! Fehler ({e}); Retry {attempt}/{MAX_RETRIES} in {wait}s",
                  file=sys.stderr)
            time.sleep(wait)


def serialize(doc):
    """Deterministische JSON-Repraesentation fuer stabile Zeilendiffs."""
    if IGNORE_KEYS:
        doc = {k: v for k, v in doc.items() if k not in IGNORE_KEYS}
    return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _base_params():
    params = {FILTER_PARAM: FILTER_VALUE, "aggregation": "false"}
    if INCLUDES:
        params["includes"] = INCLUDES
    return params


def iter_paged():
    """Alle Datensaetze ueber sortierte, zustandslose Seiten (yield total/doc).

    Aendert sich der Bestand waehrend des Laufs, verschieben sich Seiten um
    einzelne Eintraege: Duplikate werden in main() ignoriert, ein evtl.
    uebersprungener Datensatz wird vor dem Loeschen per ID-Liste geschuetzt."""
    params = {**_base_params(), "limit": PAGE_SIZE, "sort": SORT}
    print(f"Starte seitenweisen Abruf gegen {BASE}{SEARCH_PATH} "
          f"(limit={PAGE_SIZE}, sort={SORT}) ...", file=sys.stderr)
    page = 0
    data = get_json(BASE + SEARCH_PATH, {**params, "page": page})["result"]
    total = data.get("count")
    print(f"Gesamt laut Index: {total} Datensaetze", file=sys.stderr)
    yield total, None

    results = data.get("results", [])
    while results:
        for doc in results:
            yield None, doc
        if len(results) < PAGE_SIZE:
            break
        page += 1
        if total and page * PAGE_SIZE > total + 10 * PAGE_SIZE:
            print("  ! Mehr Seiten als erwartet - Abbruch der Schleife.", file=sys.stderr)
            break
        time.sleep(DELAY)
        results = get_json(BASE + SEARCH_PATH, {**params, "page": page})["result"].get("results", [])


def list_all_ids():
    """Schlanke ID-Liste aller Datensaetze (nur Feld 'id'), fuer die Loesch-Pruefung."""
    params = {FILTER_PARAM: FILTER_VALUE, "aggregation": "false",
              "includes": "id", "limit": 1000, "sort": SORT}
    ids, page = set(), 0
    while True:
        res = get_json(BASE + SEARCH_PATH, {**params, "page": page})["result"].get("results", [])
        ids.update(d.get("id") for d in res if d.get("id"))
        if len(res) < 1000:
            return ids
        page += 1
        time.sleep(DELAY)


def list_light():
    """Schlanke, sortierte Liste aller Datensaetze -> (total, [light_doc, ...]).
    Position in der Liste = Offset fuer den Einzelabruf."""
    params = {FILTER_PARAM: FILTER_VALUE, "aggregation": "false", "sort": SORT,
              "includes": "id,catalog.id," + ".".join(CHANGE_KEY), "limit": 1000}
    print(f"Lade schlanke Datensatzliste von {BASE}{SEARCH_PATH} ...", file=sys.stderr)
    docs, page, total = [], 0, None
    while True:
        data = get_json(BASE + SEARCH_PATH, {**params, "page": page})["result"]
        total = data.get("count", total)
        res = data.get("results", [])
        docs.extend(res)
        if len(res) < 1000:
            break
        page += 1
        if page % 20 == 0:
            print(f"  {len(docs)} gelistet ...", file=sys.stderr)
        time.sleep(DELAY)
    print(f"Gesamt laut Index: {total}, gelistet: {len(docs)}", file=sys.stderr)
    return total, docs


def change_marker(doc):
    val = doc
    for k in CHANGE_KEY:
        val = val.get(k) if isinstance(val, dict) else None
    return val


def fetch_at(pos, ds_id):
    """Volles Dokument per Offset holen (gleiches Format wie im Volllauf).
    Hat sich die Liste seit dem Listing verschoben, Umgebung absuchen."""
    params = {FILTER_PARAM: FILTER_VALUE, "aggregation": "false", "sort": SORT}
    res = get_json(BASE + SEARCH_PATH, {**params, "limit": 1, "page": pos})["result"].get("results", [])
    if res and res[0].get("id") == ds_id:
        return res[0]
    w = 25
    for p in (pos // w, pos // w - 1, pos // w + 1):
        if p < 0:
            continue
        res = get_json(BASE + SEARCH_PATH, {**params, "limit": w, "page": p})["result"].get("results", [])
        for doc in res:
            if doc.get("id") == ds_id:
                return doc
    return None


def iter_all_datasets_mode(mode):
    if mode == "scroll":
        yield from iter_scroll()
    else:
        yield from iter_paged()


def iter_scroll():
    """Alle Datensaetze via Scroll durchlaufen (yield doc)."""
    params = {**_base_params(), "scroll": "true", "limit": PAGE_SIZE}

    print(f"Starte Scroll gegen {BASE}{SEARCH_PATH} ...", file=sys.stderr)
    data = get_json(BASE + SEARCH_PATH, params)["result"]
    total = data.get("count")
    scroll_id = data.get("scrollId")
    page = data.get("results", [])
    if scroll_id is None:
        sys.exit("Kein scrollId in der Antwort - Instanz ohne Scroll-Support? "
                 "Dann searchAfter-Variante nutzen.")
    print(f"Gesamt laut Index: {total} Datensaetze", file=sys.stderr)
    yield total, None  # erste Ausgabe: nur die Gesamtzahl signalisieren

    while page:
        for doc in page:
            yield None, doc
        time.sleep(DELAY)
        data = get_json(BASE + SCROLL_PATH, {"scrollId": scroll_id})["result"]
        scroll_id = data.get("scrollId", scroll_id)
        page = data.get("results", [])


def rel_path(doc):
    cat = catalogue_of(doc)
    rel = os.path.join(cat, safe_name(doc["id"]) + ".json") if cat \
        else safe_name(doc["id"]) + ".json"
    return cat, rel


def write_doc(doc, rel):
    """Schreibt nur bei geaendertem Inhalt. -> 'added' | 'changed' | 'unchanged'"""
    path = os.path.join(OUT_DIR, rel)
    new_content = serialize(doc)
    old_content = None
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            old_content = f.read()
    if old_content == new_content:
        return "unchanged"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_content)
    return "added" if old_content is None else "changed"


def scan_local():
    """rel -> Aenderungsmarker aller lokal archivierten Datensaetze."""
    local = {}
    for root, _dirs, files in os.walk(OUT_DIR):
        for fn in files:
            if not fn.endswith(".json") or fn == "_index.json":
                continue
            path = os.path.join(root, fn)
            try:
                with open(path, encoding="utf-8") as f:
                    local[os.path.relpath(path, OUT_DIR)] = change_marker(json.load(f))
            except (OSError, ValueError):
                local[os.path.relpath(path, OUT_DIR)] = None
    return local


def main():
    os.makedirs(OUT_DIR, exist_ok=True)

    written_rel = {}             # relativer Pfad -> id (von diesem Lauf erzeugt/bestaetigt)
    per_cat = {}                 # katalog -> anzahl
    total_expected = None
    stats = {"added": 0, "changed": 0, "unchanged": 0}
    duplicates = failed = 0

    def register(doc):
        """Pfad bestimmen und fuer Index/Sweep vormerken; None = ueberspringen."""
        nonlocal duplicates
        ds_id = doc.get("id")
        if not ds_id:
            print("  ! Dokument ohne id uebersprungen", file=sys.stderr)
            return None
        cat, rel = rel_path(doc)
        if rel in written_rel:
            if written_rel[rel] == ds_id:
                duplicates += 1      # Seitenverschiebung - harmlos
            else:
                print(f"  ! Namenskollision fuer '{ds_id}' -> '{rel}' (uebersprungen)",
                      file=sys.stderr)
            return None
        written_rel[rel] = ds_id
        per_cat[cat or "."] = per_cat.get(cat or ".", 0) + 1
        return rel

    mode = FETCH_MODE
    if mode == "delta":
        total_expected, light = list_light()
        local = scan_local()
        todo = []                # (pos, id, rel)
        for pos, ld in enumerate(light):
            rel = register(ld)
            if rel is None:
                continue
            if rel not in local or local[rel] != change_marker(ld) or local[rel] is None:
                todo.append((pos, ld["id"], rel))
            else:
                stats["unchanged"] += 1
        print(f"  {len(todo)} neue/geaenderte Datensaetze zu laden "
              f"({len(local)} lokal vorhanden).", file=sys.stderr)
        if len(todo) > DELTA_MAX_FETCH:
            print(f"  i Mehr als {DELTA_MAX_FETCH} Aenderungen - wechsle auf Volllauf.",
                  file=sys.stderr)
            mode = "paged"
            written_rel.clear(); per_cat.clear()
            stats = {"added": 0, "changed": 0, "unchanged": 0}
            duplicates = 0
        else:
            for i, (pos, ds_id, rel) in enumerate(todo, 1):
                doc = fetch_at(pos, ds_id)
                if doc is None:
                    # nicht gefunden (z.B. inzwischen geloescht/verschoben): alte
                    # Datei bleibt bis zum naechsten Lauf stehen
                    failed += 1
                    print(f"  ! '{ds_id}' nicht abrufbar - bleibt unveraendert.",
                          file=sys.stderr)
                    continue
                stats[write_doc(doc, rel)] += 1
                if i % 100 == 0:
                    print(f"  {i}/{len(todo)} geladen ...", file=sys.stderr)
                time.sleep(DELAY)

    if mode != "delta":
        for total, doc in iter_all_datasets_mode(mode):
            if doc is None:      # erstes Yield mit der Gesamtzahl
                total_expected = total
                continue
            rel = register(doc)
            if rel is None:
                continue
            stats[write_doc(doc, rel)] += 1
            n = sum(stats.values())
            if n % 5000 == 0:
                print(f"  {n} verarbeitet ...", file=sys.stderr)

    added, changed, unchanged = stats["added"], stats["changed"], stats["unchanged"]

    total_written = len(written_rel)

    # --- Lösch-Kehrung: bestehende Files, die dieser Lauf NICHT bestaetigt hat ---
    deleted = 0
    safe_to_sweep = True
    if SWEEP_DELETES:
        if total_expected and total_written < total_expected * SWEEP_MIN_RATIO:
            safe_to_sweep = False
            print(f"  ! Nur {total_written}/{total_expected} geschrieben "
                  f"(< {SWEEP_MIN_RATIO:.0%}). Loesch-Kehrung wird UEBERSPRUNGEN.",
                  file=sys.stderr)
        else:
            candidates = []
            for root, _dirs, files in os.walk(OUT_DIR):
                for fn in files:
                    if not fn.endswith(".json") or fn == "_index.json":
                        continue
                    rel = os.path.relpath(os.path.join(root, fn), OUT_DIR)
                    if rel not in written_rel:
                        candidates.append(os.path.join(root, fn))
            # Gegenprobe: im Bestand noch vorhandene IDs nicht loeschen (Schutz
            # gegen durch Seitenverschiebung uebersprungene Datensaetze).
            live_ids = set()
            if candidates and mode != "scroll":
                try:
                    live_ids = list_all_ids()
                except requests.RequestException as e:
                    print(f"  ! ID-Liste fehlgeschlagen ({e}); Loesch-Kehrung "
                          f"wird UEBERSPRUNGEN.", file=sys.stderr)
                    candidates = []
            kept = 0
            for path in candidates:
                try:
                    with open(path, encoding="utf-8") as f:
                        cid = json.load(f).get("id")
                except (OSError, ValueError):
                    cid = None
                if cid and cid in live_ids:
                    kept += 1
                    continue
                os.remove(path)
                deleted += 1
            if kept:
                print(f"  i {kept} nicht abgerufene, aber noch gelistete Datensaetze "
                      f"behalten.", file=sys.stderr)
            # leere Katalog-Ordner entfernen
            for root, dirs, files in os.walk(OUT_DIR, topdown=False):
                if root == OUT_DIR:
                    continue
                if not os.listdir(root):
                    os.rmdir(root)

    # --- optionaler Index ---
    if WRITE_INDEX:
        index = {k: per_cat[k] for k in sorted(per_cat)}
        with open(os.path.join(OUT_DIR, "_index.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    print(f"\nFertig. {total_written} Datensaetze in {len(per_cat)} Katalog(en).",
          file=sys.stderr)
    print(f"  neu: {added}   geaendert: {changed}   unveraendert: {unchanged}   "
          f"geloescht: {deleted if safe_to_sweep else 'uebersprungen'}   "
          f"duplikate: {duplicates}   nicht abrufbar: {failed}   (Modus: {mode})",
          file=sys.stderr)


if __name__ == "__main__":
    main()