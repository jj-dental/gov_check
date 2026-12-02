"""네트워크 없이 도는 테스트.  실행: python -m unittest discover -s tests -v"""
import json
import unittest
from pathlib import Path

import yaml

from tracker import claude, main, official, util

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))


class UtilTest(unittest.TestCase):
    def test_parse_date_formats(self):
        self.assertEqual(util.parse_date("2026-12-01"), "2026-12-01")
        self.assertEqual(util.parse_date("2026.12.1"), "2026-12-01")
        self.assertEqual(util.parse_date("20261201"), "2026-12-01")
        self.assertEqual(util.parse_date("2026년 12월 1일"), "2026-12-01")
        self.assertIsNone(util.parse_date("상시"))
        self.assertIsNone(util.parse_date("2026-13-40"))

    def test_parse_period(self):
        self.assertEqual(util.parse_period("2026-12-01 ~ 2026-12-31"), ("2026-12-01", "2026-12-31"))
        self.assertEqual(util.parse_period("20261201 ~ 20261231"), ("2026-12-01", "2026-12-31"))
        self.assertEqual(util.parse_period("예산 소진 시까지"), (None, None))

    def test_normalize_url_drops_session(self):
        a = "https://www.bizinfo.go.kr/a/view.do;jsessionid=ABC123.bizinfo20?id=1"
        b = "http://bizinfo.go.kr/a/view.do?id=1"
        self.assertEqual(util.normalize_url(a), util.normalize_url(b))

    def test_regions(self):
        self.assertEqual(util.extract_regions("[서울] 기술사업화 지원"), ["서울"])
        self.assertEqual(util.extract_regions("[경기ㆍ인천] 모집 공고"), ["인천", "경기"])
        self.assertEqual(util.extract_regions("[샘플] 지역 아님"), [])
        self.assertEqual(util.extract_regions("2026년 전국 공고"), [])

    def test_extract_json(self):
        self.assertEqual(util.extract_json('설명\n```json\n[{"a": 1}]\n```\n끝'), [{"a": 1}])
        self.assertEqual(util.extract_json('결과: {"score": 80}'), {"score": 80})
        self.assertEqual(util.extract_json("```json\n[]\n```"), [])
        self.assertIsNone(util.extract_json("JSON 없음"))


class OfficialParseTest(unittest.TestCase):
    def test_bizinfo(self):
        payload = {"jsonArray": [{
            "pblancId": "PBLN_1", "pblancNm": "[서울] 테스트 지원사업 공고",
            "pblancUrl": "/web/lay1/bbs/view.do?id=1", "jrsdInsttNm": "서울특별시",
            "excInsttNm": "서울경제진흥원", "reqstBeginEndDe": "20261201 ~ 20261231",
            "creatPnttm": "2026-12-01 10:00:00", "bsnsSumryCn": "요약",
        }]}
        items = official.parse_bizinfo(payload)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertTrue(it["url"].startswith("https://www.bizinfo.go.kr/"))
        self.assertEqual((it["apply_start"], it["apply_end"]), ("2026-12-01", "2026-12-31"))
        self.assertEqual(it["regions"], ["서울"])
        self.assertEqual(it["posted_at"], "2026-12-01")

    def test_kstartup(self):
        payload = {"currentCount": 1, "data": [{
            "pbanc_sn": 123, "biz_pbanc_nm": "테스트 창업 공고", "detl_pg_url": "https://www.k-startup.go.kr/x",
            "pbanc_rcpt_bgng_dt": "20261201", "pbanc_rcpt_end_dt": "20261220", "supt_regin": "전국",
        }]}
        items = official.parse_kstartup(payload)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["apply_end"], "2026-12-20")
        self.assertEqual(items[0]["regions"], [])

    def test_unknown_shape_returns_empty(self):
        self.assertEqual(official.parse_bizinfo({"error": "bad key"}), [])
        self.assertEqual(official.parse_kstartup("not json"), [])


class FilterTest(unittest.TestCase):
    def test_prefilter(self):
        self.assertTrue(main.passes_prefilter({"title": "의료기기 기술개발 공고"}, CFG))
        self.assertFalse(main.passes_prefilter({"title": "전통시장 소상공인 의료 지원"}, CFG))
        self.assertFalse(main.passes_prefilter({"title": "청년 문화 축제 참가자 모집"}, CFG))

    def test_ascii_keyword_boundary(self):
        self.assertTrue(main.kw_hit("AI", "AI 바우처 지원"))
        self.assertTrue(main.kw_hit("AI", "의료AI 실증"))
        self.assertFalse(main.kw_hit("AI", "FAIR 참가 지원"))

    def test_region(self):
        self.assertTrue(main.passes_region({"regions": []}, CFG))
        self.assertTrue(main.passes_region({"regions": ["서울"]}, CFG))
        self.assertFalse(main.passes_region({"regions": ["경남"]}, CFG))

    def test_grade(self):
        self.assertEqual([main.grade_of(s) for s in (95, 80, 79, 60, 40, 39)],
                         ["강력추천", "강력추천", "검토", "검토", "참고", "제외"])


class UsageTest(unittest.TestCase):
    def test_cost_and_budget(self):
        u = claude.Usage(CFG["pricing"], daily_budget_usd=1.0)
        u.add("claude-haiku-5-5", {"input_tokens": 1_000_000, "output_tokens": 100_000,
                                   "server_tool_use": {"web_search_requests": 10}})
        # 입력 $0.10 + 출력 $0.05 + 검색 10회 $0.10
        self.assertAlmostEqual(u.cost_usd(), 0.25, places=4)
        u.check_budget()
        u.add("claude-sonnet-5-5", {"input_tokens": 500_000, "output_tokens": 0})
        self.assertAlmostEqual(u.cost_usd(), 1.25, places=4)
        with self.assertRaises(claude.BudgetExceeded):
            u.check_budget()

    def test_prompts_fill_all_placeholders(self):
        s = claude.load_prompt("search", lookback_days=14, today="2026-12-01", year="2026",
                               theme_name="주제", theme_query="질의", known_titles="(없음)")
        self.assertNotRegex(s, r"\{(lookback_days|today|year|theme_name|theme_query|known_titles)\}")
        for name in ("screen", "review"):
            p = claude.load_prompt(name, today="2026-12-01", profile="프로필")
            self.assertNotIn("{today}", p)
            self.assertNotIn("{profile}", p)

    def test_settings_models_have_prices(self):
        for model in CFG["models"].values():
            self.assertIn(model, CFG["pricing"])


class SampleFixtureTest(unittest.TestCase):
    def test_sample_file_is_valid(self):
        items = json.loads((ROOT / "tests" / "sample_items.json").read_text(encoding="utf-8"))
        self.assertTrue(all(i["title"].startswith("[샘플]") for i in items))


if __name__ == "__main__":
    unittest.main()
