"""Claude API를 가짜 응답으로 바꿔 전체 흐름(검색 → 판정 → 상세 검토 → 저장)을 확인한다.

실제 API는 호출하지 않는다. 실행: python -m unittest discover -s tests -v
"""
import argparse
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from tracker import claude, main, official, util

FUTURE = (util.now_kst() + timedelta(days=20)).strftime("%Y-%m-%d")
PAST = (util.now_kst() - timedelta(days=3)).strftime("%Y-%m-%d")


def fake_post(payload, extra_headers=None):
    """요청 모양을 보고 검색/판정/검토 중 어떤 호출인지 구분해 가짜 응답을 준다."""
    tools = payload.get("tools") or []
    types = {t.get("type") or t.get("name") for t in tools}
    usage = {"input_tokens": 1000, "output_tokens": 200}

    if claude.WEB_SEARCH_TOOL in types and claude.WEB_FETCH_TOOL not in types:  # 공고 찾기
        usage["server_tool_use"] = {"web_search_requests": 2}
        found = [
            {"title": "치과 AI 의료기기 R&D 신규과제 공고", "url": "https://www.iris.go.kr/a?id=1",
             "agency": "보건복지부", "executor": "한국보건산업진흥원", "kind": "본공고",
             "posted_at": None, "apply_start": None, "apply_end": FUTURE, "summary": "치과 AI",
             "target": "중소기업 주관, 병원 참여", "support": "연 5억 원 이내"},
            # 같은 URL이 주제마다 반복해서 나와도 한 번만 들어가야 한다
            {"title": "이미 마감된 공고", "url": "https://www.iris.go.kr/a?id=2", "apply_end": PAST},
            {"title": "URL이 없는 항목", "url": ""},
        ]
        text = "찾은 공고입니다.\n```json\n" + json.dumps(found, ensure_ascii=False) + "\n```"
        return {"stop_reason": "end_turn", "usage": usage, "content": [{"type": "text", "text": text}]}

    if payload.get("tool_choice"):  # 1차 판정
        body = payload["messages"][0]["content"]
        items = json.loads(body[body.index("["):])
        assessments = [
            {"id": it["id"], "score": 88 if "치과" in it["title"] else 20, "track": "치과·의료기기",
             "kind": "R&D", "reason": "AI 크라운 디자인과 직접 연결", "matched_assets": ["AI 크라운 자동 디자인"],
             "company_can_apply": "unknown"}
            for it in items
        ]
        return {"stop_reason": "tool_use", "usage": usage,
                "content": [{"type": "tool_use", "id": "t1", "name": "record_assessments",
                             "input": {"assessments": assessments}}]}

    if claude.WEB_FETCH_TOOL in types:  # 상세 검토
        result = {"verified_by": "fetch", "score": 91, "reason": "공고문 확인: 기업 주관 가능",
                  "company_can_apply": "yes", "eligibility": "중소기업 주관 가능",
                  "consortium": "컨소시엄 필요 (병원)", "budget": "연 5억 원 이내, 3년",
                  "apply_start": None, "apply_end": FUTURE, "matched_assets": ["크라운 GT 데이터"],
                  "prep": ["임상 파트너 섭외"], "caution": None}
        return {"stop_reason": "end_turn", "usage": usage,
                "content": [{"type": "text", "text": "```json\n" + json.dumps(result, ensure_ascii=False) + "\n```"}]}

    raise AssertionError("예상하지 못한 요청")


class PipelineMockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(main, "OUTPUT", tmp / "announcements.json"),
            mock.patch.object(main, "STATE", tmp / "state.json"),
            mock.patch.object(claude, "_post", side_effect=fake_post),
            mock.patch.object(official, "collect", return_value=([], [])),
            mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}, clear=False),
        ]
        for p in self.patches:
            p.start()
        os.environ.pop("SLACK_WEBHOOK_URL", None)
        self.args = argparse.Namespace(no_claude=False, sample=None, limit=0)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_full_flow_then_no_duplicates(self):
        self.assertEqual(main.run(self.args), 0)
        out = json.loads(main.OUTPUT.read_text(encoding="utf-8"))
        self.assertEqual(out["mode"], "claude")
        self.assertEqual(len(out["items"]), 1, "마감·URL 없음·중복은 걸러지고 1건만 남아야 한다")
        it = out["items"][0]
        self.assertEqual(it["ai"]["score"], 91)             # 상세 검토 점수로 갱신
        self.assertEqual(it["ai"]["grade"], "강력추천")
        self.assertTrue(it["ai"]["reviewed"])
        self.assertEqual(it["ai"]["verified_by"], "fetch")
        self.assertEqual(it["target"], "중소기업 주관, 병원 참여")
        self.assertEqual(it["support"], "연 5억 원 이내")
        self.assertEqual(it["ai"]["company_can_apply"], "yes")
        self.assertEqual(it["ai"]["prep"], ["임상 파트너 섭외"])
        self.assertEqual(it["apply_end"], FUTURE)
        self.assertEqual(out["errors"], [])
        themes = len(main.yaml.safe_load(main.SETTINGS.read_text(encoding="utf-8"))["discovery"]["themes"])
        self.assertEqual(out["usage"]["web_searches"], 2 * themes)
        self.assertGreater(out["usage"]["est_cost_usd"], 0)

        # 다음 날 같은 공고가 다시 검색돼도 새로 판정·검토하지 않는다
        calls_before = claude._post.call_count
        self.assertEqual(main.run(self.args), 0)
        out2 = json.loads(main.OUTPUT.read_text(encoding="utf-8"))
        self.assertEqual(len(out2["items"]), 1)
        self.assertEqual(claude._post.call_count - calls_before, themes, "검색만 하고 판정·검토 호출은 없어야 한다")

    def test_step_summary_written_for_actions(self):
        summary = Path(self.tmp.name) / "summary.md"
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            self.assertEqual(main.run(self.args), 0)
        text = summary.read_text(encoding="utf-8")
        self.assertIn("오늘 새로 잡힌 공고 **1건**", text)
        self.assertIn("| 91 | 강력추천 | [NEW 치과 AI 의료기기 R&D 신규과제 공고](https://www.iris.go.kr/a?id=1)", text)
        self.assertIn("| 공고문 |", text)

    def test_redact_terms_hidden_in_saved_results(self):
        with mock.patch.dict(os.environ, {"REDACT_TERMS": "크라운, 임상 파트너"}):
            self.assertEqual(main.run(self.args), 0)
        saved = main.OUTPUT.read_text(encoding="utf-8")
        self.assertNotIn("크라운", saved)
        self.assertNotIn("임상 파트너", saved)
        it = json.loads(saved)["items"][0]
        self.assertEqual(it["ai"]["matched_assets"], ["○○ GT 데이터"])
        self.assertEqual(it["ai"]["prep"], ["○○ 섭외"])
        self.assertIn("치과", it["title"])  # 공고 제목은 건드리지 않는다

    def test_budget_stops_calls(self):
        cfg = main.yaml.safe_load(main.SETTINGS.read_text(encoding="utf-8"))
        cfg["daily_budget_usd"] = 0.000001
        with mock.patch.object(main.yaml, "safe_load", return_value=cfg):
            self.assertEqual(main.run(self.args), 0)
        out = json.loads(main.OUTPUT.read_text(encoding="utf-8"))
        self.assertTrue(any("예산" in e for e in out["errors"]))
        self.assertLessEqual(claude._post.call_count, 2)


if __name__ == "__main__":
    unittest.main()


class ScreenFallbackTest(unittest.TestCase):
    """도구 강제 호출이 400으로 거부돼도 판정을 받아내는지 확인한다."""

    def test_retries_without_forced_tool_and_reads_text_json(self):
        items = [{"id": "x-1", "title": "치과 공고"}, {"id": "x-2", "title": "다른 공고"}]
        calls = []

        def post(payload, extra_headers=None):
            calls.append(payload)
            if payload.get("tool_choice"):
                raise RuntimeError("Claude API 400: tool_choice not allowed")
            text = '```json\n{"assessments": [{"id": "x-1", "score": 70}, {"id": "지어낸-id", "score": 99}]}\n```'
            return {"stop_reason": "end_turn", "usage": {}, "content": [{"type": "text", "text": text}]}

        usage = claude.Usage({}, 0)
        models = {"screen": "claude-haiku-5-5"}
        with mock.patch.object(claude, "_post", side_effect=post), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}):
            results, errors = claude.screen(items, models, "프로필", usage)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("tool_choice", calls[1])
        self.assertEqual(list(results), ["x-1"], "입력에 없던 id는 버려야 한다")
        self.assertEqual(errors, [])


class ReviewFallbackTest(unittest.TestCase):
    """상세 검토에서 공고 페이지가 안 열릴 때 쓰는 검색 대체 수단."""

    def _review(self, cfg):
        captured = {}

        def post(payload, extra_headers=None):
            captured["tools"] = payload["tools"]
            text = '```json\n{"verified_by": "search", "score": 84, "reason": "검색으로 확인"}\n```'
            return {"stop_reason": "end_turn", "usage": {}, "content": [{"type": "text", "text": text}]}

        item = {"id": "x", "title": "공고", "url": "https://www.bizinfo.go.kr/x",
                "ai": {"score": 80, "reason": "1차 판정"}}
        with mock.patch.object(claude, "_post", side_effect=post), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}):
            result = claude.review(item, {"review": "claude-sonnet-5-5"}, "프로필", claude.Usage({}, 0), cfg)
        return captured["tools"], result

    def test_search_added_when_enabled(self):
        tools, result = self._review({"scoring": {"review_search_fallback": 2},
                                      "discovery": {"allowed_domains": ["bizinfo.go.kr"]}})
        self.assertEqual([t["name"] for t in tools], ["web_fetch", "web_search"])
        self.assertEqual(tools[1]["max_uses"], 2)
        self.assertEqual(tools[1]["allowed_domains"], ["bizinfo.go.kr"])
        self.assertEqual(result["verified_by"], "search")

    def test_search_absent_when_disabled(self):
        for cfg in ({"scoring": {"review_search_fallback": 0}}, {}, None):
            tools, _ = self._review(cfg)
            self.assertEqual([t["name"] for t in tools], ["web_fetch"])

    def test_default_settings_turn_it_on(self):
        cfg = main.yaml.safe_load(main.SETTINGS.read_text(encoding="utf-8"))
        tools, _ = self._review(cfg)
        self.assertEqual([t["name"] for t in tools], ["web_fetch", "web_search"])
        self.assertIn("gbsa.or.kr", tools[1]["allowed_domains"])


class ProfileAndRedactionTest(unittest.TestCase):
    """회사 프로필은 저장소가 아니라 시크릿(환경변수)에서 읽고, 공개 결과에서는 지정한 단어를 가린다."""

    def test_profile_comes_from_secret(self):
        with mock.patch.dict(os.environ, {"COMPANY_PROFILE": "  비밀 프로필  "}):
            self.assertEqual(main.load_profile(), "비밀 프로필")

    def test_profile_falls_back_to_local_file_then_example(self):
        env = {k: v for k, v in os.environ.items() if k != "COMPANY_PROFILE"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=True):
            local = Path(tmp) / "profile.md"
            with mock.patch.object(main, "PROFILE", local):
                self.assertIn("예시 양식", main.load_profile())
                local.write_text("내 컴퓨터 프로필", encoding="utf-8")
                self.assertEqual(main.load_profile(), "내 컴퓨터 프로필")

    def test_real_profile_is_not_in_repo(self):
        root = Path(main.__file__).resolve().parent.parent
        self.assertIn("config/profile.md", (root / ".gitignore").read_text(encoding="utf-8"))
        self.assertTrue((root / "config" / "profile.example.md").exists())

    def test_scrub(self):
        with mock.patch.dict(os.environ, {"REDACT_TERMS": "가나다, ABC Corp\nABC, x"}):
            terms = main.redact_terms()
        self.assertEqual(terms[0], "ABC Corp")       # 긴 단어 먼저
        self.assertNotIn("x", terms)                  # 한 글자는 무시 (엉뚱한 곳까지 가려지는 것 방지)
        ai = {"reason": "가나다의 abc corp 솔루션과 ABC 데이터", "matched_assets": ["가나다 특허"], "score": 80}
        out = main.scrub(ai, terms)
        self.assertEqual(out["reason"], "○○의 ○○ 솔루션과 ○○ 데이터")
        self.assertEqual(out["matched_assets"], ["○○ 특허"])
        self.assertEqual(out["score"], 80)
        self.assertEqual(main.scrub(ai, []), ai)
