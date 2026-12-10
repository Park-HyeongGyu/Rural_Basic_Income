# Rural Basic Income Web

농어촌기본소득 연구용 자체 호스팅 웹 프로젝트입니다.

이 문서는 `v0.4.0` 기능과 `v0.4.1` 개발 내용을 기준으로 합니다. 공공 API와 수동 CSV에서 수집한 자료를 PostgreSQL에 저장하고, SQL 정제 후 웹에서 지역 지표 조회와 traditional TWFE DiD·Event Study 분석을 제공합니다.

v0.4.0은 v0.3.1의 인구이동 OD·생활인구 파이프라인에 웹용 인구이동 집계, 시행지역 지도 표시, Markdown 정보 게시판, 한·영 UI 전환을 추가합니다.

## Branch Workflow

- `main`: 안정 릴리즈 기준점
- `v0.4.1`: v0.4.1 수집·정제 수정 및 주택 raw 수집 통합 브랜치
- `feat/<version>-*`: 해당 버전 통합 브랜치에서 분기하는 개별 기능 브랜치

기능 브랜치의 변경을 버전 통합 브랜치에 모으고, 검증 후 `main`에 통합합니다.

## Scope

이미 구현된 v0.1.0 기능:

- FastAPI health check
- PostgreSQL 연결
- KOSIS 인구, 이동, 세대 raw import
- raw to clean SQL transformation
- 지역 목록 및 시계열 API
- Jinja2, Vanilla JavaScript, Plotly.js 기반 그래프
- Podman Quadlet 배포 골격

v0.2.0에서 구현한 방향:

- worker 중심 구조 정리
- 수동 데이터 갱신 command path 추가
- source x period 단위 raw transaction
- dataset SQL file 단위 clean transaction 유지
- KOSIS 인구, 이동, 세대 source 분리
- 전력사용량, 지역화폐 결제정보 source 추가
- 전력사용량, 지역화폐 결제정보 clean SQL 추가
- 신규 clean table을 기존 웹에서 조회
- CSV export 기반 마련, DTA export prototype 보존

v0.3.0에서 구현한 방향:

- canonical `rbi` CLI
- `rbi update --latest`
- `rbi clean --rebuild`
- `rbi status`
- `rbi export`
- `--latest` 범위 전체 scan 후 성공 source-period만 skip
- update-level advisory lock
- host user systemd timer가 `podman exec rbi-web rbi update --latest` 실행
- scheduled updater container 제거
- PyFixest 기반 traditional TWFE DiD 및 event-study core
- clean table에서 선택 region, period, filter만 읽는 analysis data loader
- Redis/Celery 기반 비동기 analysis task queue
- analysis API와 polling frontend
- 지도 기반 treatment/control 및 지표 지역 선택
- 지표와 분석의 저장, 불러오기, 업데이트, 삭제
- `age`, `sex` checkbox 다중 선택
- professor-facing CSV export

v0.3.1에서 구현한 방향:

- 행정안전부 `지역별 인구이동 현황` source adapter
- `migration_od` 기본 raw/update source
- month x destination sido x origin sido x page 단위 API 요청
- `raw.migration_od`와 `raw_json.payloads` 원본 보존
- `clean_inflow*`, `clean_outflow*` 8개 OD clean table
- origin/destination 양쪽 region mapping
- 같은 canonical 시군구 내부 이동 clean 제외
- 생활인구 CSV 수동 import command
- file SHA-256 기반 living population 중복 import 방지
- `raw.living_population` long raw table
- `clean_living_population`, `clean_living_population_age`
- 생활인구 `*` suppression을 NULL + boolean flag로 보존
- 신규 raw/clean table export 포함
- OD table의 기존 dashboard/analysis accidental exposure 방지

v0.4.0에서 추가한 기능:

- 지표·분석 지도에서 1차·2차 시행지역 표시와 범례, 시작월·첫 지급일 등 지역별 메타데이터 표시
- 상세 OD clean table에서 지역별 월 시계열을 만드는 `migration_web` clean dataset
- `clean.clean_inflow_web`, `clean.clean_outflow_web`의 총 이동·30만 이상 지역·인구감소지역·기타 지역별 집계
- 웹용 인구이동 집계를 일반 지표 및 분석 outcome option에 제공
- 웹용 집계 table의 CSV export 제외와 해당 dataset만 변경된 경우 불필요한 자동 export 방지
- Markdown 정보 글 작성·목록·상세 조회와 PostgreSQL `board.info` 저장
- 한·영 UI 전환 및 브라우저별 언어 선택 유지

v0.4.1에서 구현한 내용:

- 행정구역 개편에 따른 정제 지역 매핑 수정
- 인구이동 OD의 월별 시도 코드 적용과 전국 요청·페이지 완전성 검증
- 지역화폐 pagination 수정 및 익월 5일부터 수집하는 정책 적용
- 기간을 제한한 clean rebuild와 실패한 raw 강제 갱신의 기존 자료 보존 검증
- `--latest` 기본 탐색 시작월을 `202401`로 변경
- 주택 매매·전월세 8종 raw 수집, XML 원문 보존 및 raw CSV export

현재 제외하는 기능:

- updater container
- data update Celery task
- container 내부 cron/systemd timer
- 로그인 및 관리자 페이지
- React 또는 Vue 기반 SPA
- 별도 migration framework
- 상세 OD 행렬 전용 frontend
- OD flow map
- 생활인구 전용 dashboard redesign
- `from_*` 또는 `to_*` 차원이 있는 상세 OD table을 일반 시계열·분석 option에 추가
- traditional TWFE DiD·Event Study 이외의 신규 추정기

## Repository Layout

```text
.
├── Containerfile
├── README.md
├── deploy/
│   ├── quadlet/
│   └── systemd/
├── docs/
├── scripts/
├── sql/
│   └── clean/
├── src/
│   └── rural_basic_income/
│       ├── analysis/
│       ├── board/
│       ├── db/
│       ├── indicators/
│       ├── worker/          # sources, importers, resources
│       └── web/
└── tests/
```

`docs/AI/`는 ignored 경로이며 ChatGPT Work와 Codex 사이의 handoff 문서에만 사용합니다.
`src/rural_basic_income/worker/`가 데이터 다운로드, raw 적재, clean SQL 실행을 담당합니다.
`src/rural_basic_income/analysis/`는 분석 specification, panel loader, regression core, Celery task, cache를 담당합니다.
`src/rural_basic_income/indicators/`는 저장된 지표 같은 지표 관련 server-side 기능을 담당합니다.
`src/rural_basic_income/board/`는 정보 게시판 저장과 Markdown 렌더링을 담당합니다.
`scripts/`는 인구이동 OD 정제 SQL 생성 등 개발용 도구를 포함합니다.

데이터 흐름은 다음과 같습니다.

```text
공공 API / 생활인구 CSV
  → worker / rbi CLI
  → PostgreSQL raw_json · raw · metadata
  → sql/clean/*.sql
  → PostgreSQL clean
      ├── FastAPI → 지표 시계열 · 지도
      ├── Celery 분석 worker → Redis 결과 cache → 분석 화면
      └── rbi export → CSV
```

PostgreSQL은 연구 데이터와 저장된 지표·분석·정보 글의 기준 저장소입니다.
Redis는 Celery broker, result backend, 분석 cache에 사용합니다. 데이터 갱신은
Celery가 아니라 `rbi` CLI와 host user systemd timer가 담당합니다.

## Local Development

The application image uses Python 3.13. The supported local Python versions are 3.11, 3.12, and 3.13 (`>=3.11,<3.14` in `pyproject.toml`).

Install the project with development dependencies:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
```

Run the web server:

```bash
.venv/bin/uvicorn rural_basic_income.web.main:app --reload
```

Check the live health endpoint:

```bash
curl http://127.0.0.1:8000/health/live
```

When PostgreSQL is running, check the readiness endpoint:

```bash
curl http://127.0.0.1:8000/health/ready
```

## Local PostgreSQL

The local database settings are:

```text
POSTGRES_USER=rbi
POSTGRES_PASSWORD=passrbi
POSTGRES_DB=rural_basic_income
POSTGRES_HOST=127.0.0.1
POSTGRES_PORT=5432
```

The actual `.env` file is ignored by Git. Use `.env.example` as the shared template.

The development Quadlet files are in `deploy/quadlet/`. PostgreSQL uses the named volume `rbi-postgres-data` for database files:

```ini
Volume=rbi-postgres-data:/var/lib/postgresql/data
```

To install and start the PostgreSQL user service manually without the web container:

```bash
mkdir -p ~/.config/containers/systemd
cp deploy/quadlet/rbi-pod.pod deploy/quadlet/rbi-postgres.container ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start rbi-pod.service
systemctl --user start rbi-postgres.service
systemctl --user status rbi-postgres.service
```

## Current Data Commands

Put API keys in the ignored local `.env` file:

```env
KOSIS_API_KEY=your-api-key
KEPCO_API_KEY=your-api-key
DATA_GO_KR_API_KEY=your-api-key
EXPORT_CSV_DIR=/export/csv
RBI_LATEST_START_PERIOD=202401
```

Download raw data for a period range and then run clean SQL:

```bash
.venv/bin/rbi update \
  --start-period 202401 \
  --end-period 202606
```

Scan every source x month from `RBI_LATEST_START_PERIOD` to the current month.
If the environment variable is not set, the built-in fallback is `202401`.
Periods with `metadata.download_status.status = 1` are skipped; missing
metadata and previous `status = 2` rows are requested again:

```bash
.venv/bin/rbi update --latest
```

Override the scan window when needed:

```bash
.venv/bin/rbi update --latest --start-period 202601 --end-period 202606
```

Refresh only missing source-periods and export professor-facing CSV files when
exported raw/clean data changed or the CSV output directory has no files:

```bash
.venv/bin/rbi update --latest --export
```

Limit the raw sources or clean datasets when needed:

```bash
.venv/bin/rbi update \
  --start-period 202601 \
  --end-period 202601 \
  --sources electricity,local_currency \
  --datasets electricity,local_currency
```

Use `--force-raw` only when a raw source x period should be downloaded again and atomically replaced. This does not rebuild existing clean rows:

```bash
.venv/bin/rbi update \
  --start-period 202601 \
  --end-period 202601 \
  --sources electricity \
  --datasets electricity \
  --force-raw
```

If a forced raw refresh receives no usable data, any previous successful raw data and success metadata for that source x period remain canonical.

Rebuild existing clean rows only through the explicit clean command:

```bash
.venv/bin/rbi clean \
  --datasets electricity \
  --start-period 202601 \
  --end-period 202601 \
  --rebuild
```

Add `--export` to an explicit clean rebuild when the rebuilt clean tables should
replace the shared CSV files:

```bash
.venv/bin/rbi clean \
  --datasets electricity \
  --start-period 202601 \
  --end-period 202601 \
  --rebuild \
  --export
```

An explicit clean rebuild only writes months inside its requested range, even
when raw data exists for other months whose clean rows are missing. A month
without raw data is preserved. Each dataset SQL file commits its clean changes
and revision together; a failure rolls back that dataset's changes. OD uses one
transaction for all eight detail tables per month. Earlier successful datasets
or OD months remain committed if a later one fails.

Export the current `raw` and `clean` schemas to CSV without downloading or
rebuilding data:

```bash
.venv/bin/rbi export
```

Export writes only the latest flat CSV files to `EXPORT_CSV_DIR`, which defaults
to `/export/csv` inside the container. It exports tables in `raw` and `clean`,
excluding the web-only `clean.clean_inflow_web` and `clean.clean_outflow_web`.
`raw_json`, `metadata`, `saved`, and `board` are not exported. File names are flat,
for example `raw_population.csv` and `clean_population.csv`. The Stata DTA
export module is still present in the codebase for a future restore, but the
public CLI does not call it by default because large OD tables can exceed server
memory.

`migration_web`만 변경되고 기존 CSV 파일이 있으면 `rbi update --export`는
export를 다시 실행하지 않습니다. `rbi export`는 명시적으로 실행할 때마다
export 대상 table의 CSV를 생성합니다.

Inspect source download status:

```bash
.venv/bin/rbi status
```

The worker writes raw payload chunks to `raw_json.payloads`, raw rows to `raw.*`, source-period metadata to `metadata.download_status`, and clean tables to `clean.*`. In `metadata.download_status`, `status = 1` means the source-period was written successfully and `status = 2` records a deferred or unavailable source-period that will be retried on a later run.

### Local currency collection

Local currency payments are monthly aggregates (`crtr_ym = YYYYMM`). A month's
collection opens at **00:00 KST on the fifth day of the following month**. For
example, `202611` can be collected from `2026-12-05T00:00:00+09:00`. This is the
project's collection policy, not a provider guarantee that the month is final.
The gate also applies to `--force-raw`; it does not change other sources' ranges
or the host timer schedule. Deferred or unpublished months are retried by later
`rbi update --latest` runs. Existing successful months are still skipped.

Pagination uses the response's actual `perPage`, including when the API caps a
request for 10,000 rows at 1,000 rows. Every page must have the expected page
number and row count, a consistent monthly `matchCount` and page size, and rows
inside the requested month/region. Repeated page contents are rejected. The
collector requires the final row count to equal **`matchCount`**, the filtered
month's count; `totalCount` covers the whole source and is not a substitute,
including when `matchCount` is zero.

All pages are downloaded and validated before opening the raw publication
transaction. Page failures, inconsistent counts, authentication/API errors, and
invalid responses fail the update through the existing failure notification
path. A valid empty month remains unavailable and does not block other sources.
Failed forced refreshes preserve the old raw rows, payloads, and success status.
Updates do not automatically revisit successful months for later provider
revisions, or replace existing clean rows.

For previously incomplete local currency months from `202607`, explicitly
refresh raw data and then rebuild the affected clean period range after checking
the download results:

```bash
rbi update --sources local_currency --datasets local_currency \
  --start-period 202607 --end-period YYYYMM --force-raw

rbi clean --datasets local_currency \
  --start-period 202607 --end-period YYYYMM --rebuild --export
```

### Housing raw collection

**진행 상태 (2026-12-10):** 주택 매매·전월세 8종의 수집 코드, XML 원문·raw table
저장 및 raw CSV export를 구현하고 로컬 자동 테스트와 실제 API 표본 검증을
완료했습니다. **서버에서는 아직 시험 실행이나 전국 전체 기간 수집을 하지
않았습니다.** 배포 후 전국 한 달을 먼저 수집해 확인한 뒤 전체 기간을 수집합니다.

**다음 개발 작업은 주택 clean 설계·구현입니다.** raw 자료를 바탕으로 지역·기간별
집계 단위, 지역코드 연결, 계약해제·정정 및 신규·갱신 계약 처리, 분석 변수 등을
구상한 뒤 clean 생성 SQL과 실행 경로를 추가할 예정입니다. 현재 주택 수집은
raw까지만 수행합니다.

주택 수집기는 국토교통부의 매매·전월세 8종 API를 수집합니다. 아파트 매매는
일반자료가 아닌 상세자료(`RTMSDataSvcAptTradeDev`)를 사용합니다. 기존
`DATA_GO_KR_API_KEY`를 사용하며 각 API의 활용 승인이 필요합니다.

| 주택 유형 | 매매 API | 전월세 API |
|---|---|---|
| 단독·다가구 | [RTMSDataSvcSHTrade](https://www.data.go.kr/data/15126465/openapi.do) | [RTMSDataSvcSHRent](https://www.data.go.kr/data/15126472/openapi.do) |
| 아파트 | [RTMSDataSvcAptTradeDev](https://www.data.go.kr/data/15126468/openapi.do) | [RTMSDataSvcAptRent](https://www.data.go.kr/data/15126474/openapi.do) |
| 연립·다세대 | [RTMSDataSvcRHTrade2](https://www.data.go.kr/data/15126467/openapi.do) | [RTMSDataSvcRHRent](https://www.data.go.kr/data/15126473/openapi.do) |
| 오피스텔 | [RTMSDataSvcOffiTrade](https://www.data.go.kr/data/15126464/openapi.do) | [RTMSDataSvcOffiRent](https://www.data.go.kr/data/15126475/openapi.do) |

지원 기간은 `202401`부터입니다. **N월 계약 자료는 N+1월 5일 00:00 KST부터**
수집하며 `--force-raw`에도 같은 기준을 적용합니다. 이후 추가 신고·계약해제·정정은
자동 재수집하지 않고 명시적 `--force-raw`로 반영합니다. 이 날짜는 프로젝트의
수집 정책이며 제공기관의 자료 확정일을 뜻하지 않습니다.

`housing_lawd_codes.csv`는 2026-12-10에 검증한 전국 16개 시도·256개 요청 지역
목록입니다. 행안부 공식 법정동 코드의 현존 말단 시군구와 국토부 실거래가
공개시스템의 목록을 대조했습니다. 일반구가 있는 상위 시는 중복 요청하지 않습니다.
실제 응답에서 **과거 계약월도 현재 지역코드로 조회**되는 것을 확인했으므로,
계약월이나 코드 생성일로 옛 코드를 선택하지 않습니다. 강원·전북·전남광주·인천·
부천·화성 개편 지역을 포함합니다. 수집이 필요한 실행마다 공식 코드 목록을 한 번
검사하고, 지역 추가·폐지로 요청 범위가 달라졌으면 오류를 내어 검토를 요구합니다.

각 API를 별도 source로 관리하며 raw table은 다음과 같습니다. `--sources housing`은
8종 전체를 선택하는 묶음이고, 개별 source 이름도 지정할 수 있습니다.

```text
raw.housing_single_house_sale
raw.housing_single_house_rent
raw.housing_apartment_sale
raw.housing_apartment_rent
raw.housing_row_house_sale
raw.housing_row_house_rent
raw.housing_officetel_sale
raw.housing_officetel_rent
```

원본 필드명과 값을 text로 보존하며 새 scalar field도 raw column에 추가합니다.
해제 거래, 빈 값, 공백, 동일한 내용의 계약 행을 제거하지 않습니다. 원본에 없는
field는 SQL NULL, 존재하는 빈 태그는 빈 문자열로 저장합니다. 요청 월·지역·페이지·
페이지 내 행 위치·원문 chunk·코드 목록 hash·수집 시각을 함께 기록합니다.
주택 clean table과 웹·분석 연결은 아직 없습니다.

XML 본문은 재직렬화하지 않고 `raw_json.payloads.response_body`의 bytea에
그대로 보관합니다. `response_content_type`에는 응답 형식을,
`response_payload`에는 페이지 검증 정보와 본문 SHA-256을 기록합니다. 첫 chunk에는
전체 요청 코드 목록도 보존합니다. 정상 0건 지역의 응답도 남기며 인증키는 저장하지
않습니다. 기존 JSON source는 기존 저장 형식을 유지합니다.

전국 모든 지역·페이지를 받은 후 API별 source × month transaction에서 XML·raw·
성공 상태를 함께 반영합니다. 지역별 수집 건수는 `totalCount`와 일치해야 합니다.
페이지 번호·크기·총건수 변경, 지역·월 불일치, HTTP/XML/API 오류는 실패로 처리하고
기존 실패 알림 경로로 전달합니다. 전국 0건인 월은 미공개로 남겨 재시도하며,
실패하거나 미공개인 force refresh는 기존 성공 자료를 보존합니다.

주택 8종은 기본 `rbi update --latest`에 포함되어 기존 `rbi-update.timer`에서
자동 수집됩니다. **새 이미지의 첫 정기 실행은 누락된 과거 주택 월도 수집**하므로,
서버 최초 검증·수집 동안에는 기존 타이머를 잠시 중지하고 수동 실행합니다.
전국 한 달의 건수·소요 시간·메모리·용량을 먼저 확인합니다.

```bash
podman exec rbi-web rbi update --sources housing --raw-only \
  --start-period 202401 --end-period 202401 --export

# YYYYMM: 수집 상한 월. 이미 성공한 API × month는 생략합니다.
podman exec rbi-web rbi update --sources housing --raw-only \
  --start-period 202401 --end-period YYYYMM --export

podman exec rbi-web rbi status --sources housing
```

`--raw-only`는 clean SQL을 실행하지 않으며 `--datasets`와 함께 사용할 수 없습니다.
일반 타이머 명령은 기존 자료의 clean을 계속 실행하고 주택은 raw까지만 저장합니다.
`--export`와 `rbi export`는 8개 raw table도 streaming CSV로 내보냅니다.
예를 들어 `raw_housing_apartment_sale.csv`가 생성됩니다. XML 원문은 CSV 대상이
아니며 DTA 자동 생성도 추가하지 않습니다.

중단 후 같은 수집 명령을 재실행하면 성공한 월은 생략하고 미완료 월을 다시 받습니다.
과거 정정을 반영할 때는 대상 source·기간을 지정해 강제 재수집합니다.

```bash
podman exec rbi-web rbi update --sources housing --raw-only \
  --start-period 202607 --end-period YYYYMM --force-raw --export
```

기존 2026년 7월 이후 자료 복구를 먼저 수행할 때는 `--sources`에
`household,population,mover,electricity,local_currency,migration_od`를 지정해
기존 6종을 재수집하고, 결과를 확인한 뒤 해당 기간의 `clean --rebuild`를 실행합니다.
주택 최초 수집이 확인되면 원래 활성화한 `rbi-update.timer`를 재개합니다.

### Migration OD

`migration_od`는 행정안전부 `지역별 인구이동 현황` API source입니다.

```text
O = origin      = mvt  = 전출지 = 출발지
D = destination = mvin = 전입지 = 도착지
```

시도 코드는 `migration_od_sido_codes.csv`의 유효 기간에 따라 요청 월별로 선택합니다.
지원하는 수집 기간은 2024년 1월부터이며, 2026년 6월까지는 기존 17개 시도의
289개 조합, 2026년 7월부터는 `1200000000` 전남광주통합특별시를 포함한
16개 시도의 256개 조합을 수집합니다. 출발지와 도착지 양쪽에 같은 월별
목록을 적용하고 같은 시도 내부 조합도 포함합니다.

모든 조합·페이지를 받았고 API가 보고한 행 수와 실제 행 수가 일치하며,
모든 유효 시도가 출발지·도착지 양쪽에 존재해야 성공으로 기록합니다.
일부 조합의 정상 `NODATA`는 0건으로 허용합니다. 전체가 0건인 미공개 월은
다음 실행에서 재시도하지만, 특정 시도가 통째로 빠지거나 이미 받은 자료의
나머지 페이지·조합을 받지 못하면 오류로 처리해 기존 실패 알림 경로로 전달합니다.

CLI는 응답을 임시 압축 파일에 수집하고 검증한 뒤, 네트워크 요청 없이
하나의 source × month transaction에서 `raw_json`, `raw`, 성공 상태를
함께 반영합니다. 수집이나 반영이 실패하면 기존 성공 자료를 유지합니다.

`migration_od`는 기본 `rbi update --latest` source/dataset에 포함됩니다.
기존에 성공한 source-period는 `metadata.download_status.status = 1`을 기준으로
skip하므로, `RBI_LATEST_START_PERIOD`나 `--start-period`를 과거로 당기면 이미
받은 월은 유지하고 빠진 과거 월만 추가로 받습니다.
개편 전 코드로 불완전하게 수집됐지만 이미 성공 처리된 2026년 7월 이후
자료는 `--force-raw`로 다시 받아야 합니다. 기존 clean도 갱신하려면 아래의
`migration_od,migration_web --rebuild`를 별도로 실행합니다.

```bash
.venv/bin/rbi update \
  --start-period 202601 \
  --end-period 202601
```

생성되는 clean table:

```text
clean.clean_inflow
clean.clean_inflow_sex
clean.clean_inflow_age
clean.clean_inflow_sex_age
clean.clean_outflow
clean.clean_outflow_sex
clean.clean_outflow_age
clean.clean_outflow_sex_age
```

상세 OD table은 `from_*` 또는 `to_*` 차원이 있어 일반 지역 시계열 dashboard와 analysis option에서는 숨깁니다. v0.4.0에서는 아래의 `migration_web` 집계 table을 통해 지역별 이동 지표를 제공합니다.

OD clean은 한 달의 8개 table을 같은 transaction에서 처리하고, 여러 달은
월별로 commit합니다. 기본 실행은 8개 table 중 해당 월이 없는 table이 있는
월을 대상으로 하며, 이미 모든 table에 존재하는 월의 재생성에는 명시적
`--rebuild`가 필요합니다.

`sql/clean/clean_migration_od.sql`의 연령별 집계식은
`src/rural_basic_income/worker/sources/migration_od_schema.py`의 schema contract와
`scripts/generate_migration_od_clean_sql.py`에서 생성합니다. 생성된 연령별
집계식을 직접 수정하지 않고, contract 또는 generator를 수정한 뒤 재생성합니다.

```bash
.venv/bin/python scripts/generate_migration_od_clean_sql.py
.venv/bin/python scripts/generate_migration_od_clean_sql.py --check
```

### Migration Web Aggregates

`migration_web`은 상세 OD의 출발지·도착지 차원을 집계하여
`date × region_sido × region_sigungu` 단위의 두 table을 만듭니다.

| Table | Variables |
| --- | --- |
| `clean.clean_inflow_web` | `aggregate_inflow`, `over_300k_inflow`, `population_decline_inflow`, `other_inflow` |
| `clean.clean_outflow_web` | `aggregate_outflow`, `over_300k_outflow`, `population_decline_outflow`, `other_outflow` |

전입은 출발지역을, 전출은 도착지역을 다음 순서로 분류합니다.

1. `population_baseline_202509.csv`의 2025년 9월 인구가 **30만 이상**인 지역
2. 위 분류에 속하지 않으면서 `population_decline_regions.csv`에 포함된 인구감소지역
3. 나머지 기타 지역

세 분류는 서로 겹치지 않으며 합계는 `aggregate_inflow` 또는
`aggregate_outflow`입니다. 기준 파일은
`src/rural_basic_income/worker/resources/`에 포함되어 있고, 매월 인구에 따라
분류를 다시 바꾸지 않습니다. 원본 상세 OD와 마찬가지로 동일 canonical
시군구 내부 이동은 제외됩니다.

`migration_web`은 기본 clean dataset에 포함되어 `migration_od` 다음에
실행됩니다. 이미 상세 OD clean이 있는 DB에서는 다운로드 없이 집계할 수 있습니다.

```bash
.venv/bin/rbi clean --datasets migration_web
```

상세 OD를 재생성한 뒤 기존 웹용 집계도 갱신하려면 두 dataset을 순서대로
명시합니다. `migration_od`만 rebuild해도 기존 `migration_web` 월이 자동으로
rebuild되지는 않습니다.

```bash
.venv/bin/rbi clean \
  --datasets migration_od,migration_web \
  --start-period 202601 \
  --end-period 202601 \
  --rebuild
```

두 웹용 table은 일반 지표 및 TWFE/Event Study outcome option에 제공하지만,
공유용 CSV export에서는 제외합니다.

### Living Population Manual Import

생활인구는 API 자동 다운로드 대상이 아닙니다. 사용자가 CSV를 직접 내려받아 import합니다.

운영에서는 host import directory를 `rbi-web`에 read-only mount합니다.

```ini
Volume=/srv/rbi/imports:/imports:ro
```

실행 예:

```bash
.venv/bin/rbi import living-population \
  --file /imports/living_population.csv \
  --export
```

로컬에서 사용자가 제공한 파일을 시험하려면:

```bash
.venv/bin/rbi import living-population \
  --file "docs/생활인구 나이.csv"
```

`rbi status`는 자동 다운로드 source의 마지막 성공 월과 함께 마지막 생활인구 import 상태를 표시합니다.

원본 wide CSV는 `raw.living_population`에 long format으로 저장합니다. 같은 파일 내용은 SHA-256 hash로 식별합니다. 새 누적 파일이 기존 월과 신규 월을 함께 포함하면, 파일에 포함된 period만 raw에서 교체하고 파일에 없는 기존 period는 유지합니다.

생성되는 clean table:

```text
clean.clean_living_population
clean.clean_living_population_age
```

원본의 `생활인구` 유형은 네 numeric variable로 pivot됩니다.

```text
living_population
registered_population
stay_population
foreign_population
```

원본 `*` 값은 0으로 바꾸지 않습니다. raw에는 `value_raw='*'`로 보존하고 clean에서는 해당 numeric value를 `NULL`, 대응 suppression flag를 `true`로 저장합니다.

## Analysis Queue

The analysis worker uses the same image as the web container and runs Celery:

```bash
celery -A rural_basic_income.analysis.celery_app:app worker --loglevel=INFO --concurrency=1 --prefetch-multiplier=1
```

Redis is used as the Celery broker, result backend, and analysis result cache. The default local URL is:

```text
REDIS_URL=redis://127.0.0.1:6379/0
```

Quadlet examples for `rbi-redis` and `rbi-analysis` are in `deploy/quadlet/`. The analysis task accepts only a small JSON specification, then reads PostgreSQL itself and writes a JSON-serializable result to the Redis cache after the full analysis succeeds.

The web app exposes the analysis API under `/api/analysis`:

```text
POST /api/analysis/jobs
GET  /api/analysis/jobs/{task_id}
GET  /api/analysis/results/{cache_key}
GET  /api/analysis/options
GET  /api/analysis/saved
POST /api/analysis/saved
GET  /api/analysis/saved/{saved_id}
PATCH /api/analysis/saved/{saved_id}
DELETE /api/analysis/saved/{saved_id}
```

`POST /api/analysis/jobs` checks the Redis result cache before enqueueing Celery work. If the same canonical request is already running, the API returns the existing `task_id` instead of creating a duplicate job. A loose Redis rate limit is applied only to job creation requests; the default is 300 requests per 60 seconds per client address.

## Web Interface

The single Jinja2 page has five tabs: info, indicators, analysis, saved indicators,
and saved analyses. The top-bar language toggle switches the UI between Korean
and English; the choice is stored in browser `localStorage`.

- The info tab supports writing Markdown posts, listing them newest first, and reading individual posts.
- The indicator dashboard can select multiple regions from dropdowns or the map and draw them on one Plotly line chart.
- Tables with `age` or `sex` dimensions expose those filters as checkboxes. In the dashboard, each selected filter value or combination becomes a separate line.
- Both indicator and analysis maps display phase 1 and phase 2 implementation regions, with a legend and region metadata from `web/static/maps/treatment_regions.json`. The overlay provides context; treatment/control selection and treatment months remain user inputs.
- The web migration aggregate tables can be used like other compatible regional time-series tables. Detailed OD tables remain hidden.
- The analysis tab supports multiple treatment regions, multiple control regions, treatment-specific start months, a separate normalization base month, TWFE results, and Event Study results.
- Indicator charts offer base-month normalization to 100. Regression analysis normalizes each region to its own base-month value of 1, includes region and calendar-month fixed effects, and clusters standard errors by region. The Event Study reference period is fixed at `-1`.
- Analysis aggregates selected filter values into one row per region-month; indicator charts keep selected filter combinations as separate series.
- Saved indicators and saved analyses can be created, loaded, updated, and deleted from the web UI.

Saved view state is stored in PostgreSQL:

```text
saved.saved_indicator
saved.saved_analysis
```

`request_payload` stores the selected table, variables, regions, filters, and periods. `result_payload` stores the result snapshot that was shown when the item was saved.

### Info Board

Info posts are stored in PostgreSQL `board.info`, with the title, original
Markdown, sanitized rendered HTML, and creation timestamp. Markdown is rendered
with `markdown` and sanitized with `bleach` before storage. The current API
supports creation, listing, and detail retrieval:

```text
GET  /api/info
POST /api/info
GET  /api/info/{info_id}
```

Create requests contain `title` and `body_markdown`. The board currently has no
post editing/deletion API or login/admin UI.

## Tests

Run the automated test suite from the repository root:

```bash
.venv/bin/python -m pytest
```

Tests cover source adapters, raw/clean orchestration, CLI/export behavior,
manual living-population imports, analysis panels/regressions/cache/tasks,
saved views, and the info board/API. The generated OD SQL can also be checked
without modifying it:

```bash
.venv/bin/python scripts/generate_migration_od_clean_sql.py --check
```

The KEPCO and local-currency live raw-export tests are skipped by default.
They require API keys and explicit `RUN_ELECTRICITY_RAW_EXPORT_TEST=1` or
`RUN_LOCAL_CURRENCY_RAW_EXPORT_TEST=1`, respectively, and write their CSV output
under ignored `data/temp/`.

PostgreSQL recovery integration tests are opt-in. They redirect research writes
to session-local `pg_temp` tables and use the real raw writer, clean CLI runner,
SQL files, transactions, and revision functions. The optional Redis test uses
unique keys with a short TTL and removes only its own keys:

```bash
RBI_TEST_POSTGRES_DSN=postgresql://USER:PASSWORD@HOST:PORT/DATABASE \
RBI_TEST_REDIS_URL=redis://127.0.0.1:6379/0 \
  .venv/bin/python -m pytest -q tests/recovery tests/test_worker_clean_region_sql.py
```

Keep actual credentials outside tracked files. `tests/test_worker_clean_region_sql.py`
uses the same PostgreSQL opt-in variable and also writes only temporary tables.

## Container Image

Build the v0.4.0 image locally:

```bash
podman build -t localhost/rural-basic-income:0.4.0 -f Containerfile .
```

Move the image to another machine with a tar archive:

```bash
podman save localhost/rural-basic-income:0.4.0 -o rural-basic-income-0.4.0.tar
rsync -av rural-basic-income-0.4.0.tar user@server:/tmp/
ssh user@server 'podman load -i /tmp/rural-basic-income-0.4.0.tar'
```

Or stream it over SSH without leaving a tar file locally:

```bash
podman save localhost/rural-basic-income:0.4.0 | ssh user@server 'podman load'
```

## Quadlet Deployment

The deployment assumes the PostgreSQL volume already exists on the server.
Before installing the Quadlet files, set `Image=localhost/rural-basic-income:0.4.0`
in both `rbi-web.container` and `rbi-analysis.container`; the checked-in examples
still specify `0.3.1`. Both services must use the same application image. Also
adjust `EnvironmentFile` and host bind-mount paths for the deployment machine.

Install the pod, database, web, Redis, and analysis worker Quadlet files:

```bash
mkdir -p ~/.config/containers/systemd
mkdir -p export/csv imports
cp deploy/quadlet/rbi-pod.pod \
  deploy/quadlet/rbi-postgres.container \
  deploy/quadlet/rbi-web.container \
  deploy/quadlet/rbi-redis.container \
  deploy/quadlet/rbi-analysis.container \
  ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start rbi-pod.service
systemctl --user start rbi-postgres.service
systemctl --user start rbi-redis.service
systemctl --user start rbi-web.service
systemctl --user start rbi-analysis.service
```

`rbi-pod.pod` publishes the web service on `127.0.0.1:8000` and PostgreSQL on `127.0.0.1:5432`. Redis is kept inside the shared pod network and is not published to the host by default. The web, database, Redis, and analysis containers share the pod network namespace, so the existing local `127.0.0.1` service settings work inside the deployment pod.

`rbi-web.container` bind mounts the project-local `export/csv/` directory to
`/export/csv` inside the container. Sharing files are written flat under that
directory.

For living population manual imports, mount a host directory such as
`/srv/rbi/imports` to `/imports` read-only and put user-downloaded CSV files
there. The repository template includes `/srv/rbi/imports:/imports:ro`; adjust
that host path for the target server.

Check the running web service:

```bash
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
```

Run a manual update inside the running web container:

```bash
podman exec rbi-web rbi update --latest
```

`--latest` scans the full configured window and retries missing or previously
failed source-periods while leaving successful source-periods untouched. Add
`--force-raw` only when successful raw source-periods should be redownloaded
and atomically replaced too.

On the server, the default `--latest` scan start is controlled by
`RBI_LATEST_START_PERIOD` in the web container environment, with a default of
`202401`. For existing deployments, update any explicit `202501` value to
`202401` in `.env` or `deploy/quadlet/rbi-web.container`, then reload/restart
the user service before the next update. Explicit environment values override
the application default.

Run an update and refresh the shared CSV files if exported raw/clean data
changed or the CSV output directory has no files:

```bash
podman exec rbi-web rbi update --latest --export
```

The default clean list includes `migration_web` after `migration_od`, so this
also creates missing web migration aggregates. Changes only to `migration_web`
do not trigger an export when CSV files already exist.

Worker commands `update`, `clean`, `import`, and `export` can send optional
Telegram success/failure notifications. Configure `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID` in the ignored `.env`, then enable
`ENABLE_SUCCESS_TELEGRAM` and/or `ENABLE_FAILURE_TELEGRAM`. Both flags default
to `false`.

Install a host user systemd timer template for scheduled updates:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/rbi-update.service ~/.config/systemd/user/
cp deploy/systemd/rbi-update.timer.example ~/.config/systemd/user/rbi-update.timer
systemctl --user daemon-reload
```

Edit `~/.config/systemd/user/rbi-update.timer` and replace `OnCalendar=<USER_SELECTED_SCHEDULE>` with the desired schedule before enabling it:

```bash
systemctl --user enable --now rbi-update.timer
systemctl --user list-timers
journalctl --user -u rbi-update.service -n 200 -f
```
