"""Claude API 호출: 웹 검색(공고 찾기) → 1차 판정 → 상세 검토.

SDK 없이 requests로 Messages API를 직접 호출한다(의존성 최소화).
프롬프트는 config/prompts/*.md에 있고, 여기서는 빈칸만 채워 보낸다.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests

from . import boards
from .util import extract_json, make_id, normalize_title, normalize_url, parse_date, today_kst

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
                        "region": {
                            "type": "string",
                            "enum": ["제한 없음", "우리 지역", "다른 지역"],
                            "description": "신청 기업의 소재지 제한. 프로필의 사업장 소재지에 있는 기업이 신청할 수 "
                                           "있으면 '우리 지역', 다른 시·도나 다른 시·군 기업만 받으면 '다른 지역'.",
                        },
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
    """하루 실행 동안 쓴 토큰·검색 횟수를 모아 비용을 추정한다.

    요금은 요청 하나하나에 매긴다. 모델에 따라 한 요청의 프롬프트가 일정 길이(long_prompt_over)를 넘으면
    그 요청 전체에 더 비싼 단가(long_input, long_output)가 붙기 때문이다. 캐시 쓰기는 입력가의 1.25배,
    캐시 읽기는 0.1배로 계산한다.
    """

    def __init__(self, pricing: dict, daily_budget_usd: float = 0.0):
        self.pricing = pricing or {}
        self.budget = float(daily_budget_usd or 0)
        self.by_model: dict[str, dict[str, int]] = {}
        self.web_searches = 0
        self.calls = 0
        self.long_prompts = 0      # 비싼 단가가 붙은 요청 수
        self.token_cost = 0.0

    def add(self, model: str, usage: dict | None) -> None:
        usage = usage or {}
        fresh = int(usage.get("input_tokens") or 0)
        written = int(usage.get("cache_creation_input_tokens") or 0)
        read = int(usage.get("cache_read_input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        m = self.by_model.setdefault(model, {"input": 0, "output": 0})
        m["input"] += fresh + written + read
        m["output"] += out
        self.web_searches += int((usage.get("server_tool_use") or {}).get("web_search_requests") or 0)
        self.calls += 1

        price = self.pricing.get(model) or {}
        p_in, p_out = float(price.get("input", 0)), float(price.get("output", 0))
        limit = price.get("long_prompt_over")
        if limit and fresh + written + read > int(limit):
            p_in = float(price.get("long_input", p_in))
            p_out = float(price.get("long_output", p_out))
            self.long_prompts += 1
        self.token_cost += (fresh + written * 1.25 + read * 0.1) / 1e6 * p_in + out / 1e6 * p_out

    def cost_usd(self) -> float:
        searches = self.web_searches / 1000 * float(self.pricing.get("web_search_per_1000", 0))
        return round(self.token_cost + searches, 4)

    def check_budget(self) -> None:
        if self.budget and self.cost_usd() >= self.budget:
            raise BudgetExceeded(f"일일 예산 ${self.budget} 도달 (현재 ${self.cost_usd()})")

    def summary(self) -> dict:
        return {
            "calls": self.calls,
            "web_searches": self.web_searches,
            "long_prompts": self.long_prompts,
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


# ── 0) 공고 게시판을 직접 열어 새 공고 찾기 ──────────────────
_HOW_DIRECT = "- 맨 아래 '목록 화면'은 이 게시판을 방금 직접 받아 온 내용입니다. 그 안에서 찾으세요."
_HOW_FETCH = "- 위 주소를 web_fetch 도구로 한 번 열어 읽으세요. 다른 주소는 열지 마세요."
_LINK_DIRECT = ("글 제목 뒤의 [L숫자]는 그 글의 링크 번호입니다. link에 그 번호(예: \"L12\")를 그대로 적으세요. "
                "번호가 없으면 null.")
_LINK_FETCH = "link에는 화면에 나온 그 글의 주소를 한 글자도 바꾸지 말고 적으세요. 주소가 안 보이면 null."
_LINK_SEARCH = ("link에는 검색 결과에 나온 그 글의 주소를 한 글자도 바꾸지 말고 적으세요. "
                "목록 화면 주소는 적지 말고, 글 하나를 가리키는 주소만 적으세요.")


def _how_search(today: str) -> str:
    year, month = int(today[:4]), int(today[5:7])
    return (
        "- 이 게시판은 직접 열 수 없었습니다. web_search 도구로 **이 사이트 안에서만** 검색해 최근에 올라온 공고를 찾으세요.\n"
        "- 검색어는 최근 글이 잡히도록 바꿔 가며 쓰세요. "
        f'예: "모집공고 {year}년 {month}월", "{year + 1}년 모집공고 신청기간", "사업공고 {year + 1}년 지원사업"\n'
        "- 검색 결과에 등록일이나 신청기간이 보이는 글만 적으세요. 등록일이 오래됐거나 날짜를 알 수 없는 글은 빼세요."
    )


def _result_urls(data: dict) -> set:
    """응답에 들어 있는 검색 결과·열어 본 페이지의 주소 모음. 모델이 적어 낸 주소가 진짜인지 대조하는 데 쓴다."""
    urls = set()
    for block in data.get("content", []):
        content = block.get("content")
        if block.get("type") == "web_search_tool_result" and isinstance(content, list):
            urls |= {r.get("url") for r in content if isinstance(r, dict) and r.get("url")}
        elif block.get("type") == "web_fetch_tool_result" and isinstance(content, dict) and content.get("url"):
            urls.add(content["url"])
    return urls


def _fetched_text(data: dict) -> tuple[str | None, str]:
    """web_fetch 결과에서 (받아 온 글, 오류 코드)를 꺼낸다. 열지 않았으면 (None, '열지 않음')."""
    for block in data.get("content", []):
        if block.get("type") != "web_fetch_tool_result":
            continue
        content = block.get("content") or {}
        if content.get("type") == "web_fetch_tool_result_error":
            return None, str(content.get("error_code") or "오류")
        source = ((content.get("content") or {}).get("source") or {})
        return (source.get("data") if source.get("type") == "text" else "") or "", ""
    return None, "열지 않음"


def _same_page_url(url: str, text: str, board_url: str) -> bool:
    """모델이 적어 낸 주소가 받아 온 화면에 실제로 있는 주소인지 확인한다."""
    if not url.startswith("http"):
        return False
    if url in text or url.replace("&", "&amp;") in text:
        return True
    parts, home = urlsplit(url), urlsplit(board_url)
    tail = parts.path + ("?" + parts.query if parts.query else "")
    same_site = parts.netloc.removeprefix("www.") == home.netloc.removeprefix("www.")
    return same_site and len(tail) > 8 and (tail in text or tail.replace("&", "&amp;") in text)


def scan_boards(cfg: dict, models: dict, usage: Usage):
    """부처·기관의 공고 게시판 목록 화면을 직접 읽는다. (공고 목록, 오류 목록, 게시판별 결과)

    검색엔진에 아직 안 잡힌 갓 올라온 공고를 잡기 위한 단계다.
    1) 실행 환경에서 게시판을 직접 받아(boards.fetch_html) 글만 추려 Claude에게 정리시킨다.
    2) 직접 받지 못하면 Claude의 web_fetch 도구로 한 번 더 시도한다.
    3) 그것도 안 되면 그 사이트 안에서만 웹 검색을 해 최근 글을 찾는다(search_fallback 횟수만큼).
    공고 주소는 화면이나 검색 결과에 실제로 있던 것만 쓴다. 확인되지 않은 주소는 버린다.
    """
    conf = cfg.get("boards") or {}
    items, errors, report, seen = [], [], [], set()
    if not conf.get("enabled", True):
        return items, errors, report
    today = today_kst()
    lookback = conf.get("lookback_days", 14)
    site_searches = int(conf.get("search_fallback", 2) or 0)
    stale_before = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=lookback + 30)).strftime("%Y-%m-%d")

    for board in conf.get("list") or []:
        name, url = board.get("name") or "", board.get("url") or ""
        if not url.startswith("http"):
            continue
        fields = dict(today=today, board_name=name, board_url=url, lookback_days=lookback)
        found, via, links, page_text, notes, hits = None, "", {}, "", [], set()
        try:
            # 1) 직접 받아서 읽기
            try:
                html, why = boards.fetch_html(url)
                if not html:
                    notes.append(f"직접: {why}")
                else:
                    page_text, links = boards.html_to_text(html, url)
                    if not boards.has_list(page_text):
                        notes.append("직접: 목록이 안 보임(자바스크립트 화면일 수 있음)")
                    else:
                        prompt = load_prompt("boards", how=_HOW_DIRECT, link_rule=_LINK_DIRECT,
                                             page="\n# 목록 화면\n" + page_text, **fields)
                        data = call({"model": models["search"], "max_tokens": 6000,
                                     "messages": [{"role": "user", "content": prompt}]}, usage)
                        found = extract_json(_text(data))
                        via = "직접"
                        if not isinstance(found, list):
                            notes.append("직접: 정리 실패")
                            found = None
            except BudgetExceeded:
                raise
            except Exception as exc:
                log.warning("게시판 직접 확인 실패 [%s]: %s", name, exc)
                notes.append(f"직접: {str(exc)[:100]}")
                found = None

            # 2) Claude의 web_fetch로 다시 시도
            if found is None:
                links = {}
                try:
                    prompt = load_prompt("boards", how=_HOW_FETCH, link_rule=_LINK_FETCH, page="", **fields)
                    payload = {
                        "model": models["search"],
                        "max_tokens": 6000,
                        "tools": [{"type": WEB_FETCH_TOOL, "name": "web_fetch", "max_uses": 1,
                                   "max_content_tokens": 20000}],
                        "messages": [{"role": "user", "content": prompt}],
                    }
                    try:
                        data = call(payload, usage)
                    except RuntimeError as exc:
                        if " 400" not in str(exc):
                            raise
                        data = call(payload, usage, {"anthropic-beta": WEB_FETCH_BETA})
                    page_text, code = _fetched_text(data)
                    if page_text is None:
                        notes.append(f"web_fetch: {code}")
                    else:
                        found = extract_json(_text(data))
                        via = "web_fetch"
                        if not isinstance(found, list):
                            notes.append("web_fetch: 정리 실패")
                            found = None
                except BudgetExceeded:
                    raise
                except Exception as exc:
                    log.warning("게시판 web_fetch 실패 [%s]: %s", name, exc)
                    notes.append(f"web_fetch: {str(exc)[:100]}")
                    found = None

            # 3) 그 사이트 안에서만 검색해 최근 글 찾기
            if found is None and site_searches > 0:
                try:
                    host = urlsplit(url).netloc.removeprefix("www.")
                    prompt = load_prompt("boards", how=_how_search(today), link_rule=_LINK_SEARCH, page="", **fields)
                    data = call({
                        "model": models["search"],
                        "max_tokens": 6000,
                        "tools": [{"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": site_searches,
                                   "allowed_domains": [host],
                                   "user_location": {"type": "approximate", "country": "KR",
                                                     "timezone": "Asia/Seoul"}}],
                        "messages": [{"role": "user", "content": prompt}],
                    }, usage)
                    hits = _result_urls(data)
                    if not hits:
                        notes.append("사이트 검색: 결과 없음")
                    else:
                        found = extract_json(_text(data))
                        via = "사이트 검색"
                        if not isinstance(found, list):
                            notes.append("사이트 검색: 정리 실패")
                            found = None
                except BudgetExceeded:
                    raise
                except Exception as exc:
                    log.warning("게시판 사이트 검색 실패 [%s]: %s", name, exc)
                    notes.append(f"사이트 검색: {str(exc)[:100]}")
                    found = None
        except BudgetExceeded as exc:
            errors.append(str(exc))
            break

        if found is None:
            errors.append(f"게시판[{name}]: 열지 못함 ({'; '.join(notes)})")
            report.append({"name": name, "via": "실패", "count": 0, "note": "; ".join(notes)})
            continue

        added, built_ok = 0, None  # built_ok: 규칙으로 만든 주소가 맞는지 (None = 아직 확인 안 함)
        for row in found:
            if not isinstance(row, dict):
                continue
            title = (row.get("title") or "").strip()
            link = str(row.get("link") or row.get("url") or "").strip()
            if not title:
                continue
            detail = None
            if via == "직접":
                target = links.get(link.strip("[]"))
                if target:
                    detail = boards.build_detail_url(board, target)
                    if detail and target.startswith("js:"):
                        # 규칙으로 만든 주소는 첫 번째 것을 실제로 열어 보고, 틀리면 이 게시판에서는 쓰지 않는다.
                        if built_ok is None:
                            built_ok = boards.page_mentions(detail, title)
                            if not built_ok:
                                notes.append("개별 주소 규칙이 맞지 않아 게시판 주소로 연결")
                        if not built_ok:
                            detail = None
            elif via == "사이트 검색":
                # 화면을 직접 보지 못했으므로, 검색 결과에 실제로 있던 글만 받는다. 오래된 글도 뺀다.
                posted = parse_date(row.get("posted_at"))
                if link not in hits or link == url:
                    continue
                if not parse_date(row.get("apply_end")) and (not posted or posted < stale_before):
                    continue
                detail = link
            elif _same_page_url(link, page_text or "", url):
                detail = link
            list_only = not detail
            key = normalize_title(title) if list_only else normalize_url(detail)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "id": make_id("board", key),
                    "source": "게시판 직접 확인",
                    "theme": name,
                    "title": title,
                    "url": url if list_only else detail,
                    "list_only": list_only,  # 개별 주소를 알 수 없어 게시판 주소로 연결됨
                    "agency": board.get("agency") or name,
                    "executor": board.get("executor") or "",
                    "kind_hint": str(row.get("kind") or "").strip(),
                    "posted_at": parse_date(row.get("posted_at")),
                    "apply_start": parse_date(row.get("apply_start")),
                    "apply_end": parse_date(row.get("apply_end")),
                    "summary": str(row.get("summary") or "").strip()[:600],
                    "target": "",
                    "support": "",
                    "regions": [],
                }
            )
            added += 1
        log.info("게시판 [%s] (%s): %d건", name, via, added)
        report.append({"name": name, "via": via, "count": added, "note": "; ".join(notes)})
    return items, errors, report


# ── 1) 웹 검색으로 공고 찾기 ────────────────────────────────
def discover(cfg: dict, models: dict, profile: str, known_titles: list[str], usage: Usage,
             watch_names: list[str] | None = None):
    """주제별로 Claude에게 웹 검색을 시켜 공고 후보를 모은다. (공고 목록, 오류 목록)"""
    conf = cfg.get("discovery") or {}
    items, errors, seen = [], [], set()
    today = today_kst()
    known = "\n".join(f"- {t}" for t in known_titles[-150:]) or "(없음)"
    watch = "\n".join(f"- {t}" for t in (watch_names or [])[:30]) or "(없음)"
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
            watch_names=watch,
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
    if item.get("list_only"):
        user += ("\n주의: 위 URL은 게시판 목록 주소입니다. 목록에서 이 공고의 링크를 찾아 열거나, "
                 "공고명으로 검색해 개별 공고를 확인하세요.")
    if item.get("from_bundle"):
        user += f"\n참고: 통합 공고 「{item['from_bundle']}」에서 예고된 세부 사업의 개별 공고로 보입니다."
    payload = {
        "model": models["review"],
        "max_tokens": 6000,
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
    if not isinstance(result, dict):
        return None
    result["_urls"] = sorted(_result_urls(data))  # 세부 사업의 개별 공고 주소가 진짜인지 대조하는 데 쓴다
    return result
