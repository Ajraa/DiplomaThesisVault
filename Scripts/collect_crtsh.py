#!/usr/bin/env python3
"""Stáhne certifikáty k registrovatelným doménám z veřejné Postgres DB crt.sh
(guest@crt.sh/certwatch) a uloží do crtsh_queries + crtsh_certs.

Jeden SQL dotaz na doménu pokryje apex i subdomény (full-text index identities() + filtr
jmen = <d> nebo *.<d>); entry_timestamp (z ct_log_entry) se dotahuje zvlášť po dávkách,
v hlavním dotazu by překročil statement timeout. Server-side timeout (obří výsledky)
-> řádek s error bez retry; spadlé spojení -> reconnect, max 3 opakování (5/10/20 s).
Zpracují se jen domény bez úspěšného záznamu (error IS NULL), --refresh vynutí znovu.

SKIP: cloud/wildcard platformy (statisíce certů, timeout) se vynechají a do DB se nezapisují;
--domain X je zpracuje vždy. Seznam uprav dle potřeby (konstanta SKIP níže).

Síť ve vláknech, každé vlákno má vlastní spojení na crt.sh; default --workers 4
(crt.sh limituje souběžná spojení guest per IP, nepřekračovat ~5). Zápis do lokální DB
jen v hlavním vlákně. Připojení na crt.sh lze přepsat env CRTSH_DSN.

pip install "psycopg[binary]"
python3 collect_crtsh.py [--limit N] [--workers 4] [--refresh] [--domain example.com]
"""
import argparse, os, sys, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timezone

import psycopg

from db import connect

CRTSH_DSN = os.environ.get("CRTSH_DSN", "host=crt.sh port=5432 dbname=certwatch user=guest")
RETRIES = 3
# Každý round-trip na crt.sh stojí ~15-25 s režie (fronta guest spojení), samotné dohledání
# 5000 id ~10 s -> větší dávky = výrazně méně round-tripů, stále hluboko pod statement timeout 1 min.
ENTRY_BATCH = 2000

# Platformy s obřím počtem certů (uprav dle potřeby): přeskočí se name == s i *.s
SKIP = ("amazonaws.com", "amazonaws.com.cn", "amazonaws.eu", "on.aws", "azure-api.net",
        "int-azure-api.net", "stratoserver.net", "nip.io", "traefik.me")

# Pozn.: dotaz z crt.sh webu (view certificate_and_identities + GROUP BY certificate)
# padal na statement timeout i pro malé domény; tahle varianta čte certificate přímo.
CERTS_SQL = """
SELECT c.id, c.issuer_ca_id, n.name_values,
       x509_commonName(c.certificate),
       x509_notBefore(c.certificate),
       x509_notAfter(c.certificate),
       encode(x509_serialNumber(c.certificate), 'hex'),
       (SELECT ca.name FROM ca WHERE ca.id = c.issuer_ca_id)
FROM certificate c
CROSS JOIN LATERAL (
    SELECT array_agg(DISTINCT lower(v)) AS name_values
    FROM (SELECT encode(a.raw_value, 'escape') AS v
          FROM x509_altnames_raw(c.certificate) a WHERE a.type_num = 2  -- dNSName
          UNION SELECT x509_commonName(c.certificate)) s
    WHERE lower(v) = %(d)s OR lower(v) LIKE %(like)s) n
WHERE plainto_tsquery('certwatch', %(d)s) @@ identities(c.certificate)
  AND n.name_values IS NOT NULL
"""
ENTRY_SQL = ("SELECT certificate_id, min(entry_timestamp) FROM ct_log_entry"
             " WHERE certificate_id = ANY(%s) GROUP BY certificate_id")

_local = threading.local()


def crtsh_conn():
    """Spojení na crt.sh pro aktuální vlákno (hot standby -> autocommit; za poolerem
    nefungují server-side prepared statements -> prepare_threshold=None)."""
    conn = getattr(_local, "conn", None)
    if conn is None or conn.closed:
        # keepalives: bez nich tiše spadlé spojení blokuje recv navždy (connect_timeout
        # pokrývá jen navázání) -> OperationalError -> reconnect/retry
        conn = _local.conn = psycopg.connect(CRTSH_DSN, autocommit=True, connect_timeout=30,
                                             prepare_threshold=None, keepalives=1,
                                             keepalives_idle=30, keepalives_interval=10,
                                             keepalives_count=3)
    return conn


def drop_conn():
    conn, _local.conn = getattr(_local, "conn", None), None
    if conn is not None:
        conn.close()


def query_crtsh(domain):
    """Vrací (řádky certů, {crtsh_id: entry_timestamp}). QueryCanceled se propaguje bez retry."""
    like = "%." + domain.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
    for attempt in range(RETRIES + 1):
        try:
            conn = crtsh_conn()
            rows = conn.execute(CERTS_SQL, {"d": domain, "like": like}).fetchall()
            ids = [r[0] for r in rows]
            entry = {}
            for i in range(0, len(ids), ENTRY_BATCH):
                entry.update(conn.execute(ENTRY_SQL, (ids[i:i + ENTRY_BATCH],)).fetchall())
            return rows, entry
        except psycopg.errors.QueryCanceled:
            raise
        except psycopg.OperationalError:
            drop_conn()
            if attempt == RETRIES:
                raise
            time.sleep(5 * 2 ** attempt)


def utc(d):
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def nonul(v):
    # CN/SAN v certifikátech mohou obsahovat NUL (null-prefix útoky); Postgres text ho odmítne
    return v.replace("\x00", "") if isinstance(v, str) else v


def cert_row(r, entry):
    cid, issuer_ca_id, names, cn, not_before, not_after, serial, issuer_name = r
    return {
        "crtsh_id": cid,
        "issuer_name": nonul(issuer_name),
        "issuer_ca_id": issuer_ca_id,
        "common_name": nonul(cn),
        "name_values": [nonul(n) for n in names if n] or None,
        "serial_number": serial,
        "not_before": utc(not_before),
        "not_after": utc(not_after),
        "entry_timestamp": utc(entry.get(cid)),
    }


def lookup(rid, domain):
    """Síťová část (běží ve vlákně). Vrací (query_row, cert_rows)."""
    row = {"registrable_id": rid, "query": f"sql: {domain}",
           "http_status": None, "cert_count": None, "error": None}
    certs = []
    try:
        rows, entry = query_crtsh(domain.lower())
        certs = [cert_row(r, entry) for r in rows]
        row["cert_count"] = len(certs)
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {e}"
        certs = []
    return row, certs


def skipped(name):
    return any(name == s or name.endswith("." + s) for s in SKIP)


def todo(conn, args):
    sql = "SELECT r.id, r.name FROM registrable_domains r"
    where, params = [], []
    if not args.refresh:
        where.append("NOT EXISTS (SELECT 1 FROM crtsh_queries t"
                     " WHERE t.registrable_id = r.id AND t.error IS NULL)")
    if args.domain:
        where.append("r.name = %s")
        params.append(args.domain)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY r.id"
    work = conn.execute(sql, params).fetchall()
    if not args.domain:  # explicitní --domain = SKIP se neaplikuje
        kept = [w for w in work if not skipped(w[1])]
        print(f"přeskočeno (SKIP): {len(work) - len(kept)}", file=sys.stderr)
        work = kept
    return work[:args.limit] if args.limit else work


Q_COLUMNS = ["registrable_id", "query", "http_status", "cert_count", "error"]
C_COLUMNS = ["crtsh_id", "issuer_name", "issuer_ca_id", "common_name", "name_values",
             "serial_number", "not_before", "not_after", "entry_timestamp"]
INSERT_Q = (f"INSERT INTO crtsh_queries ({', '.join(Q_COLUMNS)}) "
            f"VALUES ({', '.join(['%s'] * len(Q_COLUMNS))}) RETURNING id")
INSERT_C = (f"INSERT INTO crtsh_certs (query_id, {', '.join(C_COLUMNS)}) "
            f"VALUES (%s, {', '.join(['%s'] * len(C_COLUMNS))}) "
            f"ON CONFLICT (query_id, crtsh_id) DO NOTHING")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--domain")
    args = ap.parse_args()

    conn = connect()
    work = todo(conn, args)
    print(f"{len(work)} domén ke zpracování", file=sys.stderr)
    ok = err = 0
    with ThreadPoolExecutor(args.workers) as ex:
        futures = {ex.submit(lookup, rid, name): name for rid, name in work}
        for i, f in enumerate(as_completed(futures), 1):
            row, certs = f.result()
            name = futures.pop(f)  # uvolnit výsledek (seznam certů) z paměti
            try:
                with conn.cursor() as cur:
                    cur.execute(INSERT_Q, [row[c] for c in Q_COLUMNS])
                    qid = cur.fetchone()[0]
                    if certs:
                        cur.executemany(INSERT_C,
                                        [[qid] + [c[k] for k in C_COLUMNS] for c in certs])
                conn.commit()
            except psycopg.Error as e:
                conn.rollback()
                row["error"] = f"db: {e}"
                conn.execute("INSERT INTO crtsh_queries (registrable_id, query, http_status, error)"
                             " VALUES (%s, %s, %s, %s)",
                             (row["registrable_id"], row["query"], row["http_status"], row["error"]))
                conn.commit()
            ok += row["error"] is None
            err += row["error"] is not None
            print(f"[{i}/{len(work)}] {name} certs={row['cert_count']} "
                  f"{row['error'] or 'ok'}", file=sys.stderr)
    print(f"hotovo: ok={ok} err={err}")


if __name__ == "__main__":
    main()
