# stock-scan

`주식 매매 타이밍` 미니앱의 **매수타점** 탭이 읽는 전 종목 일봉 스캔 결과 저장소입니다.
무료 GitHub Actions로 한국장·미국장 마감 후 하루 한 번씩 전 종목을 스캔해
`scan_kr.json` / `scan_us.json`을 자동 커밋합니다.

- 앱 백엔드(`mini-apps/stock-timing-web-v2/app.py` → `/api/scanner`)가 아래 주소를 인증 없이 읽습니다.
  - `https://raw.githubusercontent.com/andamiro789-wq/stock-scan/main/scan_kr.json`
  - `https://raw.githubusercontent.com/andamiro789-wq/stock-scan/main/scan_us.json`

## 스캔 규칙 (앱 `analyze_stock()`과 동일)

일봉 종가 기준 4가지 매수 조건:

| 조건 | 기준 |
|---|---|
| 볼린저 %B(20, 2) | ≤ 2 |
| 스토캐스틱 %K(14) | ≤ 15 |
| CCI(20) | ≤ −130 |
| RSI(14) | ≤ 28 |

- `buyHits` = 4개 조건 중 충족 개수 (0~4)
- `score` = `round((trend + meanRev + supply + macro) / 4)` (각 0~100 클램프)
  - `trend   = clamp(50 + (price − MA20) / MA20 × 300 + (100일선 위면 +12, 아래면 −10))`
  - `meanRev = clamp(100 − RSI × 0.9 + (%B < 20이면 +15))`
  - `supply  = clamp(48 + (상승이면 +14, 아니면 −8) + min(18, (거래량배수 − 1) × 20))`
  - `macro   = clamp(78 − max(0, VIX − 14) × 3.0 − max(0, DXY − 102) × 3.8)`
- 등급
  - `strong` (강한 매수): `score ≥ 80` 또는 `buyHits ≥ 3`
  - `review` (매수 검토): `70 ≤ score ≤ 79` (strong 제외)
  - `near` (근접 상위 20): 나머지 중 `buyHits`, `score` 내림차순 상위 20종

## 구성

| 파일 | 설명 |
|---|---|
| `scan.py` | 스캐너 본체. Yahoo Finance 일봉 차트 API(`range=1y&interval=1d`)를 `curl_cffi`(Chrome TLS 위장) + 작업 스레드 4개로 호출해 429를 피합니다. |
| `data/kr_stocks.json` | 코스피·코스닥 4,345종 (`[{"symbol","name","exchange"}]`) |
| `data/us_stocks.json` | 나스닥·NYSE·CBOE·TXSE 상장 7,603종 (앱 카탈로그 10,172종에서 OTC 2,569종 제외) |
| `.github/workflows/scan.yml` | 매일 자동 실행 + 수동 실행(`workflow_dispatch`) |
| `scan_kr.json`, `scan_us.json` | 스캔 결과 (워크플로가 자동 커밋) |

## 실행 일정

| 시장 | cron (UTC) | 한국시간 | 스캔 명령 |
|---|---|---|---|
| 🇰🇷 KR | `30 7 * * 1-5` | 월~금 16:30 KST | `python scan.py --market KR` |
| 🇺🇸 US | `30 22 * * 1-5` | 화~토 07:30 KST | `python scan.py --market US` |

> GitHub Actions 무료 스케줄은 혼잡 시간대에 수십 분 지연될 수 있습니다.
> 수동 실행: Actions 탭 → **Daily stock scan** → **Run workflow** → `market` 선택(`KR` / `US` / `ALL`).

## 수동 실행 (로컬)

```bash
pip install -r requirements.txt
python scan.py --market KR                 # 한국 전 종목 (~50초)
python scan.py --market US                 # 미국 전 종목 (~90초)
python scan.py --market ALL                # 둘 다
python scan.py --market KR --limit 50 --outdir /tmp/scan-test   # 가벼운 검증
```

## 출력 JSON

```json
{
  "market": "KR",
  "asOf": "2026-12-24",
  "updatedAt": "2026-12-25 20:05 KST",
  "scanned": 3931,
  "totalCatalog": 4345,
  "failed": 414,
  "strong": [
    {"symbol": "254120.KQ", "name": "자비스", "price": 3100.0, "currency": "KRW",
     "changePct": 0.16, "score": 56, "buyHits": 4, "rsi": 22.1, "above100": false, "tier": "strong"}
  ],
  "review": [],
  "near": []
}
```

- `asOf`: 스캔한 종목들의 마지막 일봉 날짜(마지막 거래일)
- `scanned`: 실제 지표를 계산한 종목 수, `failed`: Yahoo에서 일봉을 못 받은 종목 수(상장폐지·신규·코드 변경 등)
- 비정상적으로 적게 스캔되면(시도 종목의 30% 미만) 기존 파일을 덮어쓰지 않고 작업을 실패 처리합니다.

## 참고

- `data/*_stocks.json`은 미니앱 `stock_catalog.py`의 `load_catalogs()`에서 추출한 목록입니다.
- 데이터는 Yahoo Finance에서 가져오며, 투자 판단의 참고용 지표일 뿐 투자 권유가 아닙니다.
