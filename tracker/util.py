"""공통 유틸: 날짜 파싱, ID 생성, 지역 태그 추출, JSON 추출."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

_DATE_RE = re.compile(r"(20\d{2})\s*[.\-/년]?\s*(\d{1,2})\s*[.\-/월]?\s*(\d{1,2})")
_REGION_RE = re.compile(r"^\s*[\[(]([^\])]{1,20})[\])]")
_REGIONS = [
    "서울", "부산", "대구", "인천", "광주", "대전", "울산", "세종", "경기", "강원",
    "충북", "충남", "전북", "전남", "경북", "경남", "제주",
]


def now_kst() -> datetime:
    return datetime.now(KST)


def today_kst() -> str:
    return now_kst().strftime("%Y-%m-%d")


def parse_date(text: str | None) -> str | None:
    """문자열에서 첫 번째 날짜를 찾아 YYYY-MM-DD로 돌려준다. 없으면 None."""
    if not text:
        return None
    m = _DATE_RE.search(str(text))
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return datetime(y, mo, d).strftime("%Y-%m-%d")
    except ValueError:
        return None


def parse_period(text: str | None) -> tuple[str | None, str | None]:
    """'2026-12-01 ~ 2026-12-31' 같은 기간 문자열을 (시작, 끝)으로 나눈다."""
    if not text:
        return None, None
    found = _DATE_RE.findall(str(text))
    dates = []
    for y, mo, d in found:
        try:
            dates.append(datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d"))
        except ValueError:
            continue
    if not dates:
        return None, None
    if len(dates) == 1:
        return None, dates[0]
    return dates[0], dates[1]


def normalize_url(url: str | None) -> str:
    """세션 ID 등 잡음을 뺀 비교용 URL."""
    if not url:
        return ""
    url = re.sub(r";jsessionid=[^?#]*", "", url.strip(), flags=re.I)
    url = re.sub(r"^https?://(www\.)?", "", url, flags=re.I)
    return url.rstrip("/").lower()


def normalize_title(title: str | None) -> str:
    return re.sub(r"[\s\[\]()「」『』<>·ㆍ.,\-_/~]+", "", (title or "")).lower()


def make_id(source: str, key: str) -> str:
    return f"{source}-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]}"


def extract_regions(title: str | None) -> list[str]:
    """제목 맨 앞 [서울], (경기), [경기ㆍ인천] 같은 지역 태그를 읽는다. 지역이 아니면 빈 리스트."""
    m = _REGION_RE.match(title or "")
    if not m:
        return []
    tag = m.group(1)
    return [r for r in _REGIONS if r in tag]


def extract_json(text: str):
    """모델 응답 텍스트에서 JSON(객체 또는 배열)을 꺼낸다. 실패하면 None."""
    if not text:
        return None
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    candidates = fenced[::-1] + [text]
    for cand in candidates:
        cand = cand.strip()
        # 먼저 나오는 괄호가 바깥쪽이다. (객체 안에 배열이 하나만 있을 때 배열만 꺼내는 일을 막는다.)
        pairs = sorted((("[", "]"), ("{", "}")), key=lambda p: (cand.find(p[0]) == -1, cand.find(p[0])))
        for opener, closer in pairs:
            start, end = cand.find(opener), cand.rfind(closer)
            if start != -1 and end > start:
                try:
                    return json.loads(cand[start : end + 1])
                except json.JSONDecodeError:
                    continue
    return _salvage_array(text)


def _salvage_array(text: str):
    """응답이 중간에 잘린 JSON 배열에서 온전한 객체만 건진다. 없으면 None."""
    start = text.find("[")
    if start == -1:
        return None
    decoder, rows, pos = json.JSONDecoder(), [], start + 1
    while True:
        brace = text.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            break
        rows.append(obj)
        pos = end
    return rows or None


def days_until(date_str: str | None) -> int | None:
    if not date_str:
        return None
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (d - now_kst().date()).days
