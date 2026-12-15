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

PER_SECTOR_LIMIT = 1
MIN_SCORE_THRESHOLD = 18.0

SECTOR_FEEDS = [
    ("https://www.cisa.gov/cybersecurity-advisories/all.xml", "사이버보안/양자", "1등급(공시/정부기관)", 60.0),
    ("https://www.bleepingcomputer.com/feed/", "사이버보안/양자", "2등급(전문매체)", 22.0),
    ("https://feeds.feedburner.com/TheHackersNews", "사이버보안/양자", "2등급(전문매체)", 22.0),
    ("https://feeds.arstechnica.com/arstechnica/technology-lab", "AI/반도체", "2등급(전문매체)", 22.0),
    ("https://www.utilitydive.com/feeds/news/", "전력망/산업재", "2등급(전문매체)", 25.0),
    ("https://www.supplychaindive.com/feeds/news/", "전력망/산업재", "2등급(전문매체)", 25.0),
    ("https://oilprice.com/rss/main", "에너지/원자재", "2등급(전문매체)", 25.0),
    ("https://www.fiercebiotech.com/rss/xml", "헬스케어/바이오", "2등급(전문매체)", 25.0),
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
