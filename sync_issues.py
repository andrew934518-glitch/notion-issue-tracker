import os
import re
import time
import json
import feedparser
import requests
import trafilatura
from datetime import datetime, timezone

NOTION_TOKEN = os.environ["NOTION_TOKEN"].strip()
NOTION_DB_ID = os.environ["NOTION_DB_ID"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()

RSS_FEEDS = [
    ("https://www.cisa.gov/cybersecurity-advisories/all.xml", "1등급(공시/정부기관)"),
    ("https://www.bleepingcomputer.com/feed/", "2등급(전문매체)"),
    ("https://feeds.feedburner.com/TheHackersNews", "2등급(전문매체)"),
    ("https://krebsonsecurity.com/feed/", "2등급(전문매체)"),
    ("https://feeds.arstechnica.com/arstechnica/technology-lab", "2등급(전문매체)"),
]

KEYWORDS = [
    "breach", "hack", "cyber", "ransomware", "zero-day", "vulnerability",
    "air-gap", "analog", "legacy", "security", "infrastructure", "supply chain",
    "quantum", "encryption", "chip", "data center", "power", "grid"
]

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def is_duplicate(url: str) -> bool:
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


def analyze_issue(title: str, body: str) -> dict:
    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    )
    prompt = f"""
다음 IT·사이버보안·산업 뉴스를 기관 투자 리서치 관점에서 분석해 JSON으로 반환하라.
단순 소비자 제품 리뷰, 게임, 가십성 기사는 is_relevant를 false로 설정하라.
반드시 원문에 명시된 객관적 사실과 추론된 2차 투자 가설을 엄격히 구분하고, 근거 없는 개별 종목명 단정은 피하라.

제목: {title}
본문: {body}

출력 JSON 스키마:
{{
  "is_relevant": true,
  "ko_title": "핵심 사건과 산업적 의미를 요약한 한국어 제목 (40자 이내)",
  "fact_summary": "원문에서 확인된 객관적 사실 3줄 개조식 요약",
  "second_order_thesis": "이 사건으로 반사이익, 예산 증액, 대체 기술(물리보안·망분리·구형 인프라 등) 수요가 발생할 2차 밸류체인 가설",
  "sector": "사이버보안 | AI인프라 | 물리보안/대체재 | 공급망 | 기타 중 택1"
}}
"""
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    res = requests.post(endpoint, json=payload, timeout=30)
    if res.status_code != 200:
        print(f"[Gemini API Error] {res.status_code}: {res.text}")
        res.raise_for_status()
    raw_text = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    parsed = json.loads(raw_text)
    if isinstance(parsed, list):
        parsed = parsed[0]
    return parsed


def push_to_notion(data: dict, url: str, trust_level: str):
    allowed_sectors = {"사이버보안", "AI인프라", "물리보안/대체재", "공급망", "기타"}
    sector = data.get("sector") if data.get("sector") in allowed_sectors else "기타"

    payload = {
        "parent": {"database_id": NOTION_DB_ID},
        "properties": {
            "제목": {"title": [{"text": {"content": data["ko_title"][:100]}}]},
            "사실 요약 (Fact)": {"rich_text": [{"text": {"content": data["fact_summary"][:1900]}}]},
            "2차 수혜 가설 (Thesis)": {"rich_text": [{"text": {"content": data["second_order_thesis"][:1900]}}]},
            "섹터/테마": {"select": {"name": sector}},
            "신뢰도 등급": {"select": {"name": trust_level}},
            "원본 URL": {"url": url},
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
    inserted_count = 0
    for feed_url, trust_level in RSS_FEEDS:
        try:
            feed_res = requests.get(feed_url, headers=HTTP_HEADERS, timeout=15)
            feed_res.raise_for_status()
            feed = feedparser.parse(feed_res.content)
        except Exception as e:
            print(f"[Feed Error] {feed_url}: {e}")
            continue

        for entry in feed.entries[:8]:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            summary = entry.get("summary", "")
            if not link or not title:
                continue

            text_blob = f"{title} {summary}".lower()
            if not any(kw in text_blob for kw in KEYWORDS):
                continue

            try:
                if is_duplicate(link):
                    continue
                full_body = extract_full_text(link, summary)
                analyzed = analyze_issue(title, full_body)
                if not analyzed.get("is_relevant", True):
                    print(f"[Skipped Irrelevant] {title}")
                    continue
                push_to_notion(analyzed, link, trust_level)
                inserted_count += 1
                print(f"[Inserted] {analyzed['ko_title']}")
                time.sleep(0.4)
            except Exception as e:
                print(f"[Item Error] {link}: {e}")
                continue

    print(f"Sync completed. Total new issues added: {inserted_count}")


if __name__ == "__main__":
    run()
