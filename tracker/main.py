"""매일 실행되는 진입점.

    python -m tracker.main                # 실제 실행 (ANTHROPIC_API_KEY 필요)
    python -m tracker.main --no-claude    # Claude 없이 키워드 점수만 (연결 테스트용)
    python -m tracker.main --sample tests/sample_items.json --no-claude   # 오프라인 테스트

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
from pathlib import Path

import requests
import yaml

from . import claude, official
from .util import days_until, normalize_title, normalize_url, now_kst, today_kst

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


def expired(item: dict, keep_days: int) -> bool:
    left = days_until(item.get("apply_end"))
    if left is not None:
        return left < -keep_days
    # 마감일을 모르는 공고는 처음 본 날로부터 60일 뒤 정리
    first = days_until(item.get("first_seen"))
    return first is not None and first < -60


def notify_slack(new_items: list[dict], min_score: int) -> None:
    hook = os.environ.get("SLACK_WEBHOOK_URL")
    picks = [it for it in new_items if (it.get("ai") or {}).get("score", 0) >= min_score]
    if not hook or not picks:
        return
    lines = [f"*오늘 새로 잡힌 추천 공고 {len(picks)}건*"]
    for it in picks[:10]:
        ai = it["ai"]
        deadline = f" · 마감 {it['apply_end']}" if it.get("apply_end") else ""
        lines.append(f"• [{ai['score']}점] <{it['url']}|{it['title']}>{deadline}\n   {ai.get('reason', '')}")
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
        "## 정부사업 레이더 실행 결과",
        f"- 오늘 새로 잡힌 공고 **{stats['new_today']}건**, 페이지 노출 {stats['total']}건 "
        f"(강력추천 {grades['강력추천']} / 검토 {grades['검토']} / 참고 {grades['참고']})",
        "- 수집: " + (", ".join(f"{k} {v}건" for k, v in stats["collected"].items()) or "없음"),
        f"- Claude 호출 {usage['calls']}회, 웹 검색 {usage['web_searches']}회, 추정 비용 ${usage['est_cost_usd']}",
    ]
    if output["mode"] != "claude":
        lines.append("- **주의: Claude 판정 없이 키워드 점수만으로 실행됐습니다.**")
    if output["errors"]:
        lines += ["", "### 오류"] + [f"- {cell(e)[:300]}" for e in output["errors"]]
    if output["items"]:
        verified = {"fetch": "공고문", "search": "검색", "none": "-"}
        lines += ["", "### 상위 공고 (최대 20건)", "| 점수 | 등급 | 공고 | 마감 | 확인 | 이유 |",
                  "|---|---|---|---|---|---|"]
        for it in output["items"][:20]:
            ai = it["ai"]
            title = ("NEW " if it["id"] in new_ids else "") + cell(it["title"])
            if str(it.get("url", "")).startswith("http"):
                title = f"[{title}]({it['url'].replace(' ', '%20').replace(')', '%29')})"
            lines.append(
                f"| {ai['score']} | {ai['grade']} | {title} | {it.get('apply_end') or '미확인'} "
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
    use_claude = not args.no_claude and bool(os.environ.get("ANTHROPIC_API_KEY"))
    if not args.no_claude and not use_claude:
        log.warning("ANTHROPIC_API_KEY가 없어 Claude 없이(키워드 점수만) 실행합니다.")

    usage = claude.Usage(cfg.get("pricing"), cfg.get("daily_budget_usd", 0))
    errors: list[str] = []
    today = today_kst()

    previous = load_json(OUTPUT, {"items": []})
    existing = {it["id"]: it for it in previous.get("items", [])}
    state = load_json(STATE, {"seen": {}, "seen_keys": {}})
    seen_ids: dict = state.setdefault("seen", {})
    seen_keys: dict = state.setdefault("seen_keys", {})  # 정규화한 URL·제목 → 처음 본 날

    # ── 1. 공고 모으기 ──────────────────────────────────────
    counts = {}
    if args.sample:
        collected = json.loads(Path(args.sample).read_text(encoding="utf-8"))
        counts["샘플"] = len(collected)
    else:
        collected = []
        api_items, errs = official.collect(cfg.get("official_apis") or {})
        errors += errs
        counts["공식 API"] = len(api_items)
        api_items = [it for it in api_items if passes_region(it, cfg) and passes_prefilter(it, cfg)]
        counts["공식 API(필터 후)"] = len(api_items)

        search_items = []
        if use_claude and (cfg.get("discovery") or {}).get("enabled", True):
            known = [it["title"] for it in existing.values()]
            search_items, errs = claude.discover(cfg, models, profile, known, usage)
            errors += errs
        counts["Claude 검색"] = len(search_items)
        collected = search_items + api_items  # 검색 결과를 먼저 넣어 중복 시 우선

    # ── 2. 중복·기존·마감 제거 ─────────────────────────────
    fresh, batch_keys = [], set()
    for it in collected:
        keys = {k for k in (normalize_url(it.get("url")), normalize_title(it.get("title"))) if k}
        if it["id"] in seen_ids or keys & seen_keys.keys() or keys & batch_keys:
            continue
        batch_keys |= keys
        left = days_until(it.get("apply_end"))
        if left is not None and left < 0:
            seen_ids[it["id"]] = today
            continue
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
        judged.append(it)

    # ── 4. 상위 공고 상세 검토 ─────────────────────────────
    if use_claude:
        top = sorted(
            (it for it in judged if it["ai"]["score"] >= scoring.get("deep_review_min_score", 70)),
            key=lambda x: -x["ai"]["score"],
        )[: scoring.get("deep_review_max_per_day", 12)]
        for it in top:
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
            ai = it["ai"]
            if isinstance(r.get("score"), (int, float)):
                ai["score"] = max(0, min(100, int(r["score"])))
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
                if isinstance(r.get(key), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r[key]):
                    it[key] = r[key]

    # ── 5. 저장 ────────────────────────────────────────────
    for it in judged:
        it["ai"] = scrub(it["ai"], terms)  # 공개되는 결과에서 회사명 등을 가린다
        seen_ids[it["id"]] = today
        for k in (normalize_url(it.get("url")), normalize_title(it.get("title"))):
            if k:
                seen_keys[k] = today
        existing[it["id"]] = it

    keep_days = scoring.get("keep_days_after_deadline", 7)
    show_min = scoring.get("show_min_score", 40)
    items = [
        it for it in existing.values()
        if not expired(it, keep_days) and (it.get("ai") or {}).get("score", 0) >= show_min
    ]
    items.sort(key=lambda x: (-x["ai"]["score"], x.get("apply_end") or "9999"))

    # 오래된 중복 방지 기록 정리 (180일)
    cutoff = (now_kst() - timedelta(days=180)).strftime("%Y-%m-%d")
    state["seen"] = {k: v for k, v in seen_ids.items() if v >= cutoff}
    state["seen_keys"] = {k: v for k, v in seen_keys.items() if v >= cutoff}

    new_shown = [it for it in judged if it["ai"]["score"] >= show_min]
    output = {
        "updated_at": now_kst().strftime("%Y-%m-%d %H:%M"),
        "mode": "claude" if use_claude else "keyword-only",
        "stats": {
            "collected": counts,
            "new_today": len(new_shown),
            "total": len(items),
            "by_grade": {g: sum(1 for it in items if it["ai"]["grade"] == g)
                         for g in ("강력추천", "검토", "참고")},
        },
        "usage": usage.summary(),
        "errors": errors[:20],
        "items": items,
    }
    save_json(OUTPUT, output)
    save_json(STATE, state)
    write_step_summary(output, {it["id"] for it in new_shown})
    notify_slack(new_shown, (cfg.get("notify") or {}).get("slack_min_score", 80))

    log.info("완료: 신규 %d건 / 페이지 노출 %d건 / 추정 비용 $%s / 오류 %d건",
             len(new_shown), len(items), usage.cost_usd(), len(errors))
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
