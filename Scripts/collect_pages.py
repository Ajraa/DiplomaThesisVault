#!/usr/bin/env python3
"""Stáhne obsah stránek pro FQDN (tabulka hosts) s více profily (UA/hlavičky/referer/
headless prohlížeč) kvůli cloakingu a uloží do page_fetches. Každý pokus = řádek.

Pro každý (host, profil): DNS (getaddrinfo, první adresa -> remote_ip) -> `https://<fqdn>/`
s ověřením certifikátu; při SSL chybě znovu s verify=False, při jiné chybě spojení
`http://<fqdn>/`. Tělo max 5 MB (body_truncated). Hotovo = existuje řádek (host, profil)
s error IS NULL; --refresh vynutí znovu, --limit počítá dvojice (host, profil).

Profily: chrome-desktop, iphone-safari, google-referer, googlebot, bare, playwright-chromium.
requests profily běží ve vláknech (--workers), playwright-chromium sekvenčně v hlavním vlákně
až po nich (sync API Playwrightu není thread-safe; jeden browser, nový context na pokus,
ignore_https_errors). Když Playwright chybí, profil se přeskočí s varováním.
Zápis do DB jen v hlavním vlákně.

pip install "psycopg[binary]" requests
pip install playwright && playwright install chromium   # volitelné
python3 collect_pages.py [--limit N] [--workers 8] [--refresh] [--domain www.example.com]
                         [--profiles chrome-desktop,bare]
"""
import argparse, hashlib, re, socket, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed

import psycopg
import requests
import urllib3
from psycopg.types.json import Jsonb

from db import connect

MAX_BODY = 5 * 1024 * 1024
TIMEOUT = (10, 20)
PW_TIMEOUT_MS = 30_000
# Dvoukrokové hledání místo `<title[^>]*>(.*?)</title>`: to je kvadratické na těle s mnoha
# neuzavřenými `<title>` a drží GIL (zamrzne celý běh).
TITLE_OPEN_RE = re.compile(r"<title[^>]{0,200}>", re.I)
TITLE_CLOSE_RE = re.compile(r"</title", re.I)
BODY_DEADLINE = 60  # s; read timeout platí per recv, pomalé "kapání" by vlákno drželo donekonečna

CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")
CHROME = {
    "User-Agent": CHROME_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
              "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "cs-CZ,cs;q=0.9,en;q=0.8",
    "Sec-Ch-Ua": '"Chromium";v="142", "Google Chrome";v="142", "Not_A Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
PROFILES = {
    "chrome-desktop": CHROME,
    "iphone-safari": {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 "
                      "(KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "cs-CZ,cs;q=0.9",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Upgrade-Insecure-Requests": "1",
    },
    "google-referer": {**CHROME, "Referer": "https://www.google.com/", "Sec-Fetch-Site": "cross-site"},
    "googlebot": {
        "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    },
    "bare": None,
    "playwright-chromium": None,  # zvláštní větev, viz fetch_playwright
}
PLAYWRIGHT = "playwright-chromium"


def resolve(fqdn):
    """První adresa z getaddrinfo (A/AAAA); výjimka socket.gaierror při selhání."""
    ip = socket.getaddrinfo(fqdn, 443, proto=socket.IPPROTO_TCP)[0][4][0]
    return ip.split("%")[0]  # IPv6 zone id (fe80::1%eth0) typ inet nepřijme


def empty_row(host_id, profile, url, ip):
    return {"host_id": host_id, "profile": profile, "requested_url": url, "final_url": None,
            "redirect_chain": None, "http_status": None, "response_headers": None,
            "remote_ip": ip, "content_type": None, "body": None, "body_truncated": False,
            "body_sha256": None, "body_length": None, "title": None, "duration_ms": None,
            "error": None}


def fill_body(row, body, encoding):
    row["body_truncated"] = len(body) > MAX_BODY
    body = body[:MAX_BODY]
    row["body"] = body
    row["body_length"] = len(body)
    row["body_sha256"] = hashlib.sha256(body).hexdigest()
    try:
        text = body.decode(encoding or "utf-8", errors="replace")
    except (LookupError, UnicodeError):  # neznámý / netextový charset, idna bez errors=replace
        text = body.decode("utf-8", errors="replace")
    m = TITLE_OPEN_RE.search(text)
    e = TITLE_CLOSE_RE.search(text, m.end()) if m else None
    if e:
        row["title"] = text[m.end():e.start()].replace("\x00", "").strip()[:500]


def attempt(host_id, profile, url, ip, verify):
    """Jeden HTTP pokus přes requests. Vrací (row, výjimka nebo None)."""
    row = empty_row(host_id, profile, url, ip)
    start = time.monotonic()
    exc = None
    try:
        with requests.get(url, headers=PROFILES[profile], timeout=TIMEOUT, verify=verify,
                          allow_redirects=True, stream=True) as r:
            row["final_url"] = r.url
            row["http_status"] = r.status_code
            row["redirect_chain"] = Jsonb([{"url": h.url, "status": h.status_code} for h in r.history])
            row["response_headers"] = Jsonb({k.replace("\x00", ""): v.replace("\x00", "")
                                             for k, v in r.headers.items()})
            row["content_type"] = r.headers.get("Content-Type")
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf += chunk
                if len(buf) > MAX_BODY:
                    break
                if time.monotonic() - start > BODY_DEADLINE:
                    raise TimeoutError(f"body read exceeded {BODY_DEADLINE} s")
            # bez charsetu v Content-Type dává requests ISO-8859-1 -> raději utf-8
            ctype = (r.headers.get("Content-Type") or "").lower()
            fill_body(row, bytes(buf), r.encoding if "charset" in ctype else None)
    except Exception as e:
        exc = e
        row["error"] = f"{type(e).__name__}: {e}"
    row["duration_ms"] = int((time.monotonic() - start) * 1000)
    return row, exc


def fetch_requests(host_id, fqdn, profile):
    """Všechny pokusy pro (host, profil) přes requests (běží ve vlákně). Vrací seznam řádků."""
    url = f"https://{fqdn}/"
    try:
        ip = resolve(fqdn)
    except OSError as e:
        row = empty_row(host_id, profile, url, None)
        row["error"] = f"dns: {e}"
        return [row]
    row, exc = attempt(host_id, profile, url, ip, verify=True)
    rows = [row]
    if isinstance(exc, requests.exceptions.SSLError):
        rows.append(attempt(host_id, profile, url, ip, verify=False)[0])
    elif isinstance(exc, (requests.ConnectionError, requests.ConnectTimeout)):
        rows.append(attempt(host_id, profile, f"http://{fqdn}/", ip, verify=True)[0])
    return rows


def pw_attempt(browser, host_id, url, ip):
    row = empty_row(host_id, PLAYWRIGHT, url, ip)
    start = time.monotonic()
    ctx = None
    try:
        ctx = browser.new_context(ignore_https_errors=True, locale="cs-CZ")
        page = ctx.new_page()
        resp = page.goto(url, timeout=PW_TIMEOUT_MS, wait_until="load")
        try:  # JS přesměrování / dočtení obsahu, best-effort
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        row["final_url"] = page.url
        if resp is not None:
            row["http_status"] = resp.status
            headers = resp.headers
            row["response_headers"] = Jsonb(headers)
            row["content_type"] = headers.get("content-type")
            chain, req = [], resp.request.redirected_from
            while req is not None:
                prev = req.response()
                chain.append({"url": req.url, "status": prev.status if prev else None})
                req = req.redirected_from
            row["redirect_chain"] = Jsonb(chain[::-1])
        fill_body(row, page.content().encode("utf-8"), "utf-8")
    except Exception as e:
        row["error"] = f"{type(e).__name__}: {e}"
    finally:
        if ctx is not None:
            ctx.close()
    row["duration_ms"] = int((time.monotonic() - start) * 1000)
    return row


def fetch_playwright(browser, host_id, fqdn):
    """Pokusy pro (host, playwright-chromium): https, při chybě http. Hlavní vlákno."""
    url = f"https://{fqdn}/"
    try:
        ip = resolve(fqdn)
    except OSError as e:
        row = empty_row(host_id, PLAYWRIGHT, url, None)
        row["error"] = f"dns: {e}"
        return [row]
    rows = [pw_attempt(browser, host_id, url, ip)]
    if rows[0]["error"]:
        rows.append(pw_attempt(browser, host_id, f"http://{fqdn}/", ip))
    return rows


def todo(conn, args, profiles):
    sql = ("SELECT h.id, h.fqdn, p.profile FROM hosts h"
           " CROSS JOIN unnest(%s::text[]) WITH ORDINALITY AS p(profile, ord)")
    where, params = [], [profiles]
    if not args.refresh:
        where.append("NOT EXISTS (SELECT 1 FROM page_fetches t"
                     " WHERE t.host_id = h.id AND t.profile = p.profile AND t.error IS NULL)")
    if args.domain:
        where.append("h.fqdn = %s")
        params.append(args.domain)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY h.id, p.ord"
    if args.limit:
        sql += " LIMIT %s"
        params.append(args.limit)
    return conn.execute(sql, params).fetchall()


COLUMNS = ["host_id", "profile", "requested_url", "final_url", "redirect_chain", "http_status",
           "response_headers", "remote_ip", "content_type", "body", "body_truncated",
           "body_sha256", "body_length", "title", "duration_ms", "error"]
INSERT = (f"INSERT INTO page_fetches ({', '.join(COLUMNS)}) "
          f"VALUES ({', '.join(['%s'] * len(COLUMNS))})")


def save(conn, rows):
    """Uloží řádky jednoho (host, profil); vrací True, pokud aspoň jeden pokus uspěl."""
    try:
        with conn.cursor() as cur:
            cur.executemany(INSERT, [[r[c] for c in COLUMNS] for r in rows])
        conn.commit()
    except psycopg.Error as e:
        conn.rollback()
        print(f"  db: {e}", file=sys.stderr)
        r = rows[0]
        conn.execute("INSERT INTO page_fetches (host_id, profile, requested_url, error)"
                     " VALUES (%s, %s, %s, %s)",
                     (r["host_id"], r["profile"], r["requested_url"], f"db: {e}"))
        conn.commit()
        return False
    return any(r["error"] is None for r in rows)


def start_playwright():
    """Vrací (playwright, browser), nebo None s varováním, když Playwright/Chromium chybí."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("varování: playwright není nainstalován, profil playwright-chromium přeskočen",
              file=sys.stderr)
        return None
    pw = sync_playwright().start()
    try:
        return pw, pw.chromium.launch(headless=True)
    except Exception as e:
        pw.stop()
        print(f"varování: Chromium nejde spustit ({e}), profil playwright-chromium přeskočen",
              file=sys.stderr)
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--domain", help="jeden FQDN")
    ap.add_argument("--profiles", default=",".join(PROFILES),
                    help="čárkou oddělený výběr (default všechny)")
    args = ap.parse_args()
    profiles = [p.strip() for p in args.profiles.split(",") if p.strip()]
    unknown = set(profiles) - set(PROFILES)
    if unknown:
        ap.error(f"neznámé profily: {', '.join(sorted(unknown))}")
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    pw = start_playwright() if PLAYWRIGHT in profiles else None
    if PLAYWRIGHT in profiles and pw is None:
        profiles.remove(PLAYWRIGHT)

    conn = connect()
    work = todo(conn, args, profiles)
    req_work = [w for w in work if w[2] != PLAYWRIGHT]
    pw_work = [w for w in work if w[2] == PLAYWRIGHT]
    print(f"{len(work)} dvojic (host, profil) ke zpracování", file=sys.stderr)
    ok = err = i = 0

    def report(fqdn, profile, rows, success):
        nonlocal ok, err, i
        i += 1
        ok += success
        err += not success
        last = rows[-1]
        print(f"[{i}/{len(work)}] {fqdn} {profile} {last['http_status']} "
              f"{last['error'] or 'ok'}", file=sys.stderr)

    with ThreadPoolExecutor(args.workers) as ex:
        futures = {ex.submit(fetch_requests, hid, fqdn, prof): (fqdn, prof)
                   for hid, fqdn, prof in req_work}
        for f in as_completed(futures):
            rows = f.result()
            # pop: jinak futures drží všechna stažená těla (až 5 MB) do konce běhu
            report(*futures.pop(f), rows, save(conn, rows))

    if pw_work:
        playwright, browser = pw
        try:
            for hid, fqdn, prof in pw_work:
                rows = fetch_playwright(browser, hid, fqdn)
                report(fqdn, prof, rows, save(conn, rows))
        finally:
            browser.close()
            playwright.stop()
    elif pw:
        pw[1].close()
        pw[0].stop()
    print(f"hotovo: ok={ok} err={err}")


if __name__ == "__main__":
    main()
