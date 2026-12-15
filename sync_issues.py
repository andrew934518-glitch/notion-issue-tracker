import os
import re
import time
import json
import feedparser
import requests
import trafilatura
from collections import defaultdict
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone

NOTION_TOKEN = os.environ["NOTION_TOKEN"].strip()
RAW_DB_ID = os.environ["NOTION_DB_ID"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()

# 선택 사항: GitHub Secrets에 등록된 경우에만 텔레그램 모닝 브리핑 발송
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

db_match = re.search(r"([0-9a-fA-F]{32})", RAW_DB_ID.replace("-", ""))
NOTION_DB_ID = db_match.group(1) if db_match else RAW_DB_ID

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
PER_SECTOR_LIMIT = 1
MIN_SCORE_THRESHOLD = 18.0
DEDUP_LOOKBACK_DAYS = 5

SECTOR_FEEDS = [
    # 1. 사이버보안/양자 (1등급: CISA)
    ("https://www.cisa.gov/cybersecurity-advisories/all.xml", "사이버보안/양자", "1등급(공시/정부기관)", 60.0),
    ("https://www.bleepingcomputer.com/feed/", "사이버보안/양자", "2등급(전문매체)", 22.0),
    ("https://feeds.feedburner.com/TheHackersNews", "사이버보안/양자", "2등급(전문매체)", 22.0),
    ("https://news.google.com/rss/search?q=(post-quantum+OR+PQC+OR+zero-trust)+cybersecurity+when:2d&hl=en-US&gl=US&ceid=US:en", "사이버보안/양자", "2등급(전문매체)", 23.0),

    # 2. AI/반도체
    ("https://feeds.arstechnica.com/arstechnica/technology-lab", "AI/반도체", "2등급(전문매체)", 22.0),
    ("https://news.google.com/rss/search?q=(hyperscaler+CapEx+OR+AI+data+center+OR+HBM+foundry)+when:2d&hl=en-US&gl=US&ceid=US:en", "AI/반도체", "2등급(전문매체)", 23.0),

    # 3. 전력망/산업재 (1등급: 미국 에너지부 DOE)
    ("https://www.energy.gov/rss/articles.xml", "전력망/산업재", "1등급(공시/정부기관)", 60.0),
    ("https://www.utilitydive.com/feeds/news/", "전력망/산업재", "2등급(전문매체)", 25.0),
    ("https://www.supplychaindive.com/feeds/news/", "전력망/산업재", "2등급(전문매체)", 25.0),
    ("https://news.google.com/rss/search?q=(transformer+OR+HVDC+OR+substation)+power+grid+when:2d&hl=en-US&gl=US&ceid=US:en", "전력망/산업재", "2등급(전문매체)", 23.0),

    # 4. 에너지/원자재 (1등급: 미국 에너지정보청 EIA)
    ("https://www.eia.gov/rss/todayinenergy.xml", "에너지/원자재", "1등급(공시/정부기관)", 60.0),
    ("https://oilprice.com/rss/main", "에너지/원자재", "2등급(전문매체)", 25.0),
    ("https://news.google.com/rss/search?q=(uranium+OR+copper+supply+OR+LNG+export)+energy+when:2d&hl=en-US&gl=US&ceid=US:en", "에너지/원자재", "2등급(전문매체)", 23.0),

    # 5. 헬스케어/바이오 (1등급: 미국 식품의약국 FDA)
    ("https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml", "헬스케어/바이오", "1등급(공시/정부기관)", 60.0),
    ("https://www.biopharmadive.com/feeds/news/", "헬스케어/바이오", "2등급(전문매체)", 25.0),

    # 6. 금융/매크로 (1등급: 미국 연방준비제도 Fed)
    ("https://www.federalreserve.gov/feeds/press_all.xml", "금융/매크로", "1등급(공시/정부기관)", 60.0),
    ("https://www.cnbc.com/id/10000664/device/rss/rss.html", "금융/매크로", "2등급(전문매체)", 22.0),
]

SECTOR_KEYWORDS = {
    "사이버보안/양자": ["breach", "hack", "cyber", "ransomware", "zero-day", "vulnerability", "air-gap", "quantum", "post-quantum", "encryption", "security"],
    "AI/반도체": ["ai", "gpu", "semiconductor", "chip", "foundry", "data center", "hyperscaler", "hbm", "llm", "compute", "hpc", "nvidia", "tsmc"],
    "전력망/산업재": ["grid", "transformer", "hvdc", "substation", "power", "utility", "transmission", "nuclear", "supply chain", "defense", "robotics", "manufacturing"],
    "에너지/원자재": ["oil", "gas", "drilling", "opec", "lng", "uranium", "copper", "lithium", "refinery", "pipeline", "energy", "crude"],
    "헬스케어/바이오": ["fda", "clinical", "trial", "drug", "biotech", "pharma", "oncology", "obesity", "glp-1", "approval", "therapy"],
    "금융/매크로": ["fed", "fomc", "rate", "inflation", "treasury", "yield", "bank", "credit", "liquidity", "tariff", "central bank", "reserve"],
}

COMPILED_SECTOR_PATTERNS = {
    sector: [re.compile(rf"\b{re.escape(kw)}\b") for kw in kws]
    for sector, kws in SECTOR_KEYWORDS.items()
}

STOPWORDS = {
    "the", "a", "an", "to", "for", "of", "in", "on", "and", "with",
    "is", "are", "as", "by", "new", "how", "why", "what", "from", "after",
    "says", "report", "news", "update", "market", "global", "million", "billion"
}

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def verify_notion_connection():
    url = f"https://api.notion.com/v1/databases/{NOTION_DB_ID}"
    res = requests.get(url, headers=NOTION_HEADERS, timeout=15)
    if res.status_code != 200:
        print(f"[Notion DB Verify Error] {res.status_code}: {res.text}")
        res.raise_for_status()
    props = list(res.json().get("properties", {}).keys())
    print(f"[Notion DB Connected] Properties: {props}")


def tokenize(text: str) -> set:
    words = re.findall(r"[a-z0-9]{3,}", text.lower())
    return {w for w in words if w not in STOPWORDS}


def extract_entity_tokens(text: str) -> set:
    raw = re.findall(r"\b(?:[A-Z][a-zA-Z0-9-]{2,}|[A-Z0-9]{2,}|\d{3,})\b", text)
    ignore = {"THE", "AND", "FOR", "WITH", "NEW", "CEO", "CFO", "USA", "API", "RSS", "FDA", "EIA", "DOE", "FED"}
    return {tok.lower() for tok in raw if tok.upper() not in ignore}


def load_recent_notion_context(days: int = DEDUP_LOOKBACK_DAYS) -> tuple:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    query_url = f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query"
    payload = {
        "filter": {"property": "수집일시", "date": {"on_or_after": cutoff}},
        "page_size": 100,
    }
    res = requests.post(query_url, headers=NOTION_HEADERS, json=payload, timeout=15)
    if res.status_code != 200:
        print(f"[Recent Notion Query Warning] {res.status_code}: {res.text}")
        return set(), []

    recent_urls = set()
    recent_entity_sets = []
    for page in res.json().get("results", []):
        props = page.get("properties", {})
        url_val = props.get("원본 URL", {}).get("url")
        if url_val:
            recent_urls.add(url_val.strip())

        title_arr = props.get("제목", {}).get("title", [])
        fact_arr = props.get("사실 요약 (Fact)", {}).get("rich_text", [])
        combined_text = (
            "".join(t.get("plain_text", "") for t in title_arr)
            + " "
            + "".join(t.get("plain_text", "") for t in fact_arr)
        )
        entities = extract_entity_tokens(combined_text)
        if entities:
            recent_entity_sets.append(entities)

    print(f"[Dedup Cache Loaded] Recent URLs: {len(recent_urls)}, Entity Profiles: {len(recent_entity_sets)}")
    return recent_urls, recent_entity_sets


def is_duplicate_issue(url: str, title: str, recent_urls: set, recent_entity_sets: list) -> bool:
    if url in recent_urls:
        return True

    candidate_entities = extract_entity_tokens(title)
    if len(candidate_entities) >= 2:
        for past_entities in recent_entity_sets:
            overlap = candidate_entities & past_entities
            if len(overlap) >= 2:
                jaccard = len(overlap) / len(candidate_entities | past_entities)
                if jaccard >= 0.30:
                    return True

    query_url = f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query"
    payload = {"filter": {"property": "원본 URL", "url": {"equals": url}}}
    res = requests.post(query_url, headers=NOTION_HEADERS, json=payload, timeout=15)
    if res.status_code == 200 and len(res.json().get("results", [])) > 0:
        return True
    return False


def count_keyword_hits(text: str, sector: str) -> int:
    lowered = text.lower()
    patterns = COMPILED_SECTOR_PATTERNS.get(sector, [])
    return sum(1 for pat in patterns if pat.search(lowered))


def classify_sector_by_keywords(text: str, default_sector: str = None) -> str:
    lowered = text.lower()
    best_sector = default_sector
    best_hits = 0
    for sector, patterns in COMPILED_SECTOR_PATTERNS.items():
        hits = sum(1 for pat in patterns if pat.search(lowered))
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
            # 1등급 정부기관 피드는 단순 행정 공지를 배제하기 위해 핵심 키워드 1개 이상 일치 필수
            if "1등급" in trust_level and count_keyword_hits(text_blob, default_sector) == 0:
                continue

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


def extract_full_text(url: str, fallback: str) -> str:
    try:
        downloaded = trafilatura.fetch_url(url)
        if downloaded:
            extracted = trafilatura.extract(downloaded, include_comments=False, include_tables=False)
            if extracted and len(extracted) > 200:
                return extracted[:4000]
    except Exception as e:
        print(f"[Extract Warning] {url}: {e}")
    clean_fallback = re.sub(r"<[^>]+>", " ", fallback)
    return clean_fallback[:2000]


def normalize_text_field(value) -> str:
    if isinstance(value, list):
        return "\n".join(str(v) for v in value)
    return str(value or "")


def build_chart_url(raw_ticker: str) -> str:
    cleaned = re.sub(r"[^A-Z0-9.-]", "", raw_ticker.strip().upper())
    if not cleaned:
        return ""
    # 한국 6자리 종목코드 처리 (예: 005930 또는 005930.KS -> KRX-005930)
    kr_match = re.match(r"^(\d{6})(?:\.(?:KS|KQ))?$", cleaned)
    if kr_match:
        return f"https://www.tradingview.com/symbols/KRX-{kr_match.group(1)}/"
    # 미국·글로벌 티커 처리 (클래스 주식 점(.)은 하이픈(-)으로 변환)
    tv_symbol = cleaned.replace(".", "-")
    return f"https://www.tradingview.com/symbols/{tv_symbol}/"


def normalize_ticker_items(raw_list) -> list:
    if not isinstance(raw_list, list):
        return []
    invalid_tokens = {"", "NONE", "N/A", "NULL", "없음", "해당없음"}
    normalized = []
    seen = set()
    for entry in raw_list[:3]:
        if not isinstance(entry, dict):
            continue
        raw_t = str(entry.get("ticker", "")).strip().upper()
        clean_t = re.sub(r"[^A-Z0-9.-]", "", raw_t)
        name = str(entry.get("name", "")).strip()
        if not clean_t or clean_t in invalid_tokens or len(clean_t) > 12:
            continue
        if clean_t in seen:
            continue
        chart_url = build_chart_url(clean_t)
        if not chart_url:
            continue
        seen.add(clean_t)
        label = f"{clean_t}({name})" if name else clean_t
        normalized.append({"ticker": clean_t, "label": label, "url": chart_url})
    return normalized


def build_ticker_outputs(direct_raw, related_raw) -> tuple:
    direct_items = normalize_ticker_items(direct_raw)
    related_items = normalize_ticker_items(related_raw)

    if not direct_items and not related_items:
        plain = "매크로/비상장"
        rich_text = [{"type": "text", "text": {"content": plain}}]
        return rich_text, plain

    rich_text = []
    plain_parts = []

    if direct_items:
        rich_text.append({"type": "text", "text": {"content": "[직접] "}})
        for idx, item in enumerate(direct_items):
            if idx > 0:
                rich_text.append({"type": "text", "text": {"content": ", "}})
            rich_text.append({
                "type": "text",
                "text": {"content": item["label"], "link": {"url": item["url"]}},
            })
        plain_parts.append("[직접] " + ", ".join(i["label"] for i in direct_items))

    if related_items:
        prefix = " / [연관] " if direct_items else "[연관] "
        rich_text.append({"type": "text", "text": {"content": prefix}})
        for idx, item in enumerate(related_items):
            if idx > 0:
                rich_text.append({"type": "text", "text": {"content": ", "}})
            rich_text.append({
                "type": "text",
                "text": {"content": item["label"], "link": {"url": item["url"]}},
            })
        plain_parts.append("[연관] " + ", ".join(i["label"] for i in related_items))

    return rich_text, " / ".join(plain_parts)


def analyze_issue(title: str, body: str, assigned_sector: str) -> dict:
    prompt = f"""
다음 산업·기술·금융 뉴스를 기관 투자 리서치 관점에서 분석해 JSON으로 반환하라.
배정 섹터 참고: {assigned_sector}
단순 소비자 제품 리뷰, 가십, 일상 시황 중계는 is_relevant를 false로 설정하라.
원문에 확인된 객관적 사실과 추론된 투자 논리를 엄격히 구분하라.
티커 추출 시 비상장 스타트업이나 동명이인 기업에 잘못된 티커를 절대 부여하지 말고, 확실한 상장사만 객체 배열로 반환하라.

제목: {title}
본문: {body}

출력 JSON 스키마:
{{
  "is_relevant": true,
  "ko_title": "핵심 사건과 산업적 의미를 요약한 한국어 제목 (40자 이내)",
  "direct_tickers": [
    {{"ticker": "NVDA", "name": "엔비디아"}}
  ],
  "related_tickers": [
    {{"ticker": "VRT", "name": "버티브"}},
    {{"ticker": "ETN", "name": "이튼"}}
  ],
  "fact_summary": "원문에서 확인된 객관적 사실 3줄 개조식 요약 (중요 고유명사·수치는 원문 표기 병기, 단일 문자열)",
  "catalyst_type": "수요 견인 | 공급 병목 | 규제 강제 중 택1",
  "bottleneck_node": "이 사건으로 가격 결정력이나 설비투자(CapEx) 수혜가 집중되는 구체적 밸류체인 병목 구간 (1문장)",
  "falsification_condition": "이 투자 가설을 폐기해야 하는 핵심 반대 시그널 또는 리스크 요인 (1문장)",
  "sector": "사이버보안/양자 | AI/반도체 | 전력망/산업재 | 에너지/원자재 | 헬스케어/바이오 | 금융/매크로 | 기타 중 택1"
}}
"""
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }

    last_error = None
    for model_name in GEMINI_MODELS:
        endpoint = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={GEMINI_API_KEY}"
        )
        for attempt in range(2):
            res = requests.post(endpoint, json=payload, timeout=30)
            if res.status_code == 200:
                raw_text = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text)
                parsed = json.loads(raw_text)
                if isinstance(parsed, list):
                    parsed = parsed[0]

                ko_title = normalize_text_field(parsed.get("ko_title", title))
                tickers_rich_text, tickers_plain = build_ticker_outputs(
                    parsed.get("direct_tickers", []),
                    parsed.get("related_tickers", []),
                )
                fact_summary = normalize_text_field(parsed.get("fact_summary", ""))
                catalyst = normalize_text_field(parsed.get("catalyst_type", "수요 견인"))
                bottleneck = normalize_text_field(parsed.get("bottleneck_node", ""))
                falsification = normalize_text_field(parsed.get("falsification_condition", ""))

                structured_thesis = (
                    f"[카탈리스트] {catalyst}\n"
                    f"[병목 노드] {bottleneck}\n"
                    f"[반증 조건] {falsification}"
                )
                return {
                    "is_relevant": bool(parsed.get("is_relevant", True)),
                    "ko_title": ko_title,
                    "tickers_rich_text": tickers_rich_text,
                    "tickers_plain": tickers_plain,
                    "fact_summary": fact_summary,
                    "second_order_thesis": structured_thesis,
                    "sector": parsed.get("sector", assigned_sector),
                }
            if res.status_code in (429, 503) and attempt == 0:
                time.sleep(2.5)
                continue
            print(f"[Gemini API Error | {model_name}] {res.status_code}: {res.text}")
            last_error = res
            break

    last_error.raise_for_status()


def push_to_notion(data: dict, item: dict) -> str:
    allowed_sectors = {
        "사이버보안/양자", "AI/반도체", "전력망/산업재",
        "에너지/원자재", "헬스케어/바이오", "금융/매크로", "기타"
    }
    sector = data.get("sector") if data.get("sector") in allowed_sectors else item["sector"]

    payload = {
        "parent": {"database_id": NOTION_DB_ID},
        "properties": {
            "제목": {"title": [{"text": {"content": data["ko_title"][:100]}}]},
            "관련 티커": {"rich_text": data["tickers_rich_text"]},
            "관심도 점수": {"number": item["score"]},
            "사실 요약 (Fact)": {"rich_text": [{"text": {"content": data["fact_summary"][:1900]}}]},
            "2차 수혜 가설 (Thesis)": {"rich_text": [{"text": {"content": data["second_order_thesis"][:1900]}}]},
            "섹터/테마": {"select": {"name": sector}},
            "신뢰도 등급": {"select": {"name": item["trust_level"]}},
            "원본 URL": {"url": item["url"]},
            "수집일시": {"date": {"start": datetime.now(timezone.utc).strftime("%Y-%m-%d")}},
        },
        "children": [
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": [{"text": {"content": "1. 관련 상장사 및 차트 링크 (Tickers)"}}]},
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": data["tickers_rich_text"]},
            },
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": [{"text": {"content": "2. 검증된 사실 요약 (Fact)"}}]},
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"text": {"content": data["fact_summary"][:1900]}}]},
            },
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": [{"text": {"content": "3. 기관형 투자 메모 (Thesis & Falsification)"}}]},
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"text": {"content": data["second_order_thesis"][:1900]}}]},
            },
        ],
    }
    res = requests.post("https://api.notion.com/v1/pages", headers=NOTION_HEADERS, json=payload, timeout=15)
    if res.status_code != 200:
        print(f"[Notion Insert Error] {res.status_code}: {res.text}")
        res.raise_for_status()
    return res.json().get("url", "")


def send_telegram_briefing(added_records: list):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID or not added_records:
        return

    today_kst = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y-%m-%d")
    lines = [f"[모닝 섹터 이슈 브리핑 | {today_kst}]", ""]
    for rec in added_records:
        lines.append(f"• [{rec['sector']}] {rec['ko_title']}")
        lines.append(f"  티커: {rec['tickers']} | 점수: {rec['score']}")
        if rec["notion_url"]:
            lines.append(f"  노션: {rec['notion_url']}")

    endpoint = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": "\n".join(lines)[:4000],
        "disable_web_page_preview": True,
    }
    try:
        res = requests.post(endpoint, json=payload, timeout=15)
        if res.status_code == 200:
            print("[Telegram Briefing Sent]")
        else:
            print(f"[Telegram Warning] {res.status_code}: {res.text}")
    except Exception as e:
        print(f"[Telegram Error] {e}")


def run():
    verify_notion_connection()
    recent_urls, recent_entity_sets = load_recent_notion_context()
    raw_candidates = fetch_hacker_news_candidates() + fetch_rss_candidates()
    sector_buckets = group_and_rank_by_sector(raw_candidates)

    added_records = []
    for sector, items in sector_buckets.items():
        sector_added = 0
        for item in items:
            if sector_added >= PER_SECTOR_LIMIT:
                break
            try:
                if is_duplicate_issue(item["url"], item["title"], recent_urls, recent_entity_sets):
                    print(f"[{sector} | Skipped Duplicate] {item['title']}")
                    continue
                full_body = extract_full_text(item["url"], item["summary"])
                analyzed = analyze_issue(item["title"], full_body, sector)
                if not analyzed.get("is_relevant", True):
                    print(f"[{sector} | Skipped Irrelevant] {item['title']}")
                    continue

                notion_url = push_to_notion(analyzed, item)
                recent_urls.add(item["url"])
                new_entities = extract_entity_tokens(f"{item['title']} {analyzed['fact_summary']}")
                if new_entities:
                    recent_entity_sets.append(new_entities)

                sector_added += 1
                added_records.append({
                    "sector": sector,
                    "ko_title": analyzed["ko_title"],
                    "tickers": analyzed["tickers_plain"],
                    "score": item["score"],
                    "notion_url": notion_url,
                })
                print(f"[{sector} Top 1 | Score {item['score']}] {analyzed['ko_title']} -> {analyzed['tickers_plain']}")
                time.sleep(0.4)
            except Exception as e:
                print(f"[{sector} | Item Error] {item['url']}: {e}")
                continue

    send_telegram_briefing(added_records)
    print(f"Sync completed. Total sector leaders added: {len(added_records)}")


if __name__ == "__main__":
    run()
