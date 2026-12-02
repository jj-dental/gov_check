"""매일 실행되는 진입점.

    python -m tracker.main                # 실제 실행 (ANTHROPIC_API_KEY 필요)
    python -m tracker.main --no-claude    # Claude 없이 키워드 점수만 (연결 테스트용)

흐름: 공고 찾기(Claude 웹 검색 + 공식 API) → 중복 제거 → 1차 판정 → 상위 공고 상세 검토
      → site/data/announcements.json 저장 → (선택) 슬랙 알림
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

import requests
import yaml

from . import claude, official
from .util import days_until, extract_regions, make_id, normalize_title, normalize_url, now_kst, today_kst

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = ROOT / "config" / "settings.yaml"
PROFILE = ROOT / "config" / "profile.md"                  # 내 컴퓨터용 (저장소에 올리지 않음)
PROFILE_EXAMPLE = ROOT / "config" / "profile.example.md"
OUTPUT = ROOT / "site" / "data" / "announcements.json"
STATE = ROOT / "data" / "state.json"

log = logging.getLogger("tracker")

CORE_KEYWORDS = ["치과", "구강", "보철", "교정", "의료기기", "덴탈"]


def load_profile() -> str:
    """회사 프로필을 읽는다.

    공개 저장소에는 프로필을 올리지 않으므로 GitHub Secret COMPANY_PROFILE(환경변수)을 먼저 본다.
    없으면 내 컴퓨터용 config/profile.md, 그것도 없으면 예시 양식을 쓴다.
    """
    env = os.environ.get("COMPANY_PROFILE", "").strip()
    if env:
        return env
    if PROFILE.exists():
        return PROFILE.read_text(encoding="utf-8")
    log.warning("회사 프로필이 없어 예시 양식으로 실행합니다. COMPANY_PROFILE을 설정하세요.")
    return PROFILE_EXAMPLE.read_text(encoding="utf-8")


def redact_terms() -> list:
    """공개 결과에서 가릴 단어 목록. REDACT_TERMS 환경변수에 쉼표나 줄바꿈으로 구분해 적는다."""
    raw = os.environ.get("REDACT_TERMS", "")
    terms = {t.strip() for t in re.split(r"[,\n]", raw) if len(t.strip()) >= 2}
    return sorted(terms, key=len, reverse=True)  # 긴 단어부터 가려야 일부만 남지 않는다


def scrub(value, terms: list):
    """문자열·리스트·딕셔너리 안에서 가릴 단어를 ○○로 바꾼다 (대소문자 구분 없음)."""
    if not terms:
        return value
    if isinstance(value, str):
        for term in terms:
            value = re.sub(re.escape(term), "○○", value, flags=re.I)
        return value
    if isinstance(value, list):
        return [scrub(v, terms) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v, terms) for k, v in value.items()}
    return value


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("%s 를 읽지 못해 새로 시작합니다.", path)
    return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def grade_of(score: int) -> str:
    if score >= 80:
        return "강력추천"
    if score >= 60:
        return "검토"
    if score >= 40:
        return "참고"
    return "제외"


def kw_hit(keyword: str, text: str) -> bool:
    """영문 키워드(AI, 3D, R&D)는 다른 단어 속에 묻힌 경우를 빼고 찾는다."""
    if keyword.isascii():
        return re.search(rf"(?<![A-Za-z]){re.escape(keyword)}(?![A-Za-z])", text, re.I) is not None
    return keyword in text


def passes_prefilter(item: dict, cfg: dict) -> bool:
    pf = cfg.get("prefilter") or {}
    text = " ".join(str(item.get(k) or "") for k in ("title", "summary", "category"))
    if any(kw_hit(k, text) for k in pf.get("exclude") or []):
        return False
    return any(kw_hit(k, text) for k in pf.get("include") or [])


def passes_region(item: dict, cfg: dict) -> bool:
    regions = item.get("regions") or []
    if not regions:
        return True  # 지역 태그가 없으면 전국 공고로 본다
    home = cfg.get("home_regions") or []
    return any(r in home for r in regions)


_GG_CITIES = ("수원", "용인", "고양", "화성", "부천", "남양주", "안산", "평택", "안양", "시흥", "파주", "김포",
              "의정부", "하남", "광명", "군포", "양주", "오산", "이천", "안성", "구리", "의왕", "포천", "양평",
              "여주", "동두천", "과천", "가평", "연천", "성남")


def outside_home(title: str | None, cfg: dict) -> bool:
    """제목만 봐도 우리 지역(home_regions, home_cities) 밖의 기업만 받는 공고인가.

    제목 맨 앞의 [부산], (전북) 같은 지역 표시와, 경기도 안의 다른 시·군 이름으로 가린다.
    제목에 표시가 없는 지역 제한은 1차 판정(region)에서 거른다.
    """
    title = title or ""
    home = cfg.get("home_regions") or []
    cities = cfg.get("home_cities") or []
    tagged = extract_regions(title)
    if tagged and not any(r in home for r in tagged):
        return True
    if any(c in title for c in cities):
        return False
    others = [c for c in _GG_CITIES if c not in cities
              and re.search(rf"{c}(시|군)(?![가-힣]*(청|의회))|[\[(]{c}[\])]", title)]
    return bool(others)


def heuristic_assessment(item: dict, cfg: dict) -> dict:
    """Claude 없이 돌릴 때 쓰는 단순 키워드 점수 (테스트·비상용)."""
    text = f"{item.get('title', '')} {item.get('summary', '')}"
    core = [k for k in CORE_KEYWORDS if k in text]
    others = [k for k in (cfg.get("prefilter") or {}).get("include") or []
              if k not in CORE_KEYWORDS and kw_hit(k, text)]
    score = min(95, 20 + 25 * len(core) + 8 * len(others))
    return {
        "score": score,
        "track": "치과·의료기기" if core else "기타",
        "kind": "기타",
        "reason": "키워드 일치: " + ", ".join(core + others) + " (Claude 판정 없이 계산한 임시 점수)",
        "matched_assets": [],
        "company_can_apply": "unknown",
    }


BUNDLE_RE = re.compile(r"통합\s*공고|통합\s*시행\s*계획|시행\s*계획\s*공고|통합\s*안내")
_VARIANT_WORDS = ("재공고", "수정", "연장", "변경", "추가", "정정")
PERIOD_VARIES = "세부 사업별 상이"


def looks_like_bundle(title: str | None) -> bool:
    """제목만 보고 여러 세부 사업을 묶은 통합 공고로 보이는가."""
    return bool(BUNDLE_RE.search(title or ""))


def _signature(title: str) -> tuple:
    """제목에서 '다른 공고'임을 가르는 표지: 숫자(연도·차수)와 재공고·수정 같은 말."""
    return tuple(re.findall(r"\d+", title)), tuple(w for w in _VARIANT_WORDS if w in title)


def same_announcement(a: str | None, b: str | None) -> bool:
    """두 제목이 같은 공고를 가리키는가. 차수·연도·재공고 여부가 다르면 다른 공고로 본다."""
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if _signature(a or "") != _signature(b or ""):
        return False
    short, long_ = sorted((na, nb), key=len)
    if len(short) < 12:
        return False
    return short in long_ or SequenceMatcher(None, na, nb).ratio() >= 0.94


def _valid_date(value) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None


def _fill_missing(keep: dict, other: dict) -> None:
    """같은 공고가 두 경로로 들어왔을 때, 남기는 쪽에 빠진 날짜·주소를 다른 쪽에서 채운다."""
    for key in ("apply_start", "apply_end", "posted_at"):
        if not keep.get(key) and other.get(key):
            keep[key] = other[key]
    if keep.get("list_only") and not other.get("list_only") and str(other.get("url", "")).startswith("http"):
        keep["url"], keep["list_only"] = other["url"], False


def expired(item: dict, keep_days: int) -> bool:
    left = days_until(item.get("apply_end") or item.get("bundle_until"))
    if left is not None:
        return left < -keep_days
    # 마감일을 모르는 공고는 처음 본 날로부터 60일 뒤 정리
    first = days_until(item.get("first_seen"))
    return first is not None and first < -60


def match_watch(item: dict, watch: dict) -> str | None:
    """새 공고가 통합 공고에서 예고된 세부 사업의 개별 공고인지 본다. 맞으면 watch의 키."""
    if item.get("parent_id") or looks_like_bundle(item.get("title")):
        return None
    raw = item.get("title") or ""
    title = normalize_title(raw)
    best = None
    for key, entry in watch.items():
        if len(key) < 5 or key not in title or item.get("id") == entry.get("parent_id"):
            continue
        if not all(year in raw for year in entry.get("years") or []):
            continue  # 통합 공고와 사업 연도가 다르면 다른 해의 공고다
        if best is None or len(key) > len(best):
            best = key
    return best


def apply_review(item: dict, r: dict) -> None:
    """상세 검토 결과를 공고에 반영한다."""
    ai = item["ai"]
    if isinstance(r.get("score"), (int, float)):
        ai["score"] = max(0, min(100, int(r["score"])))
    if r.get("region") == "다른 지역":
        ai["score"] = 0   # 공고문을 읽어 보니 서울·성남 밖 기업만 받는 공고
    ai["grade"] = grade_of(ai["score"])
    for key in ("reason", "eligibility", "consortium", "budget", "caution", "company_can_apply"):
        if r.get(key):
            ai[key] = r[key]
    for key in ("matched_assets", "prep"):
        if isinstance(r.get(key), list) and r[key]:
            ai[key] = [str(x) for x in r[key]][:6]
    verified = r.get("verified_by")
    if verified not in ("fetch", "search", "none"):
        verified = "fetch" if r.get("fetched") else "none"
    ai["verified_by"] = verified          # fetch: 공고문 읽음 / search: 검색으로 확인 / none
    ai["reviewed"] = verified == "fetch"
    for key in ("apply_start", "apply_end"):
        if _valid_date(r.get(key)):
            item[key] = r[key]
    item["bundle_checked"] = True


def split_bundle(parent: dict, r: dict, today: str, show_min: int) -> list[dict]:
    """통합 공고를 세부 사업별 줄로 쪼갠다. 페이지에 보일(show_min 이상) 세부 사업만 돌려준다.

    쪼갤 수 없으면 통합 공고 한 줄만 남기고 접수 기간을 '세부 사업별 상이'로 둔다.
    """
    rows = [sp for sp in (r.get("sub_programs") or []) if isinstance(sp, dict)][:15]
    if not (r.get("bundle") or rows):
        return []
    pai = parent["ai"]
    real_urls = set(r.get("_urls") or [])   # 검토 중 검색 결과·열어 본 페이지에 실제로 있던 주소
    subs, periods = [], set()
    for sp in rows:
        name = str(sp.get("name") or "").strip()
        if len(normalize_title(name)) < 2:
            continue
        try:
            score = max(0, min(100, int(sp.get("score") or 0)))
        except (TypeError, ValueError):
            score = 0
        start, end = _valid_date(sp.get("apply_start")), _valid_date(sp.get("apply_end"))
        periods.add((start, end))
        can = sp.get("company_can_apply")
        notice = str(sp.get("notice_url") or "").strip()
        notice = notice if notice in real_urls and notice != parent.get("url") else ""
        subs.append({
            "id": make_id("sub", parent["id"] + "|" + normalize_title(name)),
            "source": parent.get("source"),
            "theme": parent.get("theme"),
            "title": name,
            "parent_id": parent["id"],
            "parent_title": parent["title"],
            "url": notice or parent.get("url"),
            "list_only": False if notice else parent.get("list_only", False),
            "notice_found": bool(notice),   # 이미 나온 개별 공고로 연결됨
            "agency": parent.get("agency") or "",
            "executor": parent.get("executor") or "",
            "apply_start": start,
            "apply_end": end,
            "summary": "", "target": "", "support": "", "regions": [],
            "first_seen": today,
            "ai": {
                "score": score,
                "grade": grade_of(score),
                "track": pai.get("track") or "기타",
                "kind": "세부 사업",
                "reason": str(sp.get("reason") or ""),
                "matched_assets": [],
                "company_can_apply": can if can in ("yes", "no", "unknown") else "unknown",
                "eligibility": str(sp.get("eligibility") or ""),
                "budget": str(sp.get("budget") or ""),
                "reviewed": pai.get("reviewed", False),
                "verified_by": pai.get("verified_by", "none"),
            },
        })
    shown = [s for s in subs if s["ai"]["score"] >= show_min]
    parent["bundle"] = True
    parent["has_subs"] = bool(shown)          # 세부 사업 줄이 있으면 페이지에서는 통합 공고 줄을 숨긴다
    parent["sub_count"] = len(subs)
    common = next(iter(periods)) if len(periods) == 1 else (None, None)
    if common[1]:                             # 세부 사업의 접수 기간이 모두 같으면 그대로 쓴다
        parent["apply_start"], parent["apply_end"] = common
        parent.pop("period_note", None)
    else:
        parent["apply_start"] = parent["apply_end"] = None
        parent["period_note"] = PERIOD_VARIES
    ends = [s["apply_end"] for s in subs if s["apply_end"]]
    parent["bundle_until"] = max(ends) if ends else None
    return shown


def display_title(item: dict) -> str:
    if item.get("parent_title"):
        return f"{item['title']} ‹{item['parent_title']}›"
    return item.get("title") or ""


def notify_slack(new_items: list[dict], min_score: int) -> None:
    hook = os.environ.get("SLACK_WEBHOOK_URL")
    picks = [it for it in new_items if (it.get("ai") or {}).get("score", 0) >= min_score]
    if not hook or not picks:
        return
    lines = [f"*오늘 새로 잡힌 추천 공고 {len(picks)}건*"]
    for it in picks[:10]:
        ai = it["ai"]
        deadline = f" · 마감 {it['apply_end']}" if it.get("apply_end") else ""
        lines.append(f"• [{ai['score']}점] <{it['url']}|{display_title(it)}>{deadline}\n   {ai.get('reason', '')}")
    try:
        requests.post(hook, json={"text": "\n".join(lines)}, timeout=15)
    except Exception as exc:
        log.warning("슬랙 알림 실패: %s", exc)


def write_step_summary(output: dict, new_ids: set) -> None:
    """GitHub Actions 실행 화면(Summary)에 결과 표를 남긴다. 페이지 배포 없이도 결과를 볼 수 있다."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return

    def cell(value) -> str:
        return str(value or "").replace("|", "/").replace("\n", " ").replace("[", "(").replace("]", ")")

    stats, usage = output["stats"], output["usage"]
    grades = stats["by_grade"]
    lines = [
        "## 정부사업 공고 모음 실행 결과",
        f"- 오늘 새로 잡힌 공고 **{stats['new_today']}건**, 페이지 노출 {stats['total']}건 "
        f"(강력추천 {grades['강력추천']} / 검토 {grades['검토']} / 참고 {grades['참고']})",
        "- 수집: " + (", ".join(f"{k} {v}건" for k, v in stats["collected"].items()) or "없음"),
        f"- Claude 호출 {usage['calls']}회, 웹 검색 {usage['web_searches']}회, 추정 비용 ${usage['est_cost_usd']}"
        + (f" (프롬프트가 길어 비싼 단가가 붙은 요청 {usage['long_prompts']}회)" if usage.get("long_prompts") else ""),
    ]
    if output["mode"] != "claude":
        lines.append("- **주의: Claude 판정 없이 키워드 점수만으로 실행됐습니다.**")
    if output.get("boards"):
        lines += ["", "### 게시판 직접 확인", "| 게시판 | 방법 | 새 글 | 비고 |", "|---|---|---|---|"]
        lines += [f"| {cell(b.get('name'))} | {cell(b.get('via'))} | {b.get('count', 0)} | {cell(b.get('note'))[:200]} |"
                  for b in output["boards"]]
    if output["errors"]:
        lines += ["", "### 오류"] + [f"- {cell(e)[:300]}" for e in output["errors"]]
    shown = [it for it in output["items"] if not it.get("has_subs")]
    if shown:
        verified = {"fetch": "공고문", "search": "검색", "none": "-"}
        lines += ["", "### 상위 공고 (최대 25건)", "| 점수 | 등급 | 공고 | 마감 | 확인 | 이유 |",
                  "|---|---|---|---|---|---|"]
        for it in shown[:25]:
            ai = it["ai"]
            title = ("NEW " if it["id"] in new_ids else "") + cell(display_title(it))
            if str(it.get("url", "")).startswith("http"):
                title = f"[{title}]({it['url'].replace(' ', '%20').replace(')', '%29')})"
            lines.append(
                f"| {ai['score']} | {ai['grade']} | {title} "
                f"| {it.get('apply_end') or it.get('period_note') or '미확인'} "
                f"| {verified.get(ai.get('verified_by'), '-')} | {cell(ai.get('reason'))[:160]} |"
            )
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError as exc:
        log.warning("실행 요약을 쓰지 못했습니다: %s", exc)


def run(args) -> int:
    cfg = yaml.safe_load(SETTINGS.read_text(encoding="utf-8"))
    profile = load_profile()
    terms = redact_terms()
    models = cfg["models"]
    scoring = cfg.get("scoring") or {}
    show_min = scoring.get("show_min_score", 40)
    keep_days = scoring.get("keep_days_after_deadline", 7)
    use_claude = not args.no_claude and bool(os.environ.get("ANTHROPIC_API_KEY"))
    if not args.no_claude and not use_claude:
        log.warning("ANTHROPIC_API_KEY가 없어 Claude 없이(키워드 점수만) 실행합니다.")

    usage = claude.Usage(cfg.get("pricing"), cfg.get("daily_budget_usd", 0))
    errors: list[str] = []
    board_report: list[dict] = []
    today = today_kst()

    previous = load_json(OUTPUT, {"items": []})
    existing = {it["id"]: it for it in previous.get("items", [])}
    state = load_json(STATE, {"seen": {}, "seen_keys": {}})
    seen_ids: dict = state.setdefault("seen", {})
    seen_keys: dict = state.setdefault("seen_keys", {})  # 정규화한 URL·제목 → 처음 본 날
    watch: dict = state.setdefault("watch", {})          # 통합 공고에서 예고된 세부 사업 (개별 공고 대기)

    # ── 1. 공고 모으기 ──────────────────────────────────────
    counts = {}
    if args.sample:
        collected = json.loads(Path(args.sample).read_text(encoding="utf-8"))
        counts["샘플"] = len(collected)
    else:
        api_items, errs = official.collect(cfg.get("official_apis") or {})
        errors += errs
        counts["공식 API"] = len(api_items)
        api_items = [it for it in api_items if passes_region(it, cfg) and passes_prefilter(it, cfg)]
        counts["공식 API(필터 후)"] = len(api_items)

        board_items = []
        if use_claude and (cfg.get("boards") or {}).get("enabled", True):
            board_items, errs, board_report = claude.scan_boards(cfg, models, usage)
            errors += errs
            counts["게시판 직접 확인"] = len(board_items)

        search_items = []
        if use_claude and (cfg.get("discovery") or {}).get("enabled", True):
            known = [it["title"] for it in existing.values() if not it.get("parent_id")]
            waiting = [f"{w.get('name')} (통합 공고: {w.get('parent_title')})" for w in watch.values()]
            search_items, errs = claude.discover(cfg, models, profile, known, usage, waiting)
            errors += errs
        counts["Claude 검색"] = len(search_items)
        # 개별 주소가 있는 검색 결과를 앞에 둔다. 같은 공고가 겹치면 앞의 것이 남고 날짜만 서로 채운다.
        collected = search_items + api_items + board_items

    # ── 2. 중복·기존·마감 제거 ─────────────────────────────
    shown_now = [it for it in existing.values() if not it.get("parent_id")]
    fresh, batch_keys = [], {}
    for it in collected:
        keys = {k for k in (normalize_title(it.get("title")),
                            None if it.get("list_only") else normalize_url(it.get("url"))) if k}
        if it["id"] in seen_ids or keys & seen_keys.keys():
            continue
        twin = next((batch_keys[k] for k in keys if k in batch_keys), None) or next(
            (f for f in fresh if same_announcement(f.get("title"), it.get("title"))), None)
        if twin is not None:
            _fill_missing(twin, it)
            continue
        old = next((e for e in shown_now if same_announcement(e.get("title"), it.get("title"))), None)
        if old is not None:
            _fill_missing(old, it)
            seen_ids[it["id"]] = today
            continue
        left = days_until(it.get("apply_end"))
        if (left is not None and left < 0) or outside_home(it.get("title"), cfg):
            seen_ids[it["id"]] = today   # 마감됐거나 다른 지역 전용 공고
            continue
        for k in keys:
            batch_keys[k] = it
        fresh.append(it)
    if args.limit:
        fresh = fresh[: args.limit]
    log.info("새 공고 %d건 (전체 수집 %d건)", len(fresh), len(collected))

    # ── 3. 1차 판정 ────────────────────────────────────────
    assessments = {}
    if fresh and use_claude:
        assessments, errs = claude.screen(fresh, models, profile, usage)
        errors += errs
    judged = []
    for it in fresh:
        a = assessments.get(it["id"])
        if a is None:
            if use_claude:
                continue  # 판정을 못 받은 공고는 기록하지 않고 내일 다시 시도
            a = heuristic_assessment(it, cfg)
        score = max(0, min(100, int(a.get("score") or 0)))
        if a.get("region") == "다른 지역":
            score = 0   # 서울·성남 밖 기업만 받는 공고는 목록에 올리지 않는다
        it["ai"] = {
            "score": score,
            "grade": grade_of(score),
            "track": a.get("track") or it.get("theme") or "기타",
            "kind": a.get("kind") or it.get("kind_hint") or "기타",
            "reason": a.get("reason") or "",
            "matched_assets": a.get("matched_assets") or [],
            "company_can_apply": a.get("company_can_apply") or "unknown",
            "reviewed": False,
        }
        it["first_seen"] = today
        key = match_watch(it, watch)
        if key:  # 통합 공고에서 기다리던 세부 사업의 개별 공고
            it["from_bundle"] = watch[key].get("parent_title") or ""
            it["_watch"] = watch.pop(key)
        judged.append(it)

    # ── 4. 상세 검토 (점수 높은 공고 + 통합 공고 + 기다리던 개별 공고) ─────
    new_subs: list[dict] = []
    if use_claude:
        min_score = scoring.get("deep_review_min_score", 70)

        def wants_review(x: dict) -> bool:
            s = x["ai"]["score"]
            return s >= min_score or bool(x.get("_watch")) or (s >= show_min and looks_like_bundle(x["title"]))

        top = sorted((it for it in judged if wants_review(it)),
                     key=lambda x: (not x.get("_watch"), -x["ai"]["score"]))
        top = top[: scoring.get("deep_review_max_per_day", 12)]
        # 전에 잡아 둔 통합 공고 중 아직 쪼개 보지 않은 것도 하루 몇 건씩 다시 본다.
        backlog = [it for it in existing.values()
                   if not it.get("parent_id") and not it.get("bundle_checked")
                   and looks_like_bundle(it.get("title")) and not expired(it, keep_days)]
        backlog = backlog[: scoring.get("bundle_backfill_per_day", 3)]
        for it in top + backlog:
            try:
                r = claude.review(it, models, profile, usage, cfg)
            except claude.BudgetExceeded as exc:
                errors.append(str(exc))
                break
            except Exception as exc:
                log.warning("상세 검토 실패 [%s]: %s", it["title"][:30], exc)
                errors.append(f"상세 검토: {exc}")
                continue
            if not r:
                continue
            apply_review(it, r)
            subs = []
            for sub in split_bundle(it, r, today, show_min):
                if sub["id"] in existing:
                    sub["first_seen"] = existing[sub["id"]].get("first_seen") or today
                # 같은 세부 사업이 다른 공고(예: 통합 공고와 그 뒤의 모집공고)에서도 나왔으면 한 줄만 남긴다.
                # 접수 기간이 있는 쪽을 남기고, 둘 다 있거나 둘 다 없으면 나중에 본 쪽을 남긴다.
                prev = watch.get(normalize_title(sub["title"]))
                if prev and prev.get("parent_id") != it["id"]:
                    old = existing.get(prev.get("sub_id")) or next(
                        (s for s in new_subs if s["id"] == prev.get("sub_id")), None)
                    if old and old.get("apply_end") and not sub.get("apply_end"):
                        continue
                    existing.pop(prev.get("sub_id"), None)
                    new_subs[:] = [s for s in new_subs if s["id"] != prev.get("sub_id")]
                subs.append(sub)
                watch[normalize_title(sub["title"])] = {
                    "name": sub["title"], "parent_title": it["title"], "parent_id": it["id"],
                    "sub_id": sub["id"], "added": today,
                    "years": sorted(set(re.findall(r"20\d{2}", it["title"]))),
                }
            new_subs += subs
            if it["id"] in existing:  # 다시 본 기존 공고
                it["ai"] = scrub(it["ai"], terms)

    # 기다리던 개별 공고가 페이지에 실리면, 통합 공고에서 쪼개 둔 임시 줄은 뺀다.
    for it in judged:
        waited = it.pop("_watch", None)
        if waited and it["ai"]["score"] >= show_min:
            existing.pop(waited.get("sub_id"), None)

    # ── 5. 저장 ────────────────────────────────────────────
    for it in judged:
        it["ai"] = scrub(it["ai"], terms)  # 공개되는 결과에서 회사명 등을 가린다
        seen_ids[it["id"]] = today
        for k in (normalize_title(it.get("title")),
                  None if it.get("list_only") else normalize_url(it.get("url"))):
            if k:
                seen_keys[k] = today
        existing[it["id"]] = it
    for sub in new_subs:
        sub["ai"], sub["title"] = scrub(sub["ai"], terms), scrub(sub["title"], terms)
        existing[sub["id"]] = sub

    items = [
        it for it in existing.values()
        if not expired(it, keep_days) and (it.get("ai") or {}).get("score", 0) >= show_min
        and not outside_home(it.get("title"), cfg)
    ]
    items.sort(key=lambda x: (-x["ai"]["score"], x.get("apply_end") or "9999"))
    # 세부 사업 줄이 남아 있는 통합 공고는 페이지에서 숨긴다 (세부 사업 줄이 대신 보인다).
    with_children = {it["parent_id"] for it in items if it.get("parent_id")}
    for it in items:
        if it.get("bundle"):
            it["has_subs"] = it["id"] in with_children
    shown = [it for it in items if not it.get("has_subs")]

    # 오래된 기록 정리 (중복 방지 180일, 세부 사업 대기 300일)
    cutoff = (now_kst() - timedelta(days=180)).strftime("%Y-%m-%d")
    state["seen"] = {k: v for k, v in seen_ids.items() if v >= cutoff}
    state["seen_keys"] = {k: v for k, v in seen_keys.items() if v >= cutoff}
    watch_cutoff = (now_kst() - timedelta(days=300)).strftime("%Y-%m-%d")
    state["watch"] = {k: v for k, v in watch.items() if (v.get("added") or today) >= watch_cutoff}

    new_shown = [it for it in judged if it["ai"]["score"] >= show_min and not it.get("has_subs")]
    new_shown += [s for s in new_subs if s.get("first_seen") == today]
    output = {
        "updated_at": now_kst().strftime("%Y-%m-%d %H:%M"),
        "mode": "claude" if use_claude else "keyword-only",
        "stats": {
            "collected": counts,
            "new_today": len(new_shown),
            "total": len(shown),
            "by_grade": {g: sum(1 for it in shown if it["ai"]["grade"] == g)
                         for g in ("강력추천", "검토", "참고")},
        },
        "usage": usage.summary(),
        "boards": board_report,
        "errors": errors[:30],
        "items": items,
    }
    save_json(OUTPUT, output)
    save_json(STATE, state)
    write_step_summary(output, {it["id"] for it in new_shown})
    notify_slack(new_shown, (cfg.get("notify") or {}).get("slack_min_score", 80))

    log.info("완료: 신규 %d건 / 페이지 노출 %d건 / 추정 비용 $%s / 오류 %d건",
             len(new_shown), len(shown), usage.cost_usd(), len(errors))
    for e in errors:
        log.warning("오류: %s", e)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="정부사업 추천 트래커")
    parser.add_argument("--no-claude", action="store_true", help="Claude 호출 없이 키워드 점수만")
    parser.add_argument("--sample", help="수집 대신 이 JSON 파일의 공고를 사용 (오프라인 테스트)")
    parser.add_argument("--limit", type=int, default=0, help="새 공고를 앞에서 N건만 처리")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
