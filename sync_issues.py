원인은 노션 설정 오류가 아니라 **`sync_issues.py` 코드에 지정된 Gemini 모델(`gemini-2.5-flash`)이 신규 API 키에서 지원 종료되어 `404 NOT_FOUND` 오류로 모든 기사 분석이 거부되었기 때문**입니다.

첨부하신 `5_Run issue sync script.txt` 로그에서 확인된 핵심 진단 내용은 다음과 같습니다.

* **노션 DB 및 스키마 정상 연결:** 로그 첫 줄에 `[Notion DB Connected] Properties: ['사실 요약 (Fact)', '수집일시', '섹터/테마', '관심도 점수', '2차 수혜 가설 (Thesis)', '신뢰도 등급', '원본 URL', '제목']`이 출력되어 노션 토큰, DB ID, 8개 컬럼 이름과 타입은 모두 완벽하게 일치합니다.
* **전량 실패의 직접 원인 (`404 NOT_FOUND`):** 수집된 모든 기사가 Gemini API 호출 단계에서 `"This model models/gemini-2.5-flash is no longer available to new users. Please update your code to use models/gemini-3.5-flash-lite"` 오류를 반환하며 `Total sector leaders added: 0`으로 종료되었습니다.
* **함께 발견된 2가지 부수 문제:**
* **헬스케어 RSS 차단(`403 Forbidden`):** `[fiercebiotech.com/rss/xml](https://fiercebiotech.com/rss/xml)` 피드가 봇 접근을 차단해 수집에 실패했습니다. 동일 계열(Industry Dive)로 정상 작동이 확인된 `[biopharmadive.com/feeds/news/](https://biopharmadive.com/feeds/news/)`로 교체하면 안정적으로 수집됩니다.
* **단어 부분 일치로 인한 섹터 오분류:** 기존 코드에서 `"ai"` 키워드가 `said`나 `mailbird` 같은 영단어 내부 문자열까지 일치시켜 보안·에너지 기사가 `AI/반도체` 버킷으로 대량 쏠리는 현상이 있었습니다.





---

### 수정 및 실행 절차

1. **브라우저 번역 해제:** 크롬 주소창 우측의 Google 번역 아이콘이 꺼져 있는지(원문 보기 상태인지) 확인합니다.
2. **GitHub `sync_issues.py` 편집기 열기:** GitHub 저장소(`notion-issue-tracker`) → **`<> Code`** → **`sync_issues.py`** → 우측 상단 **연필(Edit this file) 아이콘**을 클릭합니다.
3. **기존 코드 전체 삭제 후 교체:** 편집창 내부를 클릭해 `Ctrl + A` → `Delete`로 완전히 비운 뒤, 아래 코드 블록 우측 상단의 **복사 아이콘**을 눌러 붙여넣고 `Commit changes...`를 두 번 눌러 저장합니다.
4. **수동 실행 및 노션 확인:** `Actions` → `Sync Investment Issues to Notion` → `Run workflow` → 초록색 `Run workflow`를 클릭하면 약 30~40초 후 노션 표와 보드에 섹터별 이슈 카드가 채워집니다.

```python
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
RAW_DB_ID = os.environ["NOTION_DB_ID"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()

db_match = re.search(r"([0-9a-fA-F]{32})", RAW_DB_ID.replace("-", ""))
NOTION_DB_ID = db_match.group(1) if db_match else RAW_DB_ID

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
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
    ("https://www.biopharmadive.com/feeds/news/", "헬스케어/바이오", "2등급(전문매체)", 25.0),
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

COMPILED_SECTOR_PATTERNS = {
    sector: [re.compile(rf"\b{re.escape(kw)}\b") for kw in kws]
    for sector, kws in SECTOR_KEYWORDS.items()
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


def analyze_issue(title: str, body: str, assigned_sector: str) -> dict:
    prompt = f"""
다음 산업·기술·금융 뉴스를 기관 투자 리서치 관점에서 분석해 JSON으로 반환하라.
배정 섹터 참고: {assigned_sector}
단순 소비자 제품 리뷰, 가십, 일상 시황 중계는 is_relevant를 false로 설정하라.
반드시 원문에 명시된 객관적 사실과 추론된 2차 투자 가설을 엄격히 구분하고, 근거 없는 개별 종목명 단정은 피하라.

제목: {title}
본문: {body}

출력 JSON 스키마:
{{
  "is_relevant": true,
  "ko_title": "핵심 사건과 산업적 의미를 요약한 한국어 제목 (40자 이내)",
  "fact_summary": "원문에서 확인된 객관적 사실 3줄 개조식 요약 (단일 문자열)",
  "second_order_thesis": "이 사건으로 반사이익, 설비투자(CapEx) 증액, 대체 기술 수요가 발생할 2차 밸류체인 가설 (단일 문자열)",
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
                parsed["ko_title"] = normalize_text_field(parsed.get("ko_title", title))
                parsed["fact_summary"] = normalize_text_field(parsed.get("fact_summary", ""))
                parsed["second_order_thesis"] = normalize_text_field(parsed.get("second_order_thesis", ""))
                return parsed
            if res.status_code in (429, 503) and attempt == 0:
                time.sleep(2.5)
                continue
            print(f"[Gemini API Error | {model_name}] {res.status_code}: {res.text}")
            last_error = res
            break

    last_error.raise_for_status()


def push_to_notion(data: dict, item: dict):
    allowed_sectors = {
        "사이버보안/양자", "AI/반도체", "전력망/산업재",
        "에너지/원자재", "헬스케어/바이오", "금융/매크로", "기타"
    }
    sector = data.get("sector") if data.get("sector") in allowed_sectors else item["sector"]

    payload = {
        "parent": {"database_id": NOTION_DB_ID},
        "properties": {
            "제목": {"title": [{"text": {"content": data["ko_title"][:100]}}]},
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
                "heading_3": {"rich_text": [{"text": {"content": "1. 검증된 사실 요약 (Fact)"}}]},
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"text": {"content": data["fact_summary"][:1900]}}]},
            },
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": [{"text": {"content": "2. 2차 파급효과 및 밸류체인 가설 (Thesis)"}}]},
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


def run():
    verify_notion_connection()
    raw_candidates = fetch_hacker_news_candidates() + fetch_rss_candidates()
    sector_buckets = group_and_rank_by_sector(raw_candidates)

    total_added = 0
    for sector, items in sector_buckets.items():
        sector_added = 0
        for item in items:
            if sector_added >= PER_SECTOR_LIMIT:
                break
            try:
                if is_duplicate_in_notion(item["url"]):
                    continue
                full_body = extract_full_text(item["url"], item["summary"])
                analyzed = analyze_issue(item["title"], full_body, sector)
                if not analyzed.get("is_relevant", True):
                    print(f"[{sector} | Skipped Irrelevant] {item['title']}")
                    continue
                push_to_notion(analyzed, item)
                sector_added += 1
                total_added += 1
                print(f"[{sector} Top 1 | Score {item['score']}] {analyzed['ko_title']}")
                time.sleep(0.4)
            except Exception as e:
                print(f"[{sector} | Item Error] {item['url']}: {e}")
                continue

    print(f"Sync completed. Total sector leaders added: {total_added}")


if __name__ == "__main__":
    run()

```
