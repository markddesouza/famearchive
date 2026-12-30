#!/usr/bin/env python3
"""Compute the most famous person of a given day from free sources.

Method (Wikipedia-only core, never a blank day, never a faked source):
  1. English Wikipedia top pageviews for the date.
  2. Candidates = top articles that are people (Wikidata instance-of human,
     checked in batches via the Wikipedia API; description fallback).
  3. Rank by extra views above each person's prior-30-day median baseline
     (spike), so a death/scandal/win beats a permanently-popular celebrity.
  4. Winner + top 5, photo URL + short bio from Wikipedia page summary.
  5. Optional GDELT news-volume cross-check recorded per candidate when it
     answers; silently omitted when it doesn't (never invented).

Merges idempotently into data/days.json (keyed by date).

Usage: python3 scripts/compute_day.py [YYYY-MM-DD]   (default: yesterday UTC)
Stdlib only. Polite User-Agent, small request count, sleeps between batches.
"""
import json, os, re, statistics, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "days.json"
UA = "FameArchive/0.1 (https://markddesouza.github.io/famearchive; daily fame archive)"
SKIP_PREFIXES = ("Special:", "Wikipedia:", "Portal:", "File:", "Category:",
                 "Help:", "Template:", "Talk:", "User:", "Main_Page")
SKIP_SUFFIXES = ("_filmography", "_discography", "_videography", "_bibliography")


def get_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def top_articles(d):
    url = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
           f"en.wikipedia/all-access/{d:%Y/%m/%d}")
    items = get_json(url)["items"][0]["articles"]
    return [a for a in items
            if not a["article"].startswith(SKIP_PREFIXES)
            and not a["article"].endswith(SKIP_SUFFIXES)
            and ":" not in a["article"]][:60]


def people_filter(titles):
    """Return {title: wikidata_id} for titles that are humans (P31=Q5)."""
    out = {}
    for i in range(0, len(titles), 40):
        batch = titles[i:i + 40]
        q = urllib.parse.urlencode({
            "action": "query", "format": "json", "prop": "pageprops",
            "ppprop": "wikibase_item", "titles": "|".join(batch), "redirects": 1})
        data = get_json(f"https://en.wikipedia.org/w/api.php?{q}")
        id_by_title = {}
        for page in data.get("query", {}).get("pages", {}).values():
            qid = page.get("pageprops", {}).get("wikibase_item")
            if qid:
                id_by_title[page["title"].replace(" ", "_")] = qid
        if id_by_title:
            q = urllib.parse.urlencode({
                "action": "wbgetentities", "format": "json", "props": "claims",
                "ids": "|".join(sorted(set(id_by_title.values())))})
            ents = get_json(f"https://www.wikidata.org/w/api.php?{q}").get("entities", {})
            humans = set()
            for qid, ent in ents.items():
                for claim in ent.get("claims", {}).get("P31", []):
                    if claim.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id") == "Q5":
                        humans.add(qid)
            for title, qid in id_by_title.items():
                if qid in humans:
                    out[title] = qid
        time.sleep(0.5)
    return out


def baseline_median(title, d):
    """Median daily views over the 30 days before d."""
    start, end = d - timedelta(days=30), d - timedelta(days=1)
    t = urllib.parse.quote(title, safe="")
    url = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
           f"en.wikipedia/all-access/all-agents/{t}/daily/{start:%Y%m%d}/{end:%Y%m%d}")
    try:
        views = [i["views"] for i in get_json(url)["items"]]
    except Exception:
        return None
    return statistics.median(views) if views else None


def summary(title):
    t = urllib.parse.quote(title, safe="")
    try:
        s = get_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{t}")
    except Exception:
        return {}
    return {
        "description": s.get("description", ""),
        "extract": (s.get("extract", "") or "")[:400],
        "photo": (s.get("thumbnail") or {}).get("source", ""),
        "photo_original": (s.get("originalimage") or {}).get("source", ""),
    }


def gdelt_mentions(name, d):
    """Optional cross-check: GDELT news volume that day. None if it fails."""
    q = urllib.parse.urlencode({
        "query": f'"{name}"', "mode": "timelinevolraw", "format": "json",
        "startdatetime": f"{d:%Y%m%d}000000", "enddatetime": f"{d:%Y%m%d}235959"})
    try:
        data = get_json(f"https://api.gdeltproject.org/api/v2/doc/doc?{q}", timeout=20)
        series = data["timeline"][0]["data"]
        return int(sum(p.get("value", 0) for p in series))
    except Exception:
        return None


# Category/sentiment: transparent heuristic, editable in data/days.json.
# Why-line keywords first, then winner description/extract. Unsure -> Other/neutral.
CATEGORY_RULES = [
    ("Death", "negative", r"\b(died|dies|death|dead|obituary|passed away)\b"),
    ("Crime & courts", "negative", r"\b(arrested|charged|convicted|sentenced|trial|court|murder|killed|shooting|indicted|guilty|prison)\b"),
    ("Sports", "neutral", r"\b(football|quarterback|player|athlete|olympic|champion|coach|golfer|tennis|boxer|racing driver|ice hockey|basketball|baseball|soccer)\b"),
    ("Politics", "neutral", r"\b(politician|president|senator|governor|minister|mayor|congress|election)\b"),
    ("Business", "neutral", r"\b(businessman|businesswoman|entrepreneur|ceo|founder|investor|billionaire)\b"),
    ("Science", "neutral", r"\b(scientist|physicist|chemist|biologist|astronaut|mathematician|inventor)\b"),
    ("Entertainment", "neutral", r"\b(actor|actress|singer|musician|comedian|rapper|filmmaker|songwriter|television|presenter)\b"),
]
POSITIVE = r"\b(won|wins|win|beat|defeated|award|champion|title|gold|scored|hat trick|record|semifinal|quarterfinal|selected|draft|contract|signed|elected|sworn in|released|launched|honou?red|birthday)\b"
NEGATIVE = r"\b(loss|lost|fell|crashed|scandal|controversy|fired|dismissal|resigned|injured|hospital|accused|alleged|arrested|eliminated)\b"


def classify(record):
    import re
    text = " ".join([record.get("why",""), record.get("description",""),
                     record.get("extract","")]).lower()
    # Death only when the person themselves recently died: description year
    # range ending in the record year, or why-line says died.
    desc = record.get("description","")
    if record.get("why") and re.search(r"\b(died|passed away)\b", record["why"].lower()):
        return "Death", "negative"
    if desc.rstrip(")").endswith(record["date"][:4]) and "–" in desc:
        return "Death", "negative"
    for cat, sent, pat in CATEGORY_RULES[1:]:
        if re.search(pat, text):
            if sent == "neutral":
                why = record.get("why","").lower()
                if not why: sent = "unknown"  # reason unknown, not neutral
                elif "honored the late" in why or "anniversary of the deaths" in why: sent = "mixed"
                elif re.search(NEGATIVE, why): sent = "negative"
                elif re.search(POSITIVE, why): sent = "positive"
                else: sent = "unknown"
            return cat, sent
    return "Other", "unknown" if not record.get("why") else "mixed"


def fetch_headlines(name, d):
    """Dated headlines near the spike. Bing News RSS first (free, no key),
    Google News RSS fallback; retries so blank is rare."""
    feeds = [
        "https://www.bing.com/news/search?q=" + urllib.parse.quote(f'"{name}"') + "&format=rss",
        "https://news.google.com/rss/search?q=" + urllib.parse.quote(
            f'"{name}" after:{d - timedelta(days=2)} before:{d + timedelta(days=2)}')
        + "&hl=en-US&gl=US&ceid=US:en",
    ]
    for url in feeds:
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                root = ET.fromstring(urllib.request.urlopen(req, timeout=30).read())
                out = []
                for item in root.iter("item"):
                    title = (item.findtext("title") or "").strip()
                    link = (item.findtext("link") or "").strip()
                    pub = (item.findtext("pubDate") or "").strip()
                    if title and name.split()[-1].lower() in title.lower():
                        # Unwrap Bing redirect to the real article URL.
                        qs = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
                        if qs.get("url"):
                            link = qs["url"][0]
                        out.append({"title": title, "link": link, "pub": pub})
                    if len(out) >= 8:
                        break
                if out:
                    return out
            except Exception:
                time.sleep(2)
    return []


def cf_ai_sentence(name, d, headlines, context=''):
    """One sentence from headlines via Cloudflare Workers AI (free plan).
    Returns '' on any failure; never a paid fallback."""
    acct, token = os.environ.get("CF_ACCOUNT_ID"), os.environ.get("CF_AI_TOKEN")
    if not acct or not token or not headlines:
        return ""
    prompt = (
        f"On {d.isoformat()}, {name} was the most looked-up person. "
        "Using ONLY these headlines, write one or two plain sentences stating the "
        "fact that caused it and the day it happened. Be specific: who they "
        "are (role, team, age if given), what happened, how and where, and "
        "any immediate aftermath, in under 40 words; never a bare short "
        "sentence when the "
        "headlines give more detail. State the fact "
        "directly: never mention Wikipedia, views, spikes, searches, or "
        "people looking them up. No preamble, no speculation beyond the "
        "headlines. Style examples: 'Hawthorn AFL defender Jarman Impey, "
        "31, went missing after a boat capsized on the Murray River on "
        "December 28, and was confirmed dead the next day.' / 'Tributes "
        "poured in after Clint Eastwood died on December 22 at age 96.' "
        "If the headlines do not explain it, reply exactly UNKNOWN.\n\n"
        + ("\nBackground: " + context[:600] if context else "")
        + "\n\nHeadlines:\n"
        + "\n".join(f"- {h['title']} ({h['pub']})" for h in headlines))
    for model in ("@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                  "@cf/meta/llama-3.1-8b-instruct"):
        try:
            req = urllib.request.Request(
                f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model}",
                data=json.dumps({"messages": [{"role": "user", "content": prompt}],
                                 "max_tokens": 200}).encode(),
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                text = (json.load(r).get("result", {}).get("response") or "").strip()
            if text and text.upper() != "UNKNOWN" and len(text) > 25:
                return text.split("\n")[0].strip()
        except Exception:
            continue
    return ""


def find_why(record, d):
    """Reason for the spike. Layered so blank is the last resort:
    model sentence from headlines -> cleaned headline -> death rule."""
    headlines = fetch_headlines(record["winner"], d)
    if headlines:
        sentence = cf_ai_sentence(record["winner"], d, headlines, record.get('description','') + '. ' + record.get('extract',''))
        if sentence:
            return sentence, headlines[0]["link"]
        title = re.sub(r"\s+-\s+[^-]+$", "", headlines[0]["title"]).strip()
        if len(title) > 25:
            return title.rstrip(".") + ".", headlines[0]["link"]
    desc = record.get("description", "")
    if re.search(rf"[-–—]\s*{d.year}\)?$", desc.strip()):
        return (f"{record['winner']} died in {d.year}, drawing tributes and "
                f"renewed attention to their work.",
                f"https://en.wikipedia.org/wiki/{record['title']}")
    return "", ""

def compute(d):
    articles = top_articles(d)
    humans = people_filter([a["article"] for a in articles])
    candidates = []
    for a in articles:
        if a["article"] not in humans:
            continue
        base = baseline_median(a["article"], d)
        if base is None or base <= 0:
            continue
        candidates.append({
            "title": a["article"],
            "name": __import__("re").sub(r"\s*\(.*\)$", "", a["article"].replace("_", " ")),
            "views": a["views"],
            "baseline": round(base),
            "spike": round(a["views"] / base, 1),
            "extra_views": a["views"] - round(base),
        })
        time.sleep(0.3)
        if len(candidates) >= 12:
            break
    if not candidates:
        raise RuntimeError(f"no people candidates for {d} (Wikipedia returned none)")
    candidates.sort(key=lambda c: c["extra_views"], reverse=True)
    top5 = candidates[:5]
    for c in top5:
        c.update(summary(c["title"]))
        mentions = gdelt_mentions(c["name"], d)
        if mentions is not None:
            c["gdelt_mentions"] = mentions
        time.sleep(0.3)
    winner = top5[0]
    record = {
        "date": d.isoformat(),
        "winner": winner["name"],
        "title": winner["title"],
        "views": winner["views"],
        "baseline": winner["baseline"],
        "spike": winner["spike"],
        "why": "",
        "why_source": "",
        "photo": winner.get("photo_original") or winner.get("photo", ""),
        "description": winner.get("description", ""),
        "extract": winner.get("extract", ""),
        "top5": top5,
        "sources": ["wikipedia-pageviews"] + (["gdelt"] if "gdelt_mentions" in winner else []),
        "seed": False,
    }
    record["why"], record["why_source"] = find_why(record, d)
    print(f"generated why: {record['why'] or '(blank)'}")
    record["category"], record["sentiment"] = classify(record)
    return record


def main():
    DATA.parent.mkdir(parents=True, exist_ok=True)
    days = json.loads(DATA.read_text()) if DATA.exists() else []
    existing = {x["date"]: x for x in days}
    if len(sys.argv) > 1:
        targets = [date.fromisoformat(sys.argv[1])]
    else:
        # Verdict drops 01:00 America/Los_Angeles for the day that just
        # ended there (01:00 Dec 27 SF -> Dec 26). The cron fires 12:47
        # SF, just before the drop; compute every missing day up to the
        # target so a delayed/skipped run never leaves a gap.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_sf = datetime.now(ZoneInfo("America/Los_Angeles"))
        target = now_sf.date() - timedelta(days=1)
        latest = max((date.fromisoformat(x) for x in existing), default=target)
        targets, d = [], latest + timedelta(days=1)
        while d <= target:
            targets.append(d); d += timedelta(days=1)
        if not targets:
            targets = [target]  # already current; recompute is idempotent
    overrides = {}
    ov = ROOT / "data" / "why-overrides.json"
    if ov.exists():
        overrides = json.loads(ov.read_text())
    for ds, ovr in overrides.items():  # backfill researched reasons
        if ds in existing:
            existing[ds].update(ovr)
    for d in targets:
        record = compute(d)
        if d.isoformat() in existing:  # keep any hand-written why
            for k in ("why", "why_source", "category", "sentiment"):
                record[k] = existing[d.isoformat()].get(k, "") or record[k]
        if d.isoformat() in overrides:  # researched reasons win
            record.update(overrides[d.isoformat()])
        existing[d.isoformat()] = record
        print(f"{record['date']}: {record['winner']} — {record['views']:,} views, "
              f"{record['spike']}x usual")
        print(f"why: {record.get('why') or '(blank)'}")
    DATA.write_text(json.dumps(sorted(existing.values(), key=lambda x: x["date"]),
                               indent=1, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
