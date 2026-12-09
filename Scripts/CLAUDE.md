# Scripts – sběr a obohacení dat o typosquattingu z Certificate Transparency

Ploché Python skripty (Python 3.14, `.venv`). Tok dat:

```
certstream server (ws://localhost:8080)
  → certstream_to_jsonl.py / certstream_domains.py → certstream.jsonl / domains.jsonl
  → find_typos.py (+ ranked_domains.json)          → hits.jsonl
  → import_hits.py                                  → PostgreSQL
  → collect_whois / collect_rdap / collect_crtsh / collect_pages  → obohacení v DB
```

## Soubory

| Soubor | Účel |
|---|---|
| `certstream_to_jsonl.py` | Připojí se na `ws://localhost:8080/full-stream` a appenduje celé zprávy (surový JSON na řádek) do `certstream.jsonl`. `max_size=None`, běží donekonečna. |
| `certstream_domains.py` | Připojí se na `ws://localhost:8080/domains-only`, z `dns_entries` zpráv zapisuje pole domén (1 JSON pole na řádek) do `domains.jsonl`. Toto je vstup pro `find_typos.py`. |
| `find_typos.py` | Hledá typosquatting, homoglyfy, TLD swap, combosquatting a level-squatting v `domains.jsonl` vůči seznamu `ranked_domains.json`. Výstup `hits.jsonl` + průběh na stdout. Parametry jsou konstanty v kódu (`MIN_LEN`, `COMBO_MIN`, `BRAND_TOP`). Nálezy se deduplikují (jedna registrovatelná doména × typ × cíl; level-* podle plného jména). |
| `ranked_domains.json` | Cílový seznam domén (DataForSEO): `position`, `domain`, `count`, `etv`. Řazeno dle pozice, prvních `BRAND_TOP` (1000) se nevyřazuje jako obecné slovo. |
| `import_hits.py` | Nahraje `hits.jsonl` do DB (`registrable_domains` → `hosts` → `hits`). Idempotentní, jedna transakce. Argument: cesta k souboru (default `hits.jsonl`). |
| `db.py` | Sdílené připojení k PostgreSQL. `DATABASE_URL` z prostředí nebo z `.env` vedle skriptu (prostředí má přednost; default `postgresql://typo:typo@localhost:5432/typo`). |
| `db/schema.sql` | Schéma DB. Idempotentní; compose ho aplikuje jen při prvním startu (prázdný volume). Na existující DB: `psql "$DATABASE_URL" -f db/schema.sql`. |
| `compose.yaml` | PostgreSQL 18 na `127.0.0.1:${PGPORT:-5432}`, volume `pgdata`, healthcheck. |
| `.env.example` | Šablona `.env` (`POSTGRES_*`, `PGPORT`, `DATABASE_URL`). Port v `DATABASE_URL` musí odpovídat `PGPORT`. |
| `requirements.txt` | Závislosti. Playwright je volitelný (viz níže). |

### Kolektory (`collect_*.py`)

Společné vlastnosti:
- Společné argumenty: `--limit N`, `--workers N`, `--refresh`, `--domain X`.
- Append-only: každý pokus = řádek. „Hotovo“ = řádek s `error IS NULL`; re-run zpracuje jen zbytek, `--refresh` vynutí znovu.
- Síť běží ve vláknech, zápis do DB jen v hlavním vlákně (jedna connection).
- Cílem jsou registrovatelné domény z DB, `collect_pages.py` pracuje s FQDN (`hosts`).

| Skript | Zdroj | Cílová tabulka | Poznámky |
|---|---|---|---|
| `collect_whois.py` | WHOIS, TCP/43 | `whois_lookups` | `whois.iana.org` → `refer:` (TLD server) → případně `Registrar WHOIS Server:`. Ukládá raw odpovědi, řetězec serverů a best-effort vyparsovaná pole (neparsovatelné = NULL). Default workers 4. |
| `collect_rdap.py` | RDAP dle IANA bootstrapu (`data.iana.org/rdap/dns.json`) | `rdap_lookups` | Bootstrap se stahuje jednou za běh. TLD bez RDAP → řádek s `error` (bez fallbacku na rdap.org). Raw JSON (jsonb) + události, NS, status, registrar, registrant, abuse e-mail. Default workers 8. |
| `collect_crtsh.py` | veřejná Postgres DB crt.sh (`guest@crt.sh/certwatch`) | `crtsh_queries` → `crtsh_certs` | Jeden dotaz na doménu pokryje apex i subdomény. Cloud/wildcard platformy ze seznamu `SKIP` se vynechají (`--domain X` je zpracuje vždy). Default workers 4, nepřekračovat ~5 (limit crt.sh per IP). DSN lze přepsat env `CRTSH_DSN`. Při timeoutu serveru řádek s `error`, při spadlém spojení max 3 opakování. |
| `collect_pages.py` | HTTP(S) stažení stránek | `page_fetches` | Pro každý (host, profil): DNS → `https://` (při SSL chybě znovu bez verifikace; při jiné chybě spojení `http://`). Tělo max 5 MB. Profily: `chrome-desktop`, `iphone-safari`, `google-referer`, `googlebot`, `bare`, `playwright-chromium` (výběr `--profiles a,b`). Více profilů slouží k odhalení cloakingu. `--limit` počítá dvojice (host, profil). Default workers 8. |

## Datový model
- `registrable_domains` ← `hosts` (FQDN) ← `hits` (typ, cíl)
- per registrable: `whois_lookups`, `rdap_lookups`, `crtsh_queries` → `crtsh_certs`
- per host: `page_fetches` (řádek = pokus × profil)

## Spuštění
```bash
cp .env.example .env            # compose bez .env nenastaví POSTGRES_*
docker compose up -d
python -m venv .venv && .venv/bin/pip install -r requirements.txt
# volitelně pro profil playwright-chromium: .venv/bin/pip install playwright && .venv/bin/playwright install chromium

# 1) sběr (běží průběžně, ukončit Ctrl+C); vyžaduje běžící certstream server na localhost:8080
.venv/bin/python certstream_domains.py
# 2) detekce
.venv/bin/python find_typos.py                # domains.jsonl + ranked_domains.json → hits.jsonl
# 3) DB + obohacení
.venv/bin/python import_hits.py
.venv/bin/python collect_whois.py --limit 20
.venv/bin/python collect_rdap.py
.venv/bin/python collect_crtsh.py
.venv/bin/python collect_pages.py --profiles chrome-desktop,iphone-safari,google-referer,googlebot,bare,playwright-chromium
```

## Pozor
- Certstream server (WebSocket na `localhost:8080`, endpointy `/full-stream`, `/domains-only`) **není součástí** této složky; musí běžet zvlášť.
- Skripty pracují s relativními cestami (`domains.jsonl`, `hits.jsonl`, `ranked_domains.json`) → spouštět z této složky.
- Profil `playwright-chromium` spouští JS podezřelých stránek — pouštět v izolovaném prostředí.
- `collect_pages.py` stahuje obsah potenciálně škodlivých webů a při SSL chybě vypíná ověřování certifikátu.
- Datové soubory (`certstream.jsonl` ~2 GB, `domains.jsonl`, `hits.jsonl`) nejsou v této složce; vznikají během sběru.
- Původní specifikace a review: `cert-stream/todos/20261111_typosquat-db/` (pokrývá DB, import a kolektory).
