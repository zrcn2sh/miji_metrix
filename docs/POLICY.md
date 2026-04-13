# Miji-Metrix 정책·수식 요약

본 문서는 코드에 반영된 **비즈니스·리스크 규칙과 수식**을 정리한 것이다.  
**비밀번호·API 시크릿·토큰 값은 기록하지 않으며**, 필요한 경우 로컬 `.env`에만 둔다.

---

## 1. 구성 요소

| 영역 | 역할 |
|------|------|
| `agents/scanner` | 유니버스 선정·필터 |
| `agents/analyst` | 뉴스 + LLM 감성·의사결정 |
| `agents/executor` | 브로커 주문·보유 모니터링 |
| `common` | 로그, 텔레그램, Redis 쿨다운, Alpaca 분할 매매 설정 등 |

---

## 2. 환경 변수 (이름만; 값은 비공개)

설정 **이름**만 나열한다. 실제 값은 절대 문서에 적지 않는다.

- **Alpaca**: `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, `APCA_API_BASE_URL` 등 (SDK와 동일한 접두)
- **Google AI**: `GOOGLE_API_KEY`, 선택 `GEMINI_MODEL`
- **Redis**: `REDIS_URL`, 선택 `LAST_TRADE_COOLDOWN_SEC`, 선택 `LAST_SELL_COOLDOWN_SEC`, 선택 `SCANNER_TARGET_STOCKS_REDIS_KEY` (기본 키 이름 `target_stocks`)
- **Telegram**: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, 선택 `TELEGRAM_BALANCE_COMMAND`, `TELEGRAM_SCANNER_COMMAND`, `TELEGRAM_NEWS_COMMAND`, `TELEGRAM_ANALYST_COMMAND`, `TELEGRAM_RUN_COMMAND`(명령 이름 충돌 없이 서로 달라야 함)
- **실행기(선택)**: `EXECUTOR_SUBMIT_BUYS_ONLY_WHEN_MARKET_OPEN` — 켜면 Alpaca `GET /v2/clock` 의 정규장 개장 중에만 매수 `submit_order` 호출(비개장 시 호출 생략·대기 주문 없음). 매도·손절·익절 `close_position` 은 적용하지 않음.
- **실행기(선택)**: `EXECUTOR_ORDER_FILL_POLL_SEC`, `EXECUTOR_ORDER_FILL_TIMEOUT_SEC` — 주문 후 체결 상태 확인 폴링 간격(초)·최대 대기시간(초). 미설정 시 기본 5초·120초.
- **실행기(선택)**: `ANALYST_NEW_BUY_SCORE_MIN`, `ANALYST_ADD_BUY_SCORE_MIN`, `ANALYST_EXIT_SCORE_LT` — 신호 히스테리시스 문턱(신규/추가 매수 하한, 점수 기반 청산 하한)
- **실행기(선택)**: `EXECUTOR_BUY_CONFIRMATION_COUNT`, `EXECUTOR_SELL_CONFIRMATION_COUNT` — 같은 방향 신호 연속 확인 횟수(기본 2/2)
- **실행기(선택)**: `EXECUTOR_MIN_HOLD_SEC_FOR_AI_SELL` — AI 점수/신호 기반 매도 전 최소 보유 시간(초, 기본 7200)
- **애널리스트(선택)**: `ANALYST_SCORE_EMA_ALPHA` — 직전 점수 EMA 가중치(기본 0.3)
- **스캐너**: `SCANNER_CANDIDATE_FORWARD_PE_MAX`, `SCANNER_CANDIDATE_MARGIN_MIN`, `SCANNER_CANDIDATE_POOL_MAX`, `SCANNER_FINAL_TOP_N`, `SCANNER_MIJI_MARGIN_WEIGHT`, `SCANNER_TARGET_STOCKS_REDIS_KEY`
- **분할 매매**: `ALPACA_ENABLE_FRACTIONAL`

---

## 3. 스캐너 (`scanner`)

### 3.1 유니버스

- 위키에서 **S&P 500 전체**(약 503종) 심볼을 읽고, 종목마다 **yfinance** `info`로 지표를 조회한다. 요청 시 **User-Agent**를 붙여 위키 HTML을 받는다.

### 3.2 Redis `target_stocks`

- 스캔이 끝날 때마다 **추천 종목 심볼 목록**을 Redis에 저장한다 (기본 키 `target_stocks`, 이름은 `SCANNER_TARGET_STOCKS_REDIS_KEY`로 변경 가능).
- 애널리스트는 이 목록과 Alpaca 보유 심볼의 **합집합**을 분석 대상으로 쓴다.

### 3.3 실행 단위 (파일 캐시 없음)

- 하루 **소수 번**(예: cron 3회)만 돌리므로 **매 실행마다 S&P 500 전체를 새로 조회**한다. `data/scanner_cache.json` 같은 **파일 캐시는 사용하지 않는다** (과거 결과 재사용 없음).

### 3.4 실행 시각 (미국 동부 ET, 권장)

- 정규장 **월~금 09:30–16:00** (NYSE/NASDAQ)을 기준으로, 하루 **3회** 실행을 권장한다.
  - **장 시작 30분 전**: **09:00** ET  
  - **장 중간**(세션 시간의 중점): **12:45** ET (09:30 + 3h15m)  
  - **장 마감 1시간 전**: **15:00** ET  
- 서버 `cron` 예시는 **`scripts/crontab.example`** 에 둔다 (스캐너·애널리스트·Docker 변형 포함).  
  **권장 방식**은 cron을 15분 주기로 호출하고 `scripts/run_scanner_when_et.sh`에서 `America/New_York` 기준 시각(기본 `09:00,12:45,15:00`)을 판정해 실행하는 방법이다. 이렇게 하면 `CRON_TZ` 해석 차이(배포 환경별 cron 구현 차이)에 덜 민감하다. 레거시 스캐너만 예시는 `scripts/scanner_crontab.example`.
- 실제 실행은 `scripts/run_scanner.sh` (프로젝트 루트·venv)로 통일할 수 있다. 애널리스트는 **상시 모니터**(`analyst.py --monitor`)를 쓰면 cron이 필요 없고, 배치만 쓸 때는 `scripts/run_analyst.sh`를 **스캐너 직후**(예: 15분 뒤) 등에 맞추면 자연스럽다.
- **조기 종료일**(예: 13:00 ET 종료)이나 **휴장일**에는 위 시각이 의미와 맞지 않을 수 있으니 필요 시 수동 조정한다.

### 3.5 텔레그램 알림

- 실행 직후 첫 줄에 **`YYYYMMDD_추천종목(N건)`** (날짜는 미국 동부 ET 기준) 형식의 제목을 붙인다.
- 본문은 줄마다 **`티커_기업명 [Miji 점수]`** 형식. 메시지가 길면 **(이어서)** 로 나누어 전송한다.

### 3.6 후보 필터 (완화·상대 순위용)

- **`forwardPE` < 35** (`SCANNER_CANDIDATE_FORWARD_PE_MAX`, 기본 35) **이고 ≥ 1** (yfinance 비정상 저PER 완화).  
- **`operatingMargins` > 0.1** (`SCANNER_CANDIDATE_MARGIN_MIN`, 10% 수준; 퍼센트로 오면 소수로 정규화).  
- 위를 만족하는 종목이 **후보군**(대략 수십 개 수준을 목표). 후보가 많으면 **시가총액 내림차순**으로 **`SCANNER_CANDIDATE_POOL_MAX`**(기본 50)개만 남긴 뒤 순위를 매긴다.

### 3.7 Miji-Score 및 최종 선정

- 후보 중 **PEG를 계산할 수 있는 종목**만 점수 부여(공식 `pegRatio` 우선, 없으면 `forwardPE`/성장률로 **추정 PEG**, `pegRatio_source` 참고). PEG가 없으면 해당 종목은 점수 제외.  
- **Miji-Score** = `(1 / max(PEG, ε)) + (operatingMargins × w)` — PEG가 낮을수록, 영업이익률이 높을수록 고득점. **`SCANNER_MIJI_MARGIN_WEIGHT`**(기본 **2**)가 `w`.  
- Miji-Score **내림차순** 상위 **`SCANNER_FINAL_TOP_N`**(기본 **10**)만 최종 추천·Redis `target_stocks`·애널리스트로 전달.  
- 로그에는 **Miji-Score, forwardPE, pegRatio, operatingMargins, marketCap** 등을 남긴다.

---

## 4. 애널리스트 (`analyst`)

### 4.0 실행 방식 (배치 vs 상시 모니터)

- **배치(1회)**: `analyst.py` 인자 없이 한 번 실행 — cron 등과 조합 가능.
- **상시 모니터(권장)**: `analyst.py --monitor` 로 무한 루프. **`ANALYST_MONITOR_INTERVAL_SEC`**(또는 `--interval-sec`)마다 Redis·보유 합집합을 다시 읽고, 티커별로 뉴스를 조회한다. 뉴스가 없거나 직전 스냅샷과 같으면 Gemini를 호출하지 않는다(§4.2). 텔레그램은 기본적으로 **이번 주기에 Gemini가 한 번이라도 호출된 경우에만** 보낸다(`--monitor-telegram-always` 로 매 주기 전송 가능).
- 모니터 프로세스와 **cron으로 같은 애널리스트 배치를 동시에** 돌리지 않는 것이 좋다(중복 yfinance 호출).
- 분석 결과(`analyst_output.json`) 저장이 끝나면, 기본값으로 실행기의 **주문 단계 + 리스크 점검**을 즉시 1회 트리거한다(장중 구간일 때). 필요 시 `EXECUTOR_TRIGGER_ON_ANALYST=false`로 끌 수 있다.

### 4.1 입력

- **기본(CLI 티커 미지정)**: Redis **`target_stocks`**(스캐너가 마지막으로 저장한 추천 종목)와 Alpaca **현재 보유 포지션** 심볼의 **합집합**.
- **CLI로 티커를 직접 넣은 경우**: 그 목록만 분석 (기존 동작).
- **합집합이 비어 있으면** Gemini·뉴스(yfinance)를 호출하지 않고, `analysis_skipped: true`인 JSON만 기록한다.
- 보유 여부·평가액은 Alpaca **포지션 조회**로 채운다 (미보유면 평가액 없음).

### 4.1a 보유 종목 프롬프트

- 보유 중인 종목 분석 시에는 LLM 사용자 프롬프트에 **매도·청산 시점 판단에 집중**하라는 문구를 추가한다.

### 4.2 뉴스

- `yfinance` **최신 뉴스** (기본 **5건**/티컱).
- **제목·요약이 모두 비어 있는 항목만** 있거나 실질적으로 **신규 뉴스가 없으면** Gemini를 호출하지 않으며, 해당 티커에 대해 **판단을 내리지 않는다** (`skipped_no_news`). 실행기는 이 티커에 대해 **매수·매도 신호를 적용하지 않으며**, 보유 청산 판단용 **AI 점수도 사용하지 않는다** (`ai_score` 미적용).
- **제목 해시(새 뉴스 여부)**: yfinance로 가져온 **의미 있는 기사**(제목·요약 중 하나라도 비어 있지 않음)의 **제목(Title)만** 모아 정렬 후 SHA256 한 개로 만든다. Redis `analyst:last_title_hash:{티컱}` 및 **`data/analyzed_news.json`** 에 저장된 **마지막 분석 해시**와 같으면 **Gemini를 호출하지 않는다** (`skipped_no_news`, `skipped_duplicate_news`). 로그에 `No new updates (title hash unchanged)`. 발행 시각(최근 N시간)으로는 걸러내지 않는다.
- **유사 제목 중복 제거**: Gemini 입력 전 뉴스 제목을 정규화(소문자·특수문자 제거)해 중복을 1건으로 합친다(첫 항목 유지). 제목 해시 계산도 이 중복 제거 결과를 사용한다.
- **해시 갱신**: **Gemini 분석이 성공한 뒤에만** 해시를 갱신한다. yfinance 직후·Gemini 직전에 해시 비교를 수행한다.
- **직전 스냅샷**: 각 실행이 `data/analyst_output.json`을 덮어쓰기 **직전**, 동일 파일에 있던 **동일 티커** 행의 `ai_score`, `trade_signal`, `final_action`, `ai_reason`을 읽어 Gemini 사용자 프롬프트에 넣는다(첫 실행·해당 티커 없으면 생략). 연속 판단에 쓴다.
- **상충 뉴스·유보**: 호재·악재가 동시에 뚜렷해 단정이 어렵다고 판단되면 공격적 매수·매도를 피하고 **유보** — 미보유는 `WAIT`, 보유는 `HOLD`, 점수는 보수·중립에 가깝게. 시스템·사용자 프롬프트로 LLM에 지시한다.

### 4.3 LLM 출력 (개념)

- **점수** `score`: 대략 **-100 ~ +100** 정수.
- **`action`** (보유 여부에 따라 다른 집합):
  - **보유 중**: `ADD_BUY` | `HOLD` | `SELL`
  - **미보유**: `NEW_BUY` | `WAIT`

### 4.4 내부 매핑 (`trade_signal` → `final_action`)

- `NEW_BUY`, `ADD_BUY` → **`BUY`** (실행기에서 신규/추가로 구분)
- `SELL` → **`SELL`**
- 그 외 → **`HOLD`**

### 4.5 가변 매수 금액/점수 안정화 (실행기와 연동)

- Gemini 점수는 직전 점수와 EMA로 평활화한다.

  \[
  \text{smoothed\_score} = \alpha \cdot \text{new\_score} + (1-\alpha)\cdot \text{prev\_score}
  \]

  여기서 \(\alpha\)는 `ANALYST_SCORE_EMA_ALPHA`(기본 0.3).

- 실행기 notional 매수 하한(히스테리시스):
  - `NEW_BUY`: `ai_score >= ANALYST_NEW_BUY_SCORE_MIN` (기본 78)
  - `ADD_BUY`: `ai_score >= ANALYST_ADD_BUY_SCORE_MIN` (기본 82)
- 달러 notional:

  \[
  \text{notional} = \mathrm{clip}(\text{ai\_score},\, \text{signal\_min},\, 100)
  \]

  즉 문턱점수 이상에서 **점수값(달러)** 로 매수한다.

### 4.6 Redis 매수 쿨다운

- 매수 성공 직후 실행기가 Redis에 기록.
- 키 패턴: **`last_trade:{TICKER}`** (티커만 노출, 실제 값·비밀 아님).
- TTL ≈ **`LAST_TRADE_COOLDOWN_SEC`** (기본 **3600초**).
- 해당 티커가 쿨다운 중이면 **Gemini 분석을 생략**하고(`skipped_cooldown`), 결과는 `WAIT`에 가깝게 처리한다.
- 전량 매도 성공 시 실행기는 Redis **`last_sell:{TICKER}`** 를 기록한다(재진입 쿨다운, TTL=`LAST_SELL_COOLDOWN_SEC`, 기본 10800초).
- 실행기는 포지션 최초 진입 시각을 Redis **`position:first_buy_ts:{TICKER}`** 로 기록하며, AI 신호/점수 기반 매도 전에 최소 보유시간(`EXECUTOR_MIN_HOLD_SEC_FOR_AI_SELL`)을 검사한다.

---

## 5. 실행기 (`executor`)

### 5.0 에이전트 가동 시간·텔레그램

- **실행기**(`executor.py`)와 **애널리스트 모니터**(`analyst.py --monitor`)는 미국 **정규장 개장 30분 전(ET) ~ 해당 일 정규장 종료 시각**까지만 주기 동작한다(`common/us_market_hours.py` 의 `agents_should_run_now_et`, Alpaca `/calendar` 로 개장·종료·조기 종료 반영). 그 외 시간에는 대기(분당 로그) 후 재확인한다.
- 로컬·테스트 시 **`MIJI_IGNORE_MARKET_HOURS=true`** 로 시간 제한을 끌 수 있다.
- **텔레그램 명령 봇**(`/balance`, `/scan`, `/news`, `/analyst`, `/run`, `common/telegram_balance_bot.py`)은 위 스케줄과 **무관**하게 항상 떠 있으며, **사용자가 명령한 때만** 잔고·스캐너 등을 실행한다. `/run` 은 스캐너 → 애널리스트 → 실행기 순서이며, 장전·비개장 사유는 **실행기·분석 단계의 기존 텔레그램 보고**에 따른다(Docker에서 Redis 대기 없이 기동 가능).

### 5.1 분석 결과 파일

- **분석 출력·실행기 입력**: `data/analyst_output.json` — 애널리스트가 매 실행(배치·모니터 주기)마다 갱신. 실행기는 이 파일을 읽어 매수·매도 신호 및(모니터링 시) 분석 점수 기반 청산에 반영한다.
- 유효성: `generated_at`이 **당일(ET)·Alpaca 기준 매매일**이어야 하며, `analysis_skipped: true`인 스냅샷은 매매에 사용하지 않는다.
- 장 시작 직후처럼 실행기가 먼저 기동된 경우, 당일 ET 스냅샷이 준비될 때까지 실행기는 주문 단계를 주기적으로 재시도한 뒤 주문을 적용한다.
- 휴장일/초단축일 등은 **시간만으로는 알 수 없음**. `APCA_API_*` 가 있으면 Alpaca **`GET /v2/calendar`** 로 해당 날짜가 매매일인지 보조한다(실패 시 요일만 사용). **`GET /v2/clock`** 으로 현재 장 개장 여부(`is_open`)도 조회 가능하다(`common/alpaca_calendar.py`).
- 경로에 비밀·포지션 정보가 섞일 수 있음 → **공유 금지**.

### 5.2 주문 전 공통

- **`api.list_positions()`** 로 최신 보유 확인.
- 선택: Alpaca **`fractional_trading=true`** 설정 (`ALPACA_ENABLE_FRACTIONAL`).

### 5.3 신호 해석 (`infer_trade_signal`)

- `trade_signal` 필드가 있으면 우선.
- 없으면 레거시: `final_action` + `is_holding`으로  
  `BUY` → `NEW_BUY` 또는 `ADD_BUY` 등으로 보정.

### 5.4 매수

| 신호 | 조건 | 비고 |
|------|------|------|
| **NEW_BUY** | 미보유, Redis 쿨다운 **아님** | 점수 기반 notional |
| **ADD_BUY** | 보유 중, **포지션 평가액 ≤ $300** | 초과 시 추가 매수 안 함 |

- 두 매수 신호 모두 **같은 방향 연속 확인**(`EXECUTOR_BUY_CONFIRMATION_COUNT`, 기본 2회) 후에만 실행한다.
- `NEW_BUY`는 매수 쿨다운(`last_trade`)뿐 아니라 **매도 후 재진입 쿨다운**(`last_sell`)도 비활성일 때만 실행한다.
- 실주문 금액 상한은 AI notional과 Alpaca 계좌 **현금 `cash`** 의 최소로 맞춘다. **`buying_power`(신용·레버 포함)** 는 상한에 쓰지 않는다.
- 매수 요청은 상한 금액을 기준으로 **`notional`(USD 금액)** 으로 전송한다(시장가).  
  실행 로그·텔레그램에는 기준가(조회 가능 시), 목표 금액(notional), 추정 수량(목표 금액/기준가)을 함께 남긴다.
- 선택: **`EXECUTOR_SUBMIT_BUYS_ONLY_WHEN_MARKET_OPEN`** 가 켜지면 정규장 비개장 시 **매수 주문 API를 호출하지 않음**(접수·익일 체결 대기 주문을 만들지 않음). Alpaca **`GET /v2/clock`** 의 `is_open` 기준.
- 주문 제출 직후 체결을 확정하지 않고, `get_order` 폴링으로 **체결 상태를 추적**한다(기본 5초 간격, 최대 120초).  
  - `filled`/`partially_filled`: 체결 수량·금액으로 보고  
  - `accepted` 등 진행중 상태로 타임아웃 시: 미체결(체결 0) 상태로 보고  
  - `rejected`/`canceled`/`expired`: 거부·취소 상태로 보고
- 매수 체결 수량이 0보다 클 때만 Redis `last_trade:{TICKER}` 갱신.

### 5.5 매도 (신호)

- `SELL` → 해당 심볼 **전량** 청산(시장가).
- `SELL` 신호는 **연속 확인**(`EXECUTOR_SELL_CONFIRMATION_COUNT`, 기본 2회)과 최소 보유시간(`EXECUTOR_MIN_HOLD_SEC_FOR_AI_SELL`)을 통과해야 실행한다.
- 매도(신호·손절·익절 포함)도 주문 후 `get_order` 폴링으로 체결 상태를 추적해 텔레그램에 반영한다.

### 5.6 수익률 정의 (모니터링)

- 포지션 단위:

  \[
  \text{수익률(\%)} = \frac{\text{unrealized\_pl}}{\text{cost\_basis}} \times 100
  \]

  (`cost_basis`가 0 이하면 0% 처리.)

### 5.7 모니터링 루프 (기본 **60초**)

우선순위 순서:

1. **손절**: 수익률 **≤ -5%** → **전량** 매도 (Panic).
2. **전량 청산**:  
   - 수익률 **≥ +15%**, **또는**  
   - 최신 analyst JSON의 해당 종목 **`ai_score` < `ANALYST_EXIT_SCORE_LT`** (기본 30; 단, 해당 행이 **유효한 Gemini 분석 결과**일 때만 — `skipped_no_news` / `skipped_cooldown` / `error` 등으로 분석이 생략·실패한 행의 점수는 청산 판단에 쓰지 않음). 점수 기반 청산은 최소 보유시간(`EXECUTOR_MIN_HOLD_SEC_FOR_AI_SELL`)을 통과한 경우에만 적용  
   → **전량** 매도.
3. **1차 분할 익절** (심볼당 **1회**):  
   - 수익률 **≥ +7%** 이고 아직 50% 매도 전이면  
   - 보유 수량의 **50%** 시장가 매도.

- `data/executor_tier_state.json`에 **1차 익절 완료 여부** 저장 (경로만 공개, 내용은 계좌와 연동되므로 외부 유출 주의).
- 리스크 점검은 애널리스트 결과 저장 직후 트리거 경로(§4.0)에서 수행한다(주기 1분 폴링 기본 비활성). 필요 시 실행기를 `--monitor-only`로 실행해 1분 루프를 강제로 사용할 수 있다.
- 동일 심볼·동일 방향의 미체결(open) 주문이 이미 있으면 중복 주문을 방지하기 위해 해당 주문은 스킵한다.

### 5.8 텔레그램

- 포맷: `[Miji-Metrix Report]` + 실행 줄 + Equity(잔고) + 보유 수익률 목록.
- 실행 줄에는 **실제 체결된 매수/매도 이벤트만** 포함한다. 정보 변화 없음·스킵·미체결(체결 0)·단순 상태 메시지는 보내지 않는다.
- 모니터링에서 **이벤트별**로 별도 메시지를 보낼 수 있다(분할 익절·손절 등 문구 포함).

---

## 6. 공통 보안·로그

- 로그에 **API 키·토큰·채팅 ID 값**이 찍히지 않도록 마스킹 모듈이 있다.
- **`.env`는 버전 관리에 넣지 않는다** (`.gitignore`).

---

## 7. 변경 시 (동기화)

- 상수·수식은 코드(`executor.py`, `scanner.py`, `analyst.py`, `trade_redis.py` 등)가 **단일 출처**이다.
- 본 문서와 불일치하면 **코드가 우선**이다.
- **정책 관련 코드를 수정할 때는 같은 작업에서 본 문서를 반드시 갱신**한다 (프로젝트 `.cursorrules`의 `docs/POLICY.md` 항목과 동일).
- 문서에는 비밀 값을 넣지 않는다 (위 「환경 변수」「공통 보안·로그」 절 참고).

---

*마지막 동기화: 2026-04-08 (ET 게이트 스케줄 + 실행기 체결상태 폴링)*
