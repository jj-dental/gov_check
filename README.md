# 정부사업 레이더

매일 아침 Claude가 웹을 검색해 우리 회사와 관련된 정부·지자체 지원사업 공고를 찾고,
회사 프로필에 비춰 추천 점수와 이유를 매겨 한 페이지에 정리합니다.

```
매일 07:00 (GitHub Actions)
  ① Claude 웹 검색 ─ 주제 10개 × 정부·전문기관 사이트(IRIS, NTIS, 기업마당, SBA, 경과원 등)
  ② 공식 API 안전망 ─ 기업마당, K-Startup (키가 있을 때만)
  ③ 중복·마감 제거 → 새 공고만 남김
  ④ 1차 판정 (Haiku) ─ 점수, 분야, 추천 이유
  ⑤ 상세 검토 (Sonnet) ─ 70점 이상만 공고문을 열어 자격·마감·준비사항 확인
                          (페이지가 안 열리면 검색 결과로 대신 확인)
  ⑥ site/data/announcements.json 저장 → 페이지 갱신 → (선택) 슬랙 알림
```

## 공개 저장소로 쓰는 구조

이 저장소는 **공개(public)로 두어도 회사가 드러나지 않게** 만들어져 있습니다.

| | 어디에 있나 | 누가 볼 수 있나 |
|---|---|---|
| 회사 프로필 (이름, 기술, 데이터, 이력) | GitHub Secret `COMPANY_PROFILE` | 아무도 못 봄 (저장한 본인도 다시 볼 수 없음) |
| API 키 | GitHub Secret `ANTHROPIC_API_KEY` | 아무도 못 봄 |
| 코드, 검색 주제, 프롬프트 | 저장소 | 누구나 |
| 추천된 공고 목록, 점수, 추천 이유 | 저장소 + 페이지 | 누구나 |
| 실행 기록 | Actions 탭 | 누구나 |

회사가 드러나지 않게 하는 장치는 세 겹입니다.

1. 저장소 안의 어떤 파일에도 회사 이름과 프로필이 없습니다.
2. Claude에게 추천 이유를 쓸 때 회사명·제품명·내부 수치·특허·투자 계획을 쓰지 말라고 지시합니다.
3. 그래도 섞여 나올 때를 대비해, `REDACT_TERMS`에 적은 단어는 저장하기 전에 `○○`로 가립니다.

**그래도 남는 것**: 검색 주제(`config/settings.yaml`)와 추천 이유를 보면 "치과·의료기기 분야의 AI 회사"라는 정도는 짐작할 수 있습니다.
**직접 챙길 것**: 저장소 이름과 GitHub 아이디에 회사 이름을 넣지 마세요. 페이지 주소가 `https://아이디.github.io/저장소이름/`이 됩니다.

## 처음 설정 (한 번만)

### 1. API 키 준비
1. **Max 플랜 API 크레딧 받기**: claude.ai → Settings → Billing → **API credits**에서 Console 조직을 연결합니다.
   - 한 번 연결한 조직은 직접 바꿀 수 없습니다(지원팀 문의 필요). API를 처음 쓴다면 본인 조직 하나만 보이니 그걸 고르면 됩니다.
2. platform.claude.com → API Keys에서 키를 만듭니다. (`sk-ant-...`)
3. 같은 Console의 Billing 화면에서 **자동충전(auto-reload)이 꺼져 있는지** 확인합니다. 꺼져 있으면 크레딧을 다 써도 요청이 멈출 뿐 결제되지 않습니다.

### 2. GitHub 저장소
1. **공개(public)** 저장소를 만들고 이 폴더의 파일을 전부 올립니다. 저장소 이름에 회사 이름을 넣지 마세요.
   - `.github` 폴더는 점(.)으로 시작해서 Mac Finder에서는 숨겨져 있습니다. `Cmd + Shift + .`으로 보이게 한 뒤 같이 올리세요.
   - 올린 뒤 Actions 탭에 "정부사업 레이더 매일 업데이트"가 보이면 제대로 올라간 것입니다.
   - **비공개 프로필 파일(`company-profile-private.md`)은 올리지 마세요.**
2. Settings → Secrets and variables → Actions → **New repository secret**으로 아래를 등록합니다.

   | 이름 | 필수 | 넣을 값 |
   |---|---|---|
   | `ANTHROPIC_API_KEY` | 필수 | 위에서 만든 키 |
   | `COMPANY_PROFILE` | 필수 | 비공개 프로필 파일의 내용 전체 (복사해서 붙여넣기) |
   | `REDACT_TERMS` | 권장 | 공개 결과에서 가릴 단어를 쉼표로 구분. 예: `회사이름, 영문회사명, 제품이름1, 제품이름2` |
   | `BIZINFO_API_KEY` | 선택 | 기업마당 지원사업정보 API 인증키 |
   | `DATA_GO_KR_KEY` | 선택 | 공공데이터포털 K-Startup 사업공고 API 키 |
   | `SLACK_WEBHOOK_URL` | 선택 | 80점 이상 새 공고를 슬랙으로 알림 |

3. 페이지를 켭니다. (하지 않아도 수집·판정은 돌아가고, 결과는 Actions 실행 화면의 Summary에서 표로 볼 수 있습니다.)
   - Settings → Pages → Source를 **GitHub Actions**로 변경
   - Settings → Secrets and variables → Actions → **Variables** 탭 → `ENABLE_PAGES` = `true` 추가

> 저장소를 비공개(private)로 쓰고 싶다면 그대로 써도 됩니다. 다만 비공개 저장소의 GitHub Pages는 유료 플랜(Pro 이상)이 필요하고,
> 그 경우에도 페이지 주소를 아는 사람은 누구나 볼 수 있습니다.

### 3. 첫 실행
Actions 탭 → "정부사업 레이더 매일 업데이트" → **Run workflow**. 5~10분 뒤 실행 화면의 Summary에 결과 표가 나옵니다(페이지를 켰다면 페이지 주소도 함께 나옵니다).
첫날은 쌓인 공고를 한꺼번에 판정하므로 평소보다 비용이 더 듭니다.

## 고치고 싶을 때

| 바꾸고 싶은 것 | 어디를 고치나 |
|---|---|
| 추천 기준, 회사 기술·이력 | 내 컴퓨터의 비공개 프로필 파일을 고친 뒤 Secret `COMPANY_PROFILE`에 다시 붙여넣기 |
| 가릴 단어 | Secret `REDACT_TERMS` |
| 검색 주제, 검색할 사이트 | `config/settings.yaml` → `discovery.themes`, `allowed_domains` |
| 검색 지시문, 판정 지시문 | `config/prompts/search.md`, `screen.md`, `review.md` |
| 모델, 하루 예산, 점수 기준 | `config/settings.yaml` → `models`, `daily_budget_usd`, `scoring` |
| 실행 시각 | `.github/workflows/daily.yml` → `cron` (UTC 기준, KST − 9시간) |
| 페이지 디자인 | `site/index.html` |

Secret은 저장한 뒤 다시 열어 볼 수 없습니다. 프로필 원본 파일은 내 컴퓨터에 꼭 보관하세요.

## 비용

- 요금은 **웹 검색 수수료**(1,000회당 $10) + **토큰비**(Claude가 읽고 쓴 양)입니다.
- 기본 설정(검색·1차 판정 Haiku 5.5, 상세 검토 Sonnet 5.5)으로 **한 달 $40~60 이내를 예상**합니다.
  - 이 중 최대 $20~30은 공고 페이지가 안 열릴 때 검색으로 대신 확인하는 기능(`scoring.review_search_fallback`) 몫입니다. 0으로 끄면 $20~30 수준입니다.
  - 모두 추정치이며 실제 금액은 검색 결과 길이와 새 공고 수에 따라 달라집니다.
- 검색 모델을 Sonnet 5.5로 올리면 한 달 $60~70 정도가 더 듭니다.
- `daily_budget_usd`(기본 $3)를 넘으면 그날 남은 호출을 건너뜁니다.
- 매일 쓴 호출 수와 추정 비용이 페이지 맨 아래와 실행 Summary에 표시됩니다. 정확한 금액은 Console의 Usage 화면에서 확인하세요.
- 공개 저장소의 GitHub Actions와 GitHub Pages는 무료입니다.

## 첫 주에 확인할 것

이 코드는 가짜 응답으로 전체 흐름을 테스트했지만, **실제 Claude API와 정부 사이트에는 아직 한 번도 연결해 보지 않았습니다.**
첫 실행 뒤 Summary의 "오류" 부분과 Actions 로그에서 아래를 확인하세요.

1. **검색이 400 오류로 실패하면**: 검색 모델이 웹 검색을 지원하지 않는 경우입니다. `settings.yaml`의 `models.search`를 `claude-sonnet-5-5`로 바꾸세요.
2. **공고가 0건이면**: `allowed_domains`가 너무 좁을 수 있습니다. 목록을 줄이거나 지우고 다시 돌려 보세요.
3. **기업마당·K-Startup이 0건이면**: API 응답 필드명이 코드의 가정과 다를 수 있습니다(`tracker/official.py`).
4. **웹 검색 수수료가 Max 크레딧에서 빠지는지**: 공식 문서에 명시가 없습니다. Console Billing에서 확인하세요.
5. **추천이 엉뚱하면**: 프로필의 "추천 기준"과 "제외" 항목을 구체적으로 고치는 게 가장 효과가 큽니다.
6. **추천 이유에 회사 이름이나 제품 이름이 보이면**: 그 단어를 `REDACT_TERMS`에 추가하세요. 이미 저장된 결과는 `site/data/announcements.json`에서 직접 지워야 합니다.
7. **IRIS처럼 자바스크립트로 그리는 페이지와 HWP 첨부파일**은 상세 검토에서 열리지 않습니다. 이때는 검색 결과로 대신 확인하고 "검색으로 확인함"으로 표시하며, 그것도 안 되면 "공고문은 아직 열어보지 않음"으로 남습니다. 어느 쪽이든 자격·마감일은 원문에서 다시 확인하세요.

## 내 컴퓨터에서 테스트

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v                              # 네트워크 없이 도는 테스트
python -m tracker.main --sample tests/sample_items.json --no-claude   # 가짜 공고로 페이지 채워 보기
python -m http.server 8000 --directory site                           # http://localhost:8000 에서 확인

# 실제 호출 (새 공고 5건만). 프로필은 config/profile.md 로 저장해 두면 읽습니다. 이 경로는 저장소에 올라가지 않습니다.
ANTHROPIC_API_KEY=sk-ant-... python -m tracker.main --limit 5
```

샘플로 채운 뒤에는 `site/data/announcements.json`을 `{"items": []}`로 되돌리고 `data/state.json`을 지우세요.
