#!/usr/bin/env python3
"""Nahraje hits.jsonl (výstup find_typos.py) do PostgreSQL: registrable_domains -> hosts -> hits.
Idempotentní: opakovaný import nepřidá nic nového. Vše v jedné transakci.

pip install -r requirements.txt
docker compose up -d
python3 import_hits.py [hits.jsonl]
"""
import argparse, json

import db


def get_or_create(cur, sql_insert, sql_select, insert_params, select_params):
    """Vrátí (id, 1 pokud nový jinak 0)."""
    row = cur.execute(sql_insert, insert_params).fetchone()
    if row:
        return row[0], 1
    return cur.execute(sql_select, select_params).fetchone()[0], 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", nargs="?", default="hits.jsonl")
    args = ap.parse_args()

    reg_ids, host_ids = {}, {}
    new_reg = new_hosts = new_hits = 0
    # with connection: commit na konci, rollback při výjimce (jedna transakce)
    with db.connect() as conn, conn.cursor() as cur, open(args.path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            h = json.loads(line)

            reg = h["registrable"]
            if reg not in reg_ids:
                reg_ids[reg], new = get_or_create(
                    cur,
                    "INSERT INTO registrable_domains (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING id",
                    "SELECT id FROM registrable_domains WHERE name = %s",
                    (reg,), (reg,))
                new_reg += new

            name = h["name"]
            if name not in host_ids:
                host_ids[name], new = get_or_create(
                    cur,
                    "INSERT INTO hosts (fqdn, registrable_id) VALUES (%s, %s) ON CONFLICT (fqdn) DO NOTHING RETURNING id",
                    "SELECT id FROM hosts WHERE fqdn = %s",
                    (name, reg_ids[reg]), (name,))
                new_hosts += new

            cur.execute(
                "INSERT INTO hits (host_id, type, target, target_position, subdomain, skeleton, op, detail)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (host_id, type, target) DO NOTHING",
                (host_ids[name], h["type"], h["target"], h["target_position"],
                 h.get("subdomain"), h.get("skeleton"), h.get("op"), h.get("detail")))
            new_hits += cur.rowcount

    print(f"nové registrable: {new_reg}, nové hosts: {new_hosts}, nové hits: {new_hits}")


if __name__ == "__main__":
    main()
