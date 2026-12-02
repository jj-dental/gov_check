"""Claude API 호출: 웹 검색(공고 찾기) → 1차 판정 → 상세 검토.

SDK 없이 requests로 Messages API를 직접 호출한다(의존성 최소화).
프롬프트는 config/prompts/*.md에 있고, 여기서는 빈칸만 채워 보낸다.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import requests

from .util import extract_json, make_id, normalize_url, parse_date, today_kst

log = logging.getLogger(__name__)

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
WEB_SEARCH_TOOL = "web_search_20250305"
WEB_FETCH_TOOL = "web_fetch_20250910"
WEB_FETCH_BETA = "web-fetch-2025-09-10"  # 일부 환경에서만 필요. 400이 나면 이 헤더를 붙여 재시도한다.

PROMPT_DIR = Path(__file__).resolve().parent.parent / "config" / "prompts"

ASSESS_TOOL = {
    "name": "record_assessments",
    "description": "공고별 회사 적합도 평가를 기록한다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "assessments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "입력으로 받은 공고 id 그대로"},
                        "score": {"type": "integer", "minimum": 0, "maximum": 100},
                        "track": {
                            "type": "string",
                            "enum": [
                                "치과·의료기기", "의료 AI·디지털헬스", "AI·데이터", "스마트제조",
                                "피지컬 AI", "해외진출", "사업화·투자연계", "기타",
                            ],
                        },
                        "kind": {
                            "type": "string",
                            "enum": ["R&D", "바우처", "사업화", "실증", "해외진출", "인증·인허가",
                                     "공모예고", "수요조사", "기타"],
                        },
                        "reason": {"type": "string"},
                        "matched_assets": {"type": "array", "items": {"type": "string"}},
                        "company_can_apply": {"type": "string", "enum": ["yes", "no", "unknown"]},
                    },
                    "required": ["id", "score", "track", "kind", "reason", "company_can_apply"],
                },
            }
        },
        "required": ["assessments"],
    },
}


class BudgetExceeded(Exception):
    pass


class Usage:
    """하루 실행 동안 쓴 토큰·검색 횟수를 모아 비용을 추정한다."""

    def __init__(self, pricing: dict, daily_budget_usd: float = 0.0):
        self.pricing = pricing or {}
        self.budget = float(daily_budget_usd or 0)
        self.by_model: dict[str, dict[str, int]] = {}
        self.web_searches = 0
        self.calls = 0

    def add(self, model: str, usage: dict | None) -> None:
        usage = usage or {}
        m = self.by_model.setdefault(model, {"input": 0, "output": 0})
        m["input"] += (
            int(usage.get("input_tokens") or 0)
            + int(usage.get("cache_creation_input_tokens") or 0)
            + int(usage.get("cache_read_input_tokens") or 0)
        )
        m["output"] += int(usage.get("output_tokens") or 0)
        self.web_searches += int((usage.get("server_tool_use") or {}).get("web_search_requests") or 0)
        self.calls += 1

    def cost_usd(self) -> float:
        total = 0.0
        for model, tok in self.by_model.items():
            price = self.pricing.get(model) or {}
            total += tok["input"] / 1e6 * float(price.get("input", 0))
            total += tok["output"] / 1e6 * float(price.get("output", 0))
        total += self.web_searches / 1000 * float(self.pricing.get("web_search_per_1000", 0))
        return round(total, 4)

    def check_budget(self) -> None:
        if self.budget and self.cost_usd() >= self.budget:
            raise BudgetExceeded(f"일일 예산 ${self.budget} 도달 (현재 ${self.cost_usd()})")

    def summary(self) -> dict:
        return {
            "calls": self.calls,
            "web_searches": self.web_searches,
            "tokens": self.by_model,
            "est_cost_usd": self.cost_usd(),
        }


def load_prompt(name: str, **fields) -> str:
    text = (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")
    for key, value in fields.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def _post(payload: dict, extra_headers: dict | None = None) -> dict:
    headers = {
        "x-api-key": os.environ["ANTHROPIC_API_KEY"],
        "anthropic-version": API_VERSION,
        "content-type": "application/json",
    }
    headers.update(extra_headers or {})
    last_error = None
    for attempt in range(5):
        resp = requests.post(API_URL, headers=headers, json=payload, timeout=600)
        if resp.status_code in (429, 500, 502, 503, 529):
            wait = min(60, 5 * 2**attempt)
            last_error = f"{resp.status_code}: {resp.text[:200]}"
            log.warning("Claude API %s → %d초 뒤 재시도", resp.status_code, wait)
            time.sleep(wait)
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"Claude API {resp.status_code}: {resp.text[:500]}")
        return resp.json()
    raise RuntimeError(f"Claude API 재시도 초과: {last_error}")


def call(payload: dict, usage: Usage, extra_headers: dict | None = None) -> dict:
    """한 번의 '턴'을 끝까지 돌린다. 서버 도구가 길어져 pause_turn이 오면 이어서 요청한다."""
    usage.check_budget()
    payload = dict(payload)
    payload["messages"] = list(payload["messages"])
    for _ in range(6):
        data = _post(payload, extra_headers)
        usage.add(payload["model"], data.get("usage"))
        if data.get("stop_reason") != "pause_turn":
            return data
        payload["messages"].append({"role": "assistant", "content": data["content"]})
    return data


def _text(data: dict) -> str:
    return "\n".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


# ── 1) 웹 검색으로 공고 찾기 ────────────────────────────────
def discover(cfg: dict, models: dict, profile: str, known_titles: list[str], usage: Usage):
    """주제별로 Claude에게 웹 검색을 시켜 공고 후보를 모은다. (공고 목록, 오류 목록)"""
    conf = cfg.get("discovery") or {}
    items, errors, seen = [], [], set()
    today = today_kst()
    known = "\n".join(f"- {t}" for t in known_titles[-150:]) or "(없음)"
    tool = {
        "type": WEB_SEARCH_TOOL,
        "name": "web_search",
        "max_uses": int(conf.get("max_searches_per_theme", 6)),
        "user_location": {"type": "approximate", "country": "KR", "timezone": "Asia/Seoul"},
    }
    if conf.get("allowed_domains"):
        tool["allowed_domains"] = list(conf["allowed_domains"])

    for theme in conf.get("themes") or []:
        prompt = load_prompt(
            "search",
            lookback_days=conf.get("lookback_days", 14),
            today=today,
            year=today[:4],
            theme_name=theme["name"],
            theme_query=theme["query"],
            known_titles=known,
        )
        payload = {
            "model": models["search"],
            "max_tokens": 8000,
            "system": [{"type": "text", "text": "# 회사 프로필\n" + profile,
                        "cache_control": {"type": "ephemeral"}}],
            "tools": [tool],
            "messages": [{"role": "user", "content": prompt}],
        }
        try:
            data = call(payload, usage)
            if not isinstance(extract_json(_text(data)), list):
                # 설명만 쓰고 끝낸 경우: 검색 없이 JSON으로만 다시 정리시킨다.
                log.info("검색 결과 재정리 [%s] stop_reason=%s", theme["name"], data.get("stop_reason"))
                retry = dict(payload)
                retry["messages"] = payload["messages"] + [
                    {"role": "assistant", "content": data.get("content") or [{"type": "text", "text": "(검색 완료)"}]},
                    {"role": "user", "content": "추가 검색 없이, 위에서 찾은 공고를 설명 없이 JSON 배열로만 출력하세요. "
                                                "조건에 맞는 공고가 없으면 [] 만 출력하세요."},
                ]
                data = call(retry, usage)
        except BudgetExceeded as exc:
            errors.append(str(exc))
            break
        except Exception as exc:
            log.warning("검색 실패 [%s]: %s", theme["name"], exc)
            errors.append(f"검색[{theme['name']}]: {exc}")
            continue

        found = extract_json(_text(data))
        if not isinstance(found, list):
            log.warning("검색 결과 파싱 실패 [%s]", theme["name"])
            errors.append(f"검색[{theme['name']}]: 응답에서 JSON을 찾지 못함 "
                          f"(stop_reason={data.get('stop_reason')}, 글자수={len(_text(data))})")
            continue

        added = 0
        for row in found:
            if not isinstance(row, dict):
                continue
            title, url = (row.get("title") or "").strip(), (row.get("url") or "").strip()
            if not title or not url.startswith("http"):
                continue
            key = normalize_url(url)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "id": make_id("search", key),
                    "source": "Claude 검색",
                    "theme": theme["name"],
                    "title": title,
                    "url": url,
                    "agency": (row.get("agency") or "").strip(),
                    "executor": (row.get("executor") or "").strip(),
                    "kind_hint": (row.get("kind") or "").strip(),
                    "posted_at": parse_date(row.get("posted_at")),
                    "apply_start": parse_date(row.get("apply_start")),
                    "apply_end": parse_date(row.get("apply_end")),
                    "summary": (row.get("summary") or "").strip()[:600],
                    "target": (row.get("target") or "").strip()[:300],     # 신청 대상·조건 (공고 내용)
                    "support": (row.get("support") or "").strip()[:200],   # 지원 규모 (공고 내용)
                    "regions": [],
                }
            )
            added += 1
        log.info("검색 [%s]: %d건", theme["name"], added)
    return items, errors


# ── 2) 1차 판정 ─────────────────────────────────────────────
def screen(items: list[dict], models: dict, profile: str, usage: Usage, chunk: int = 20):
    """공고 목록을 묶음으로 보내 점수를 받는다. {id: 평가} 딕셔너리와 오류 목록을 돌려준다."""
    results, errors = {}, []
    system = load_prompt("screen", today=today_kst(), profile=profile)
    for i in range(0, len(items), chunk):
        batch = items[i : i + chunk]
        compact = [
            {
                "id": it["id"],
                "title": it["title"],
                "agency": it.get("agency"),
                "executor": it.get("executor"),
                "apply_end": it.get("apply_end"),
                "summary": it.get("summary"),
                "target": it.get("target"),
                "kind_hint": it.get("kind_hint") or it.get("category"),
            }
            for it in batch
        ]
        payload = {
            "model": models["screen"],
            "max_tokens": 8192,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "tools": [ASSESS_TOOL],
            "tool_choice": {"type": "tool", "name": ASSESS_TOOL["name"]},
            "messages": [
                {"role": "user",
                 "content": "아래 공고들을 평가해 주세요.\n" + json.dumps(compact, ensure_ascii=False, indent=1)}
            ],
        }
        try:
            try:
                data = call(payload, usage)
            except RuntimeError as exc:
                if "Claude API 400" not in str(exc):
                    raise
                # 모델 설정에 따라 '도구 강제 호출'이 거부될 수 있다 → 강제 없이 다시 요청
                log.warning("도구 강제 호출이 거부되어 일반 호출로 재시도: %s", str(exc)[:160])
                relaxed = {k: v for k, v in payload.items() if k != "tool_choice"}
                relaxed["messages"] = [{
                    "role": "user",
                    "content": payload["messages"][0]["content"]
                    + "\n\n반드시 record_assessments 도구를 한 번 호출해 모든 공고를 기록하세요.",
                }]
                data = call(relaxed, usage)
        except BudgetExceeded as exc:
            errors.append(str(exc))
            break
        except Exception as exc:
            log.warning("1차 판정 실패: %s", exc)
            errors.append(f"1차 판정: {exc}")
            continue

        rows = []
        for block in data.get("content", []):
            if block.get("type") == "tool_use":
                rows += (block.get("input") or {}).get("assessments") or []
        if not rows:  # 도구 대신 글로 답한 경우
            parsed = extract_json(_text(data))
            if isinstance(parsed, dict):
                parsed = parsed.get("assessments")
            rows = parsed if isinstance(parsed, list) else []
        valid_ids = {it["id"] for it in batch}
        for a in rows:
            if isinstance(a, dict) and a.get("id") in valid_ids:
                results[a["id"]] = a
    return results, errors


# ── 3) 상세 검토 (공고문 열람) ─────────────────────────────
def _review_tools(cfg: dict | None) -> list[dict]:
    """상세 검토용 도구. 공고 페이지가 안 열릴 때를 대비해 검색을 대체 수단으로 붙인다."""
    cfg = cfg or {}
    tools = [{"type": WEB_FETCH_TOOL, "name": "web_fetch", "max_uses": 3,
              "max_content_tokens": 30000}]
    fallback = int((cfg.get("scoring") or {}).get("review_search_fallback", 0) or 0)
    if fallback > 0:
        search = {
            "type": WEB_SEARCH_TOOL,
            "name": "web_search",
            "max_uses": fallback,
            "user_location": {"type": "approximate", "country": "KR", "timezone": "Asia/Seoul"},
        }
        domains = (cfg.get("discovery") or {}).get("allowed_domains")
        if domains:
            search["allowed_domains"] = list(domains)
        tools.append(search)
    return tools


def review(item: dict, models: dict, profile: str, usage: Usage,
           cfg: dict | None = None) -> dict | None:
    """상위 공고 하나의 상세 페이지를 읽고 자격·마감·준비사항을 정리한다.

    페이지가 안 열리면(설정에서 켜져 있을 때) 검색 결과로 대신 확인한다.
    """
    system = load_prompt("review", today=today_kst(), profile=profile)
    ai = item.get("ai") or {}
    user = (
        f"공고명: {item['title']}\n"
        f"URL: {item['url']}\n"
        f"기관: {item.get('agency') or ''} / {item.get('executor') or ''}\n"
        f"접수 마감(목록 기준): {item.get('apply_end')}\n"
        f"요약: {item.get('summary') or ''}\n"
        f"1차 판정: {ai.get('score')}점 — {ai.get('reason')}"
    )
    payload = {
        "model": models["review"],
        "max_tokens": 2048,
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "tools": _review_tools(cfg),
        "messages": [{"role": "user", "content": user}],
    }
    try:
        data = call(payload, usage)
    except BudgetExceeded:
        raise
    except RuntimeError as exc:
        if " 400" not in str(exc):
            raise
        data = call(payload, usage, {"anthropic-beta": WEB_FETCH_BETA})
    result = extract_json(_text(data))
    return result if isinstance(result, dict) else None
