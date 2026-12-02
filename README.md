# 정부사업 레이더

정부 지원사업 공고를 매일 찾아 점수를 매기고 표로 보여 줍니다.

- 매일 07:00(KST) GitHub Actions가 실행됩니다. Actions 탭에서 수동 실행도 됩니다.
- 결과는 `site/data/announcements.json`에 저장되고 `site/index.html`이 표로 보여 줍니다.
- 검색 주제와 대상 사이트는 `config/settings.yaml`에서 바꿉니다.

## 필요한 Secret

| 이름 | 내용 |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API 키 (필수) |
| `COMPANY_PROFILE` | 회사 프로필 본문 (필수, 양식: `config/profile.example.md`) |
| `REDACT_TERMS` | 결과에서 가릴 단어, 쉼표로 구분 (선택) |

페이지를 띄우려면 Settings → Pages의 Source를 **GitHub Actions**로 두고, 저장소 변수 `ENABLE_PAGES`를 `true`로 설정합니다.
