"""공식 API 안전망: 기업마당, K-Startup.

Claude 웹 검색이 메인이고, 여기는 "검색에서 빠진 공고"를 잡는 보조 수집기다.
API 키가 환경변수에 없으면 조용히 건너뛴다.

주의: 두 API의 응답 필드명은 기관이 바꿀 수 있어서 여러 후보 이름을 순서대로 시도한다.
첫 실행 로그에서 '0건'이 나오면 응답 구조가 바뀐 것이니 FIELD 후보를 확인할 것.
"""
from __future__ import annotations

import logging
import os

import requests

from .util import extract_regions, make_id, parse_date, parse_period

log = logging.getLogger(__name__)
TIMEOUT = 30

BIZINFO_URL = "https://www.bizinfo.go.kr/uss/rss/bizinfoApi.do"
KSTARTUP_URL = (
    "https://apis.data.go.kr/B552735/kisedKstartupService01/getAnnouncementInformation01"
)


def _pick(row: dict, *names: str) -> str:
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def _rows(payload) -> list[dict]:
    """응답 JSON 어디에 있든 '딕셔너리 리스트'를 찾아낸다."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("jsonArray", "data", "items", "item", "list", "response", "body"):
            if key in payload:
                found = _rows(payload[key])
                if found:
                    return found
        for v in payload.values():
            if isinstance(v, (list, dict)):
                found = _rows(v)
                if found:
                    return found
    return []


def parse_bizinfo(payload) -> list[dict]:
    items = []
    for row in _rows(payload):
        title = _pick(row, "pblancNm", "title")
        if not title:
            continue
        url = _pick(row, "pblancUrl", "link")
        if url.startswith("/"):
            url = "https://www.bizinfo.go.kr" + url
        start, end = parse_period(_pick(row, "reqstBeginEndDe", "reqstDt"))
        key = _pick(row, "pblancId", "seq") or url or title
        items.append(
            {
                "id": make_id("bizinfo", key),
                "source": "기업마당",
                "title": title,
                "url": url,
                "agency": _pick(row, "jrsdInsttNm", "author"),
                "executor": _pick(row, "excInsttNm"),
                "posted_at": parse_date(_pick(row, "creatPnttm", "pubDate")),
                "apply_start": start,
                "apply_end": end,
                "summary": _pick(row, "bsnsSumryCn", "description")[:600],
                "target": _pick(row, "trgetNm")[:300],
                "category": _pick(row, "pldirSportRealmLclasCodeNm", "lcategory"),
                "regions": extract_regions(title),
            }
        )
    return items


def parse_kstartup(payload) -> list[dict]:
    items = []
    for row in _rows(payload):
        title = _pick(row, "biz_pbanc_nm", "intg_pbanc_biz_nm")
        if not title:
            continue
        url = _pick(row, "detl_pg_url", "biz_gdnc_url")
        key = _pick(row, "pbanc_sn", "id") or url or title
        region = _pick(row, "supt_regin")
        items.append(
            {
                "id": make_id("kstartup", key),
                "source": "K-Startup",
                "title": title,
                "url": url,
                "agency": _pick(row, "sprv_inst", "pbanc_ntrp_nm"),
                "executor": _pick(row, "pbanc_ntrp_nm", "biz_prch_dprt_nm"),
                "posted_at": parse_date(_pick(row, "pbanc_rcpt_bgng_dt")),
                "apply_start": parse_date(_pick(row, "pbanc_rcpt_bgng_dt")),
                "apply_end": parse_date(_pick(row, "pbanc_rcpt_end_dt")),
                "summary": _pick(row, "pbanc_ctnt", "aply_trgt_ctnt")[:600],
                "target": _pick(row, "aply_trgt_ctnt", "aply_trgt")[:300],
                "category": _pick(row, "supt_biz_clsfc"),
                "regions": extract_regions(f"[{region}]") if region else [],
            }
        )
    return items


def fetch_bizinfo(cfg: dict) -> list[dict]:
    key = os.environ.get("BIZINFO_API_KEY")
    if not key:
        log.info("기업마당: BIZINFO_API_KEY 없음 → 건너뜀")
        return []
    resp = requests.get(
        BIZINFO_URL,
        params={"crtfcKey": key, "dataType": "json", "searchCnt": cfg.get("max_items", 200)},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    items = parse_bizinfo(resp.json())
    log.info("기업마당: %d건", len(items))
    return items


def fetch_kstartup(cfg: dict) -> list[dict]:
    key = os.environ.get("DATA_GO_KR_KEY")
    if not key:
        log.info("K-Startup: DATA_GO_KR_KEY 없음 → 건너뜀")
        return []
    resp = requests.get(
        KSTARTUP_URL,
        params={
            "serviceKey": key,
            "page": 1,
            "perPage": cfg.get("max_items", 200),
            "returnType": "json",
            "cond[rcrt_prgs_yn::EQ]": "Y",  # 모집 진행 중인 공고만
        },
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    items = parse_kstartup(resp.json())
    log.info("K-Startup: %d건", len(items))
    return items


FETCHERS = {"bizinfo": fetch_bizinfo, "kstartup": fetch_kstartup}


def collect(cfg: dict) -> tuple[list[dict], list[str]]:
    """설정에서 켜진 공식 API를 모두 돌린다. (공고 목록, 오류 메시지 목록)"""
    items, errors = [], []
    for name, fetch in FETCHERS.items():
        conf = (cfg or {}).get(name) or {}
        if not conf.get("enabled", False):
            continue
        try:
            items.extend(fetch(conf))
        except Exception as exc:  # 한 곳이 죽어도 나머지는 계속
            log.warning("%s 수집 실패: %s", name, exc)
            errors.append(f"{name}: {exc}")
    return items, errors
