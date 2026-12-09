#!/usr/bin/env python3
"""Stáhne WHOIS (TCP port 43) pro registrovatelné domény z DB a uloží do whois_lookups.

Postup: whois.iana.org -> `refer:` (TLD server) -> případně `Registrar WHOIS Server:`.
Ukládá raw odpovědi (spojené oddělovačem `\\n%%%% <server>\\n`), řetězec serverů
a best-effort vyparsovaná pole (neparsovatelné = NULL). Každý pokus = řádek;
zpracují se jen domény bez úspěšného záznamu (error IS NULL), --refresh vynutí znovu.
Síťová práce běží ve vláknech, zápis do DB jen v hlavním vlákně (jedna connection).

pip install "psycopg[binary]"
python3 collect_whois.py [--limit N] [--workers 4] [--refresh] [--domain example.com]
"""
import argparse, re, socket, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import psycopg

from db import connect

IANA = "whois.iana.org"
TIMEOUT = 15
MAX_RESPONSE = 1_000_000
DEADLINE = 60  # s celkem na jeden dotaz (timeout socketu platí per recv)

DATE_KEYS = {
    "created_on": ["Creation Date", "Created On", "Created", "Registered On", "Registered",
                   "Registration Date", "Registration Time", "Domain Registration Date"],
    "updated_on": ["Updated Date", "Last Updated On", "Last Updated", "Last Modified",
                   "Last-Update", "Changed", "Modified"],
    "expires_on": ["Registry Expiry Date", "Registrar Registration Expiration Date",
                   "Expiration Date", "Expiry Date", "Expires On", "Expires", "Expire",
                   "Paid-Till", "Expiration Time"],
}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def whois_query(server, q):
    """Jeden dotaz na port 43, vrátí odpověď jako text."""
    end = time.monotonic() + DEADLINE
    with socket.create_connection((server, 43), timeout=TIMEOUT) as s:
        s.sendall((q + "\r\n").encode("utf-8"))
        chunks, size = [], 0
        while size < MAX_RESPONSE:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"whois {server}: no complete answer within {DEADLINE} s")
            s.settimeout(min(TIMEOUT, left))
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
            size += len(data)
    return b"".join(chunks).decode("utf-8", errors="replace").replace("\x00", "")


def query_for(server, domain):
    if server == "whois.denic.de":
        return f"-T dn {domain}"
    return domain


def clean_host(value):
    """`whois://whois.x.com/` / `http://whois.x.com` -> `whois.x.com`."""
    v = re.sub(r"^[a-z]+://", "", value.strip(), flags=re.I)
    return v.split("/")[0].split(":")[0].strip().lower()


def values(texts, keys):
    """Všechny hodnoty klíčů z prvního textu, kde se nějaká najde."""
    alt = "|".join(re.escape(k) for k in keys)
    pat = re.compile(rf"^[ \t]*(?:{alt})[ \t]*:[ \t]*(\S.*?)[ \t]*\r?$", re.M | re.I)
    for t in texts:
        found = pat.findall(t)
        if found:
            return found
    return []


def first(texts, keys):
    v = values(texts, keys)
    return v[0] if v else None


def parse_date(value):
    if not value:
        return None
    v = value.strip()
    v = re.sub(r"\s*\(?UTC\)?$", "", v, flags=re.I).replace("/", "-")
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})(.*)$", v)  # 08.05.2001 10:43:22
    if m:
        v = f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}{m[4]}"
    try:
        d = datetime.fromisoformat(v)
    except ValueError:
        try:  # 15-Mar-1999 (časté u starších registrů)
            d = datetime.strptime(v.split()[0], "%d-%b-%Y")
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def dedup(items):
    return list(dict.fromkeys(items)) or None


def parse_whois(raws):
    """raws = [(server, text), ...]; IANA odpověď (o TLD) se neparsuje, poslední server má přednost."""
    texts = [t for s, t in reversed(raws) if s != IANA]
    out = {k: parse_date(first(texts, keys)) for k, keys in DATE_KEYS.items()}
    out["registrar"] = first(texts, ["Registrar", "Sponsoring Registrar", "Registrar Name"])
    ns = values(texts, ["Name Server", "Nameserver", "nserver"])
    out["name_servers"] = dedup(n.split()[0].lower().rstrip(".") for n in ns if n.split())
    st = values(texts, ["Domain Status", "Status", "State"])
    out["statuses"] = dedup(re.sub(r"\s*\(?https?://\S+\)?$", "", s) for s in st)
    out["registrant_org"] = first(texts, ["Registrant Organization", "Registrant Organisation"])
    out["registrant_country"] = first(texts, ["Registrant Country", "Registrant Country/Economy"])
    out["emails"] = dedup(e.lower() for t in texts for e in EMAIL_RE.findall(t))
    return out


def lookup(rid, domain):
    """Síťová část (běží ve vlákně). Vrací dict pro INSERT; výjimka -> error, částečná data zůstanou."""
    raws, err = [], None
    try:
        resp = whois_query(IANA, domain)
        raws.append((IANA, resp))
        m = re.search(r"^refer:\s*(\S+)", resp, re.M | re.I)
        if m:
            tld_server = clean_host(m[1])
            resp = whois_query(tld_server, query_for(tld_server, domain))
            raws.append((tld_server, resp))
            m = re.search(r"^[ \t]*Registrar WHOIS Server:[ \t]*(\S+)", resp, re.M | re.I)
            reg_server = clean_host(m[1]) if m else ""
            if reg_server and reg_server != tld_server:
                # registrar WHOIS je best-effort (od 2025 často vypnutý); data registru už máme
                try:
                    resp = whois_query(reg_server, query_for(reg_server, domain))
                except OSError as e:
                    resp = f"% query failed: {type(e).__name__}: {e}\n"
                raws.append((reg_server, resp))
        else:
            err = "no whois server for tld"  # error -> zopakuje se v dalším běhu
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    row = {
        "registrable_id": rid,
        "server": raws[-1][0] if raws else None,
        "referral_chain": [s for s, _ in raws] or None,
        "raw": "".join(f"\n%%%% {s}\n{t}" for s, t in raws) or None,
        "error": err,
    }
    row.update(parse_whois(raws))
    return row


def todo(conn, args):
    sql = "SELECT r.id, r.name FROM registrable_domains r"
    where, params = [], []
    if not args.refresh:
        where.append("NOT EXISTS (SELECT 1 FROM whois_lookups t"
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


COLUMNS = ["registrable_id", "server", "referral_chain", "raw", "error", "registrar",
           "created_on", "updated_on", "expires_on", "name_servers", "statuses",
           "registrant_org", "registrant_country", "emails"]
INSERT = (f"INSERT INTO whois_lookups ({', '.join(COLUMNS)}) "
          f"VALUES ({', '.join(['%s'] * len(COLUMNS))})")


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
            row = f.result()
            name = futures.pop(f)
            try:
                conn.execute(INSERT, [row[c] for c in COLUMNS])
                conn.commit()
            except psycopg.Error as e:
                conn.rollback()
                row["error"] = f"db: {e}"
                conn.execute("INSERT INTO whois_lookups (registrable_id, error) VALUES (%s, %s)",
                             (row["registrable_id"], row["error"]))
                conn.commit()
            ok += row["error"] is None
            err += row["error"] is not None
            print(f"[{i}/{len(work)}] {name} {row['server']} "
                  f"{row['error'] or 'ok'}", file=sys.stderr)
    print(f"hotovo: ok={ok} err={err}")


if __name__ == "__main__":
    main()
