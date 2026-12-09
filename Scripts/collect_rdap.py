#!/usr/bin/env python3
"""Stáhne RDAP záznamy pro registrovatelné domény z DB a uloží do rdap_lookups.

RDAP server podle IANA bootstrapu (https://data.iana.org/rdap/dns.json, stahuje se jednou
za běh, nejdelší shoda suffixu). TLD bez RDAP -> řádek s error, fallback rdap.org se nepoužívá.
Ukládá raw JSON (jsonb, i pro 404) + vyparsovaná pole (události, NS, status, registrar,
registrant, abuse e-mail). Zpracují se jen domény bez úspěšného záznamu (error IS NULL),
--refresh vynutí znovu. Síť ve vláknech, zápis do DB jen v hlavním vlákně.

pip install "psycopg[binary]" requests
python3 collect_rdap.py [--limit N] [--workers 8] [--refresh] [--domain example.com]
"""
import argparse, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import psycopg
import requests
from psycopg.types.json import Jsonb

from db import connect

BOOTSTRAP = "https://data.iana.org/rdap/dns.json"
TIMEOUT = (10, 30)
EVENTS = {"registration": "created_on", "last changed": "updated_on", "expiration": "expires_on"}


def load_bootstrap():
    """TLD (i víceúrovňový suffix) -> base URL s koncovým lomítkem; https má přednost."""
    r = requests.get(BOOTSTRAP, timeout=TIMEOUT)
    r.raise_for_status()
    data = r.json()
    out = {}
    for tlds, urls in data["services"]:
        url = next((u for u in urls if u.startswith("https://")), urls[0])
        for t in tlds:
            out[t.lower()] = url if url.endswith("/") else url + "/"
    return out


def base_url(bootstrap, domain):
    labels = domain.lower().split(".")
    for i in range(1, len(labels)):
        url = bootstrap.get(".".join(labels[i:]))
        if url:
            return url
    return None


def strip_nul(o):
    """Rekurzivně odstraní \x00 z řetězců (Postgres jsonb/text \u0000 odmítne)."""
    if isinstance(o, str):
        return o.replace("\x00", "")
    if isinstance(o, list):
        return [strip_nul(x) for x in o]
    if isinstance(o, dict):
        return {strip_nul(k): strip_nul(v) for k, v in o.items()}
    return o


def parse_date(value):
    try:
        d = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def vcard(entity, prop):
    """Vrátí (params, value) první vlastnosti `prop` z jCard, jinak (None, None)."""
    arr = entity.get("vcardArray")
    if not isinstance(arr, list) or len(arr) < 2:
        return None, None
    for item in arr[1]:
        if isinstance(item, list) and len(item) >= 4 and item[0] == prop:
            return item[1] or {}, item[3]
    return None, None


def vcard_text(entity, prop):
    _, v = vcard(entity, prop)
    if isinstance(v, list):
        v = " ".join(str(x) for x in v if x)
    return v or None


def vcard_country(entity):
    params, v = vcard(entity, "adr")
    if params and params.get("cc"):
        return params["cc"]
    if isinstance(v, list) and len(v) >= 7 and isinstance(v[6], str) and v[6]:
        return v[6]
    return None


def parse_rdap(j):
    out = {k: None for k in ["registrar", "registrar_iana_id", "created_on", "updated_on",
                             "expires_on", "name_servers", "statuses", "registrant_org",
                             "registrant_country", "abuse_email"]}
    for e in j.get("events") or []:
        col = EVENTS.get(e.get("eventAction"))
        if col and out[col] is None:
            out[col] = parse_date(e.get("eventDate"))
    ns = [n.get("ldhName", "").lower().rstrip(".") for n in j.get("nameservers") or []]
    out["name_servers"] = [n for n in ns if n] or None
    st = j.get("status") or []
    out["statuses"] = [str(s) for s in (st if isinstance(st, list) else [st])] or None
    for ent in j.get("entities") or []:
        roles = ent.get("roles") or []
        if "registrar" in roles and out["registrar"] is None:
            out["registrar"] = vcard_text(ent, "fn")
            out["registrar_iana_id"] = next(
                (p.get("identifier") for p in ent.get("publicIds") or []
                 if "iana" in (p.get("type") or "").lower()), None)
            for sub in ent.get("entities") or []:
                if "abuse" in (sub.get("roles") or []):
                    out["abuse_email"] = vcard_text(sub, "email")
                    break
        if "registrant" in roles and out["registrant_org"] is None:
            out["registrant_org"] = vcard_text(ent, "org") or vcard_text(ent, "fn")
            out["registrant_country"] = vcard_country(ent)
    return out


def lookup(bootstrap, rid, domain):
    """Síťová část (běží ve vlákně). Vrací dict pro INSERT."""
    row = {"registrable_id": rid, "url": None, "http_status": None, "raw": None, "error": None}
    row.update(parse_rdap({}))
    base = base_url(bootstrap, domain)
    if not base:
        row["error"] = "no rdap service for tld"
        return row
    row["url"] = f"{base}domain/{domain}"
    try:
        for attempt in range(3):
            r = requests.get(row["url"], headers={"Accept": "application/rdap+json"},
                             timeout=TIMEOUT)
            if r.status_code != 429 or attempt == 2:
                break
            time.sleep(2 * (attempt + 1))
        row["http_status"] = r.status_code
        try:
            j = strip_nul(r.json())
        except ValueError:
            j = None
        row["raw"] = Jsonb(j) if j is not None else None
        if r.status_code == 404:
            row["error"] = "not found"
        elif r.status_code != 200:
            row["error"] = f"http {r.status_code}"
        elif not isinstance(j, dict):
            row["error"] = "invalid json"
        else:
            row.update(parse_rdap(j))
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {e}"
    return row


def todo(conn, args):
    sql = "SELECT r.id, r.name FROM registrable_domains r"
    where, params = [], []
    if not args.refresh:
        where.append("NOT EXISTS (SELECT 1 FROM rdap_lookups t"
                     " WHERE t.registrable_id = r.id AND t.error IS NULL)")
    if args.domain:
        where.append("r.name = %s")
        params.append(args.domain)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY r.id"
    if args.limit:
        sql += " LIMIT %s"
        params.append(args.limit)
    return conn.execute(sql, params).fetchall()


COLUMNS = ["registrable_id", "url", "http_status", "raw", "error", "registrar",
           "registrar_iana_id", "created_on", "updated_on", "expires_on", "name_servers",
           "statuses", "registrant_org", "registrant_country", "abuse_email"]
INSERT = (f"INSERT INTO rdap_lookups ({', '.join(COLUMNS)}) "
          f"VALUES ({', '.join(['%s'] * len(COLUMNS))})")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--domain")
    args = ap.parse_args()

    conn = connect()
    work = todo(conn, args)
    print(f"{len(work)} domén ke zpracování", file=sys.stderr)
    if not work:
        print("hotovo: ok=0 err=0")
        return
    bootstrap = load_bootstrap()
    ok = err = 0
    with ThreadPoolExecutor(args.workers) as ex:
        futures = {ex.submit(lookup, bootstrap, rid, name): name for rid, name in work}
        for i, f in enumerate(as_completed(futures), 1):
            row = f.result()
            name = futures.pop(f)
            try:
                conn.execute(INSERT, [row[c] for c in COLUMNS])
                conn.commit()
            except psycopg.Error as e:
                conn.rollback()
                row["error"] = f"db: {e}"
                conn.execute("INSERT INTO rdap_lookups (registrable_id, url, http_status, error)"
                             " VALUES (%s, %s, %s, %s)",
                             (row["registrable_id"], row["url"], row["http_status"], row["error"]))
                conn.commit()
            ok += row["error"] is None
            err += row["error"] is not None
            print(f"[{i}/{len(work)}] {name} {row['http_status']} "
                  f"{row['error'] or 'ok'}", file=sys.stderr)
    print(f"hotovo: ok={ok} err={err}")


if __name__ == "__main__":
    main()
