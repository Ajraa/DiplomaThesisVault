#!/usr/bin/env python3
"""Hledá typosquatting, homoglyfy, TLD swap, combosquatting a level-squatting
v domains.jsonl vůči listu ranked_domains.json (DataForSEO). Nálezy uloží do hits.jsonl.

pip install tldextract rapidfuzz pyahocorasick wordfreq
python3 find_typos.py
"""
import json, re, sys, time, unicodedata
from collections import defaultdict

import ahocorasick
import tldextract
from rapidfuzz.distance import DamerauLevenshtein as DL

EXT = tldextract.TLDExtract(include_psl_private_domains=True)

# Podobné znaky (výběr; úplná tabulka je Unicode confusables.txt, UTS #39)
CONFUSABLES = str.maketrans({
    "ɑ": "a", "а": "a", "е": "e", "о": "o", "ο": "o", "р": "p", "с": "c", "х": "x",
    "у": "y", "і": "i", "ı": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "ɡ": "g", "ʏ": "y",
    "ℓ": "l", "ⅰ": "i", "０": "0", "１": "1",
})

QWERTZ = ["1234567890", "qwertzuiop", "asdfghjkl", "yxcvbnm"]
_POS = {c: (r, i) for r, row in enumerate(QWERTZ) for i, c in enumerate(row)}


def adjacent(a, b):
    if a not in _POS or b not in _POS:
        return False
    (r1, c1), (r2, c2) = _POS[a], _POS[b]
    return abs(r1 - r2) <= 1 and abs(c1 - c2) <= 1 and (a != b)


def skeleton(label):
    """Kostra labelu: punycode -> Unicode, podobné znaky -> latinka, bez diakritiky."""
    if "xn--" in label:
        try:
            label = label.encode().decode("idna")
        except UnicodeError:
            pass
    label = label.lower().translate(CONFUSABLES)
    label = unicodedata.normalize("NFKD", label)
    return "".join(c for c in label if not unicodedata.combining(c))


def edit_op(q, t):
    """Popis jediné operace, kterou se q liší od t (q je podezřelá doména)."""
    if len(q) == len(t) + 1:
        for i in range(len(t) + 1):
            if q[:i] + q[i + 1:] == t:
                rep = i > 0 and q[i] == q[i - 1]
                return "repetition" if rep else "insertion", q[i]
    if len(q) + 1 == len(t):
        for i in range(len(t)):
            if t[:i] + t[i + 1:] == q:
                return "omission", t[i]
    if len(q) == len(t):
        diff = [i for i in range(len(q)) if q[i] != t[i]]
        if len(diff) == 1:
            i = diff[0]
            kind = "keyboard-replacement" if adjacent(q[i], t[i]) else "replacement"
            return kind, f"{t[i]}->{q[i]}"
        if len(diff) == 2 and diff[1] == diff[0] + 1 and q[diff[0]] == t[diff[1]] and q[diff[1]] == t[diff[0]]:
            return "transposition", t[diff[0]:diff[1] + 1]
    return "other", ""


# ---------------------------------------------------------------- list cílů
def load_targets(path, top, min_len, combo_min, drop_generic, brand_top):
    data = json.load(open(path, encoding="utf-8"))
    if isinstance(data, dict):  # případný obal {"items": [...]} apod.
        data = next(v for v in data.values() if isinstance(v, list))
    data = sorted(data, key=lambda x: x.get("position", 0))[:top] if top else data

    generic = lambda w: False
    if drop_generic:
        try:
            from wordfreq import zipf_frequency
            generic = lambda w: max(zipf_frequency(w, "en"), zipf_frequency(w, "cs")) >= 4.0
        except ImportError:
            print("! wordfreq není nainstalovaný, filtr obecných slov vypnut", file=sys.stderr)

    by_label = defaultdict(list)      # label -> [(domain, position)]
    exact = set()                     # registrovatelné domény z listu = legitimní
    skipped = 0
    for item in data:
        dom = item["domain"].lower().strip(".")
        e = EXT(dom)
        if not e.domain or not e.suffix:
            continue
        exact.add(f"{e.domain}.{e.suffix}")
        lbl = e.domain
        pos = item.get("position") or 0
        # obecné slovo vyřadíme jen mimo top N: google, seznam, apple jsou slova i značky
        if len(lbl) < min_len or lbl.isdigit() or (pos > brand_top and generic(lbl)):
            skipped += 1
            continue
        by_label[lbl].append((f"{e.domain}.{e.suffix}", item.get("position")))

    deletes = defaultdict(set)
    for lbl in by_label:
        deletes[lbl].add(lbl)
        for i in range(len(lbl)):
            deletes[lbl[:i] + lbl[i + 1:]].add(lbl)

    aho = ahocorasick.Automaton()
    for lbl in by_label:
        if len(lbl) >= combo_min:
            aho.add_word(lbl, lbl)
    if len(aho):
        aho.make_automaton()
    return by_label, exact, deletes, aho, skipped, len(data)


# ---------------------------------------------------------------- hledání
def typo_candidates(q, deletes):
    cand = set(deletes.get(q, ()))
    for i in range(len(q)):
        cand |= deletes.get(q[:i] + q[i + 1:], set())
    cand.discard(q)
    return [c for c in cand if DL.distance(q, c, score_cutoff=1) <= 1]


SEP = re.compile(r"[-0-9]")


def combo_hits(s, aho):
    """Značka v labelu na hranici slova. Vrací [(značka, síla)]:
    strong = hranice z obou stran (seznam-login, login-seznam, seznam24),
    weak   = hranice jen z jedné strany (seznamlogin, ale i roadster ~ adster)."""
    if not len(aho):
        return []
    out = {}
    for end, brand in aho.iter(s):
        start = end - len(brand) + 1
        if s == brand:
            continue
        left_ok = start == 0 or SEP.match(s[start - 1])
        right_ok = end == len(s) - 1 or SEP.match(s[end + 1])
        if left_ok and right_ok:
            out[brand] = "strong"
        elif left_ok or right_ok:
            out.setdefault(brand, "weak")
    return sorted(out.items())


def analyse(name, T):
    by_label, exact, deletes, aho = T
    name = name.lower().strip().lstrip("*.").rstrip(".")
    e = EXT(name)
    if not e.domain or not e.suffix:
        return []
    reg = f"{e.domain}.{e.suffix}"
    if reg in exact:
        return []
    lbl, sk = e.domain, skeleton(e.domain)
    hits = []

    def add(kind, target_lbl, **extra):
        for dom, pos in by_label[target_lbl]:
            hits.append({"name": name, "registrable": reg, "type": kind,
                         "target": dom, "target_position": pos, **extra})

    if lbl in by_label:                              # stejné jméno, jiná TLD
        add("tld-swap", lbl)
    if sk != lbl and sk in by_label:                 # IDN / homoglyf přesně na cíl
        add("homoglyph", sk, skeleton=sk)
    if lbl not in by_label:
        for t in typo_candidates(sk if sk != lbl else lbl, deletes):
            op, detail = edit_op(sk if sk != lbl else lbl, t)
            add("homoglyph+typo" if sk != lbl else "typo", t, op=op, detail=detail)
        for b, strength in combo_hits(sk, aho):
            add("combo" if strength == "strong" else "combo-weak", b, skeleton=sk if sk != lbl else None)
    for sub in filter(None, re.split(r"[.]", e.subdomain)):   # level-squatting
        ssk = skeleton(sub)
        if ssk in by_label:
            add("level", ssk, subdomain=sub)
        else:
            for b, strength in combo_hits(ssk, aho):
                add("level-combo" if strength == "strong" else "level-combo-weak", b, subdomain=sub)
    return hits


# ---------------------------------------------------------------- vstup
MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")   # [www.x.com](https://...) -> www.x.com


def names_from_line(line):
    line = line.strip()
    if not line:
        return []
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return [MD_LINK.sub(r"\1", line)]
    if isinstance(obj, dict):                    # celá zpráva z CertStreamu
        obj = obj.get("data", {}).get("leaf_cert", {}).get("all_domains", [])
    if isinstance(obj, str):
        obj = [obj]
    return [MD_LINK.sub(r"\1", n) for n in obj]


TARGETS = "ranked_domains.json"
INPUT = "domains.jsonl"
OUTPUT = "hits.jsonl"
MIN_LEN = 5        # min. délka labelu cíle pro typo
COMBO_MIN = 6      # min. délka značky pro combo
BRAND_TOP = 1000   # prvních N domén listu se jako obecné slovo nevyřazuje


def main():
    t0 = time.perf_counter()
    by_label, exact, deletes, aho, skipped, n = load_targets(TARGETS, 0, MIN_LEN, COMBO_MIN, True, BRAND_TOP)
    print(f"# list: {n} domén, {len(by_label)} labelů v indexu, {skipped} vyřazeno "
          f"(krátké/číselné/obecné), {len(deletes):,} klíčů SymSpell, "
          f"{len(aho)} vzorů combo, stavba {time.perf_counter() - t0:.1f} s", file=sys.stderr)
    T = (by_label, exact, deletes, aho)

    out = open(OUTPUT, "w", encoding="utf-8")
    src = open(INPUT, encoding="utf-8")
    seen, reported, n_names, n_hits = set(), set(), 0, 0
    counts = defaultdict(int)
    t0 = time.perf_counter()
    for line in src:
        for name in names_from_line(line):
            key = name.lower().lstrip("*.")
            if key in seen:
                continue
            seen.add(key); n_names += 1
            for h in analyse(name, T):
                # u stejné registrovatelné domény hlásíme nález jen jednou (kromě level-*)
                rk = (h["name"] if h["type"].startswith("level") else h["registrable"], h["type"], h["target"])
                if rk in reported:
                    continue
                reported.add(rk)
                n_hits += 1; counts[h["type"]] += 1
                extra = " ".join(f"{k}={v}" for k, v in h.items()
                                 if k in ("op", "detail", "skeleton", "subdomain") and v)
                print(f"{h['type']:<15} {h['name']:<50} -> {h['target']} (#{h['target_position']}) {extra}",
                      flush=True)
                out.write(json.dumps(h, ensure_ascii=False) + "\n")
    dt = time.perf_counter() - t0
    print(f"# {n_names} unikátních jmen, {n_hits} nálezů {dict(counts)}, "
          f"{dt * 1e6 / max(n_names, 1):.0f} µs/jméno", file=sys.stderr)


if __name__ == "__main__":
    main()
