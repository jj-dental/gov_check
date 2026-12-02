"""부처·기관 공고 게시판 목록 페이지를 직접 받아 와 읽기 좋은 글로 바꾼다.

검색엔진이나 모음 사이트를 거치지 않고 원본 게시판을 보기 위한 단계다.
- 하루 한 번, 게시판마다 목록 첫 화면 한 장만 받는다.
- 사이트의 자동 접속 규칙(robots.txt)을 따른다. 막아 둔 곳은 받지 않는다.
- 여기서 실패하면 claude.scan_boards가 Claude의 web_fetch 도구로 한 번 더 시도한다.
"""
from __future__ import annotations

import logging
import os
import re
from html import unescape
from html.parser import HTMLParser
from urllib import robotparser
from urllib.parse import urljoin, urlsplit

import requests

log = logging.getLogger(__name__)

BOT_NAME = "gov-radar"
TIMEOUT = (10, 25)  # 연결, 응답 (초)

_SKIP_ALWAYS = {"script", "style", "noscript", "head", "svg", "select", "template", "iframe"}
_SKIP_CHROME = {"nav", "header", "footer", "aside"}  # 메뉴·바닥글. 본문이 통째로 사라지면 다시 포함한다.
_BREAK = {"tr", "li", "p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol",
          "dl", "dt", "dd", "section", "article", "tbody", "thead"}
_CELL = {"td", "th"}
_VOID = {"br", "img", "input", "meta", "link", "hr", "col", "area", "base", "source", "wbr"}
_DATE_RE = re.compile(r"\d{4}\s*[.\-/]\s*\d{1,2}\s*[.\-/]\s*\d{1,2}")
_JS_URL_RE = re.compile(r"(?:location\.href\s*=|location\.assign\(|window\.open\()\s*['\"]([^'\"]+)['\"]")
_REF_RE = re.compile(r"\[(L\d+)\]")


def user_agent() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY")
    where = f"+https://github.com/{repo}" if repo else "daily notice check"
    return f"Mozilla/5.0 (compatible; {BOT_NAME}/1.0; {where})"


_robots_cache: dict[str, tuple[robotparser.RobotFileParser | None, bool, str]] = {}


def _robots_for(root: str):
    """사이트 하나의 robots.txt를 한 번만 받아 둔다. (규칙, 규칙 없이 허용인가, 이유)"""
    if root not in _robots_cache:
        try:
            resp = requests.get(root + "/robots.txt", headers={"User-Agent": user_agent()}, timeout=TIMEOUT)
        except requests.RequestException as exc:
            _robots_cache[root] = (None, False, f"robots.txt 접속 실패 ({type(exc).__name__})")
        else:
            if 400 <= resp.status_code < 500:
                _robots_cache[root] = (None, True, "robots.txt 없음")
            elif resp.status_code != 200:
                _robots_cache[root] = (None, False, f"robots.txt 응답 {resp.status_code}")
            else:
                parser = robotparser.RobotFileParser()
                parser.parse(resp.text.splitlines())
                _robots_cache[root] = (parser, False, "")
    return _robots_cache[root]


def robots_allows(url: str) -> tuple[bool, str]:
    """(받아도 되는가, 이유). robots.txt가 4xx면 규칙 없음으로 보고, 5xx·접속 실패면 받지 않는다."""
    parts = urlsplit(url)
    parser, allow_all, why = _robots_for(f"{parts.scheme}://{parts.netloc}")
    if parser is None:
        return allow_all, why
    if parser.can_fetch(BOT_NAME, url):
        return True, "허용"
    return False, "사이트가 자동 접속을 막아 둠 (robots.txt)"


def fetch_html(url: str) -> tuple[str | None, str]:
    """게시판 페이지 HTML을 받는다. (html 또는 None, 실패 이유)"""
    ok, why = robots_allows(url)
    if not ok:
        return None, why
    headers = {
        "User-Agent": user_agent(),
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        return None, f"접속 실패 ({type(exc).__name__})"
    if resp.status_code != 200:
        return None, f"응답 {resp.status_code}"
    ctype = resp.headers.get("Content-Type", "")
    if ctype and "html" not in ctype.lower() and "text" not in ctype.lower():
        return None, f"HTML이 아님 ({ctype[:40]})"
    if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "ascii"):
        resp.encoding = resp.apparent_encoding or "utf-8"
    html = resp.text[:3_000_000]  # 지나치게 큰 화면은 앞부분만 본다
    if len(html) < 500:
        return None, "내용이 거의 없음"
    return html, ""


class _Extractor(HTMLParser):
    def __init__(self, base_url: str, skip_chrome: bool):
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.skip_tags = _SKIP_ALWAYS | (_SKIP_CHROME if skip_chrome else set())
        self.skip_stack: list[str] = []
        self.out: list[str] = []
        self.link: dict | None = None
        self.links: dict[str, str] = {}   # "L3" → 주소 또는 "js:함수(인자)"
        self._refs: dict[str, str] = {}   # 같은 대상은 같은 번호

    # ── 링크 대상 ──
    def _target(self, attrs: dict) -> str:
        href = (attrs.get("href") or "").strip()
        onclick = (attrs.get("onclick") or "").strip()
        if href and not href.lower().startswith(("javascript", "#", "mailto:", "tel:")):
            return urljoin(self.base, href)
        scripts = [href[11:] if href.lower().startswith("javascript:") else "", onclick]
        for script in scripts:
            script = re.sub(r"\s+", " ", script).strip().rstrip(";").strip()
            script = re.sub(r";?\s*return false$", "", script).strip()
            if not script or re.fullmatch(r"void\s*\(\s*0\s*\)", script):
                continue
            moved = _JS_URL_RE.search(script)
            if moved:
                return urljoin(self.base, moved.group(1))
            if re.search(r"\d", script):
                return "js:" + script[:160]
        return ""

    def _ref(self, target: str) -> str:
        if target not in self._refs:
            ref = f"L{len(self._refs) + 1}"
            self._refs[target] = ref
            self.links[ref] = target
        return self._refs[target]

    def handle_starttag(self, tag, attrs):
        if self.skip_stack:
            if tag not in _VOID:
                self.skip_stack.append(tag)
            return
        if tag in self.skip_tags:
            self.skip_stack.append(tag)
            return
        a = dict(attrs)
        if tag == "a":
            self.link = {"target": self._target(a), "start": len(self.out)}
        elif tag in _BREAK:
            self.out.append("\n")
            if tag in ("tr", "li") and a.get("onclick"):
                target = self._target({"onclick": a["onclick"]})
                if target:
                    self.out.append(f"[{self._ref(target)}] ")
        elif tag in _CELL:
            self.out.append(" | ")
            if a.get("onclick"):
                target = self._target({"onclick": a["onclick"]})
                if target:
                    self.out.append(f"[{self._ref(target)}] ")
        elif tag == "img" and a.get("alt"):
            self.out.append(f" {a['alt']} ")

    def handle_startendtag(self, tag, attrs):
        if not self.skip_stack and tag == "br":
            self.out.append("\n")

    def handle_endtag(self, tag):
        if self.skip_stack:
            # 닫는 태그가 어긋난 문서에서도 건너뛰기 구간이 끝나도록, 같은 이름이 나오면 거기까지 닫는다.
            if tag in self.skip_stack:
                while self.skip_stack and self.skip_stack.pop() != tag:
                    pass
            return
        if tag == "a" and self.link is not None:
            text = "".join(self.out[self.link["start"]:]).strip()
            if text and self.link["target"]:
                self.out.append(f" [{self._ref(self.link['target'])}]")
            self.link = None
        elif tag in _BREAK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip_stack and data.strip():
            self.out.append(data)

    def text(self) -> str:
        raw = unescape("".join(self.out)).replace("\xa0", " ")
        lines, prev = [], None
        for line in raw.split("\n"):
            line = re.sub(r"[ \t\r\f\v]+", " ", line).strip(" |")
            line = re.sub(r"(\s*\|\s*){2,}", " | ", line)
            if not line or line == prev:
                continue
            lines.append(line)
            prev = line
        return "\n".join(lines)


def html_to_text(html: str, base_url: str, limit: int = 45000) -> tuple[str, dict[str, str]]:
    """HTML을 줄글로 바꾼다. (글, 링크표)

    - 링크는 글 뒤에 [L3]처럼 번호로만 남기고, 실제 주소는 링크표에 담는다.
      (모델이 주소를 옮겨 적다 틀리거나 지어내는 일을 막기 위해서다.)
    - 표의 칸은 ' | '로 구분한다.
    - 메뉴를 덜어 내기 위해 날짜가 처음 나오는 줄 조금 앞에서부터 limit 글자만 남긴다.
    """
    text, links = "", {}
    for skip_chrome in (True, False):
        parser = _Extractor(base_url, skip_chrome)
        try:
            parser.feed(html)
            parser.close()
        except Exception as exc:  # 깨진 HTML
            log.debug("HTML 해석 중 오류: %s", exc)
        text, links = parser.text(), parser.links
        if len(text) >= 300 and _DATE_RE.search(text):
            break
    lines = text.split("\n")
    first = next((i for i, line in enumerate(lines) if _DATE_RE.search(line)), 0)
    body = "\n".join(lines[max(0, first - 25):])
    if len(body) > limit:
        body = body[:limit].rsplit("\n", 1)[0]
    used = set(_REF_RE.findall(body))
    return body, {ref: target for ref, target in links.items() if ref in used}


def has_list(text: str) -> bool:
    """목록으로 볼 만한 내용인가 (날짜가 두 번 이상 나오는지로 가늠한다)."""
    return len(text) >= 200 and len(_DATE_RE.findall(text)) >= 2


def build_detail_url(board: dict, target: str) -> str | None:
    """링크표의 대상 하나를 개별 공고 주소로 바꾼다. 만들 수 없으면 None.

    - http(s) 주소면 그대로.
    - "js:함수(인자)" 꼴이면 게시판 설정의 detail_args(정규식)로 인자를 뽑아 detail_url의 {1}, {2}…에 넣는다.
    """
    if target.startswith(("http://", "https://")):
        return target
    template, pattern = board.get("detail_url"), board.get("detail_args")
    if not (target.startswith("js:") and template and pattern):
        return None
    try:
        m = re.search(pattern, target[3:])
    except re.error:
        return None
    if not m:
        return None
    url = template
    for i, group in enumerate(m.groups(), start=1):
        url = url.replace("{" + str(i) + "}", group or "")
    return url if "{" not in url else None


def page_mentions(url: str, title: str) -> bool:
    """만들어 낸 개별 주소가 정말 그 공고 페이지인지, 열어서 제목이 들어 있는지로 확인한다."""
    html, _ = fetch_html(url)
    if not html:
        return False
    squeeze = lambda t: re.sub(r"[^0-9A-Za-z가-힣]+", "", t or "")  # noqa: E731
    want = squeeze(title)
    if len(want) < 6:
        return False
    text, _ = html_to_text(html, url, limit=200000)
    haystack = squeeze(text) + squeeze(re.sub(r"<[^>]+>", " ", html[:20000]))
    return want[:14] in haystack
