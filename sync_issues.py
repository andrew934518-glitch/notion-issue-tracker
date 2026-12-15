import os
import re
import time
import json
import feedparser
import requests
import trafilatura
from collections import defaultdict
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

NOTION_TOKEN = os.environ["NOTION_TOKEN"].strip()
NOTION_DB_ID = os.environ["NOTION_DB_ID"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()

PER_SECTOR_LIMIT = 1     # 섹터당 하루 최대 적재 개수
MIN_SCORE_THRESHOLD = 18.0  # 저품질 기사 강제 적재 방지용 최소 점수 하한선

# (RSS URL, 기본 귀속 섹터, 신뢰도 등급, 기본 가중치)
SECTOR_FEEDS = [
    # 1. 사이버보안/양자
    ("https://www.cisa.gov/cybersecurity-advisories/all.xml", "사이버보안/양자", "1등급(공시/정부기관)", 60.0),
    ("https://www.bleepingcomputer.com/feed/", "사이버보안/양자", "2등급(전문매체)", 22.0),
    ("https://feeds.feedburner.com/TheHackersNews", "사이버보안/양자", "2등급(전문매체)", 22.0),
    # 2. AI/반도체
    ("https://feeds.arstechnica.com/arstechnica/technology-lab", "AI/반도체", "2등급(전문매체)", 22.0),
    # 3. 전력망/산업재
    ("https://www.utilitydive.com/feeds/news/", "전력망/산업재", "2등급(전문매체)", 25.0),
    ("https://www.supplychaindive.com/feeds/news/", "전력망/산업재", "2등급(전문매체)", 25.0),
    # 4. 에너지/원자재
    ("https://oilprice.com/rss/main", "에너지/원자재", "2등급(전문매체)", 25.0),
    # 5. 헬스케어/바이오
    ("https://www.fiercebiotech.com/rss/xml", "헬스케어/바이오", "2등급(전문매체)", 25.0),
    # 6. 금융/매크로
    ("https://www.cnbc.com/id/10000664/device/rss/rss.html", "금융/매크로", "2등급(전문매체)", 22.0),
]

SECTOR_KEYWORDS = {
    "사이버보안/양자": ["breach", "hack", "cyber", "ransomware", "zero-day", "vulnerability", "air-gap", "quantum", "encryption", "security"],
    "AI/반도체": ["ai", "gpu", "semiconductor", "chip", "foundry", "data center", "llm", "compute", "hpc", "nvidia", "tsmc"],
    "전력망/산업재": ["grid", "transformer", "power", "utility", "transmission", "nuclear", "supply chain", "defense", "robotics", "manufacturing"],
    "에너지/원자재": ["oil", "gas", "drilling", "opec", "lng", "uranium", "copper", "lithium", "refinery", "pipeline", "energy"],
    "헬스케어/바이오": ["fda", "clinical", "trial", "drug", "biotech", "pharma", "oncology", "obesity", "glp-1", "approval"],
    "금융/매크로": ["fed", "rate", "inflation", "treasury", "yield", "bank", "credit", "liquidity", "tariff", "central bank"],
}

STOPWORDS = {
    "the", "a", "an", "to", "for", "of", "in", "on", "and", "with",
    "is", "are", "as", "by", "new", "how", "why", "what", "from", "after"
}

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def tokenize(text: str) -> set:
    words = re.findall(r"[a-z0-9]{3,}", text.lower())
    return {w for w in words if w not in STOPWORDS}


def classify_sector_by_keywords(text: str, default_sector: str = None) -> str:
    lowered = text.lower()
    best_sector = default_sector
    best_hits = 0
    for sector, kws in SECTOR_KEYWORDS.items():
        hits = sum(1 for kw in kws if kw in lowered)
        if hits > best_hits:
            best_hits = hits
            best_sector = sector
    return best_sector


def get_hours_old(entry, default_hours: float = 12.0) -> float:
    now = datetime.now(timezone.utc)
    for field in ("published", "updated"):
        raw = entry.get(field)
        if raw:
            try:
                dt = parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                diff = (now - dt).total_seconds() / 3600.0
                return max(0.5, min(diff, 72.0))
            except Exception:
                pass
    return default_hours


def fetch_hacker_news_candidates() -> list:
    cutoff_ts = int(time.time()) - (36 * 3600)
    url = (
        "https://hn.algolia.com/api/v1/search"
        f"?tags=story&numericFilters=created_at_i>{cutoff_ts},points>=40&hitsPerPage=60"
    )
    candidates = []
    try:
        res = requests.get(url, headers=HTTP_HEADERS, timeout=15)
        res.raise_for_status()
        now_ts = time.time()
        for hit in res.json().get("hits", []):
            title = (hit.get("title") or "").strip()
            story_url = (hit.get("url") or "").strip()
            if not story_url:
                story_url = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
            if not title:
                continue

            matched_sector = classify_sector_by_keywords(title, default_sector=None)
            if not matched_sector:
                continue

            created_at = hit.get("created_at_i", now_ts - 43200)
            hours_old = max(0.5, (now_ts - created_at) / 3600.0)
            points = float(hit.get("points") or 0)
            comments = float(hit.get("num_comments") or 0)

            candidates.append({
                "url": story_url,
                "title": title,
                "summary": title,
                "sector": matched_sector,
                "trust_level": "2등급(전문매체)",
                "tier_bonus": 15.0,
                "hn_points": points,
                "hn_comments": comments,
                "hours_old": hours_old,
                "tokens": tokenize(title),
                "cluster_count": 1,
            })
    except Exception as e:
        print(f"[HN Fetch Warning] {e}")
    return candidates


def fetch_rss_candidates() -> list:
    candidates = []
    for feed_url, default_sector, trust_level, tier_bonus in SECTOR_FEEDS:
        try:
            feed_res = requests.get(feed_url, headers=HTTP_HEADERS, timeout=15)
            feed_res.raise_for_status()
            feed = feedparser.parse(feed_res.content)
        except Exception as e:
            print(f"[Feed Error] {feed_url}: {e}")
            continue

        for entry in feed.entries[:12]:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            summary = entry.get("summary", "")
            if not link or not title:
                continue

            hours_old = get_hours_old(entry)
            if hours_old > 36.0:
                continue

            text_blob = f"{title} {summary}"
            sector = classify_sector_by_keywords(text_blob, default_sector=default_sector)

            candidates.append({
                "url": link,
                "title": title,
                "summary": summary,
                "sector": sector,
                "trust_level": trust_level,
                "tier_bonus": tier_bonus,
                "hn_points": 0.0,
                "hn_comments": 0.0,
                "hours_old": hours_old,
                "tokens": tokenize(title),
                "cluster_count": 1,
            })
    return candidates


def group_and_rank_by_sector(candidates: list) -> dict:
    by_url = {}
    for item in candidates:
        u = item["url"]
        if u in by_url:
            by_url[u]["hn_points"] = max(by_url[u]["hn_points"], item["hn_points"])
            by_url[u]["hn_comments"] = max(by_url[u]["hn_comments"], item["hn_comments"])
            by_url[u]["tier_bonus"] = max(by_url[u]["tier_bonus"], item["tier_bonus"])
            if "1등급" in item["trust_level"]:
                by_url[u]["trust_level"] = item["trust_level"]
        else:
            by_url[u] = item

    unique_items = list(by_url.values())
    for item in unique_items:
        engagement = item["hn_points"] + (item["hn_comments"] * 2.0)
        velocity = engagement / ((item["hours_old"] + 2.0) ** 1.15)
        item["base_score"] = velocity + item["tier_bonus"]

    unique_items.sort(key=lambda x: x["base_score"], reverse=True)

    clustered = []
    for item in unique_items:
        merged = False
        for rep in clustered:
            union = rep["tokens"] | item["tokens"]
            if not union:
                continue
            jaccard = len(rep["tokens"] & item["tokens"]) / len(union)
            if jaccard >= 0.40:
                rep["cluster_count"] += 1
                merged = True
                break
        if not merged:
            clustered.append(item)

    sector_buckets = defaultdict(list)
    for item in clustered:
        diffusion_bonus = (item["cluster_count"] - 1) * 25.0
        item["score"] = round(item["base_score"] + diffusion_bonus, 1)
        if item["score"] >= MIN_SCORE_THRESHOLD:
            sector_buckets[item["sector"]].append(item)

    for sector in sector_buckets:
        sector_buckets[sector].sort(key=lambda x: x["score"], reverse=True)

    return sector_buckets


def is_duplicate_in_notion(url: str) -> bool:
    query_url = f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query"
    payload = {"filter": {"property": "원본 URL", "url": {"equals": url}}}
    res = requests.post(query_url, headers=NOTION_HEADERS, json=payload, timeout=15)
    if res.status_code != 200:
        print(f"[Notion Query Error] {res.status_code}: {res.text}")
        res.raise_for_status()
    return len(res.json().get("results", [])) > 0


def extract_full_text(url: str, fallback: str) -> str:
    try:
        downloaded = trafilatura.fetch_url(url)
