# 정부사업 공고 모음

정부 지원사업 공고를 매일 찾아 점수를 매기고 표로 보여 줍니다.

- 매일 07:00(KST) GitHub Actions가 실행됩니다. Actions 탭에서 수동 실행도 됩니다.
- 결과는 `site/data/announcements.json`에 저장되고 `site/index.html`이 표로 보여 줍니다.
- 공고는 두 길로 찾습니다. 부처·기관 공고 게시판을 직접 읽고(`boards`), 주제별로 웹 검색을 합니다(`discovery`).
- 통합 공고는 세부 사업별로 나눠 보여 주고, 세부 사업의 개별 공고가 뜨면 새 공고로 잡습니다.
- 게시판 목록, 검색 주제, 대상 사이트는 `config/settings.yaml`에서 바꿉니다.

## 필요한 Secret

| 이름 | 내용 |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API 키 (필수) |
| `COMPANY_PROFILE` | 회사 프로필 본문 (필수, 양식: `config/profile.example.md`) |
| `REDACT_TERMS` | 결과에서 가릴 단어, 쉼표로 구분 (선택) |

페이지를 띄우려면 Settings → Pages의 Source를 **GitHub Actions**로 두고, 저장소 변수 `ENABLE_PAGES`를 `true`로 설정합니다.
