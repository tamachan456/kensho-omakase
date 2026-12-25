#!/usr/bin/env python3
"""Fetch public RSS headlines and enrich them with cautious, rule-based hints."""
from __future__ import annotations

import json
import re
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
import xml.etree.ElementTree as ET

FEEDS = [
    ("懸賞当確・新着", "https://www.ken-kaku.com/RSS/index_new.xml"),
    ("懸賞当確・おすすめ", "https://www.ken-kaku.com/RSS/index_adv.xml"),
]

# 懸賞当確のRSSはRSS 1.0形式のため、タグ名に名前空間が付く
RSS1 = "{http://purl.org/rss/1.0/}"
DC = "{http://purl.org/dc/elements/1.1/}"

# 引用符・空白・タグ記号などを含む不審なURLは採用しない
SAFE_URL = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]+")

OUT = Path(__file__).resolve().parents[1] / "data" / "prizes.json"


def clean_html(value: str) -> str:
    value = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value or "")
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def text_of(node, names):
    for name in names:
        el = node.find(name)
        if el is not None and el.text:
            return el.text.strip()
    return ""


def classify(text: str) -> str:
    for category, words in [
        ("金券", ["ギフトカード", "商品券", "QUOカード", "クオカード", "現金", "ポイント"]),
        ("食品", ["米", "お菓子", "食品", "飲料", "ビール", "肉", "魚", "グルメ"]),
        ("家電", ["家電", "テレビ", "掃除機", "カメラ", "イヤホン", "スマホ", "パソコン"]),
        ("旅行", ["旅行", "宿泊", "ホテル", "航空券", "温泉", "ツアー"]),
        ("日用品", ["日用品", "化粧品", "洗剤", "シャンプー", "雑貨"]),
    ]:
        if any(w.lower() in text.lower() for w in words):
            return category
    return "その他・未分類"


def extract_deadline(text: str) -> str:
    patterns = [
        r"(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})日?",
        r"(20\d{2})(\d{2})(\d{2})",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            y, mo, d = map(int, m.groups())
            try:
                return datetime(y, mo, d, tzinfo=timezone.utc).date().isoformat()
            except ValueError:
                pass
    return ""


def enrich(title: str, desc: str) -> dict:
    text = f"{title} {desc}"
    purchase_words = ["購入", "レシート", "応募券", "バーコード", "シリアル", "対象商品", "税込", "円以上"]
    sensitive_words = ["口座番号", "暗証番号", "送金", "振込手数料", "電子マネーを送", "パスワード"]
    purchase = any(w in text for w in purchase_words)
    caution = [w for w in sensitive_words if w in text]
    return {
        "category": classify(text),
        "deadline": extract_deadline(text),
        "purchaseHint": "購入条件の記載あり・要確認" if purchase else "購入不要かどうか未確認",
        "riskFlag": bool(caution),
        "riskReason": "金銭・認証情報に関する注意語を検出。応募しないで公式情報を確認してください。" if caution else "",
        "conditions": ["応募条件は公式ページで確認"],
        "verified": False,
    }


def parse_feed(label: str, url: str):
    req = Request(url, headers={"User-Agent": "KenshoOmakase/1.3 (personal RSS reader)"})
    with urlopen(req, timeout=25) as response:
        raw = response.read(3_000_000)

    root = ET.fromstring(raw)
    items = root.findall(".//item") or root.findall(f".//{RSS1}item")

    if not items:
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        items = root.findall(".//atom:entry", ns)

    results = []

    for item in items:
        title = text_of(item, ["title", f"{RSS1}title", "{http://www.w3.org/2005/Atom}title"])
        link = text_of(item, ["link", f"{RSS1}link"])

        if not link:
            atom_link = item.find("{http://www.w3.org/2005/Atom}link")
            if atom_link is not None:
                link = atom_link.attrib.get("href", "")

        desc = text_of(item, [
            "description",
            f"{RSS1}description",
            "{http://www.w3.org/2005/Atom}summary",
            "{http://www.w3.org/2005/Atom}content",
        ])

        date_raw = text_of(item, [
            "pubDate",
            f"{DC}date",
            "{http://www.w3.org/2005/Atom}published",
            "{http://www.w3.org/2005/Atom}updated",
        ])

        if not title or not SAFE_URL.fullmatch(link):
            continue

        published = ""

        if date_raw:
            try:
                dt = parsedate_to_datetime(date_raw)
            except (TypeError, ValueError):
                try:
                    dt = datetime.fromisoformat(date_raw.replace("Z", "+00:00"))
                except ValueError:
                    dt = None

            if dt:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                published = dt.astimezone(timezone.utc).isoformat()

        identity = link.split("#", 1)[0].rstrip("/")
        uid = hashlib.sha256(identity.encode()).hexdigest()[:16]

        results.append({
            "id": uid,
            "title": clean_html(title),
            # 転載を避けるため説明文は保存しない(分類・注意判定にのみ使用)
            "description": "",
            "url": link,
            "source": label,
            "publishedAt": published,
            **enrich(clean_html(title), clean_html(desc)),
        })

    return results


def main():
    merged, errors = {}, []

    for label, url in FEEDS:
        try:
            for item in parse_feed(label, url):
                merged.setdefault(item["id"], item)
        except (URLError, HTTPError, TimeoutError, ET.ParseError, OSError) as exc:
            errors.append(f"{label}: {type(exc).__name__}")

    if not merged:
        raise SystemExit("No RSS items collected; keeping previous JSON unchanged.")

    payload = {
        "schemaVersion": 2,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "count": len(merged),
        "items": sorted(
            merged.values(),
            key=lambda x: x["publishedAt"],
            reverse=True,
        ),
        "sources": [label for label, _ in FEEDS],
        "errors": errors,
        "notice": "分類・注意表示は見出し等からの自動推定です。無料・安全・応募資格・締切を保証しません。応募前に主催者の公式ページで確認してください。",
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"Wrote {len(merged)} RSS items; errors={len(errors)}")


if __name__ == "__main__":
    main()
