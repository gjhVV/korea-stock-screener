Korea Stock Screener 개발 히스토리

- 프로젝트: Korea Stock Screener
- 최종 작업 버전: 4.2 (병렬 최적화 작업 진행 중)
- 기록일: 2026-12-08
- 주요 파일: "stock_worker.py", ".github/workflows/run.yml"

---

1. 프로젝트 목표

한국거래소(KRX) 상장 종목을 수집하고 금융감독원 DART API를 이용해 기업별 재무정보를 수집하는 자동화 시스템 개발.

주요 기능:

1. KRX 전체 상장 종목 수집
2. KRX 종목과 DART 기업코드 매칭
3. 최근 5개년 연간 재무정보 수집
4. 분기별 누적 재무정보 수집
5. 누적 실적을 실제 분기 실적으로 변환
6. CSV 결과 통합
7. 데이터 검증
8. GitHub Actions 자동 실행
9. 체크포인트 기반 작업 재개
10. 병렬 처리로 수집 속도 개선

---

2. 사용 API

금융위원회 KRX 상장종목정보 API

- 서비스: 금융위원회_KRX상장종목정보
- 엔드포인트:

"https://apis.data.go.kr/1160100/GetKrxListedInfoService_V2/getItemInfo_V2"

주요 필드:

- "basDt"
- "srtnCd"
- "isinCd"
- "itmsNm"
- "mrktCtg"
- "crno"
- "corpNm"

금융감독원 DART API

기본 주소:

"https://opendart.fss.or.kr/api"

사용 API:

- "corpCode.xml"
- "fnlttSinglAcntAll.json"

수집 항목:

- 매출액
- 영업이익

재무제표 우선순위:

1. 연결재무제표(CFS)
2. 연결재무제표가 없으면 별도재무제표(OFS)

---

3. 발생했던 문제와 수정 이력

문제 1. KRX JSON 응답 오류

초기 오류:

JSON 응답 오류:
<?xml version="1.0" encoding="UTF-8"?>
<response>
...
</response>

원인:

KRX API가 JSON이 아닌 XML 응답을 반환하는 상황이 발생함.

대응:

- API 응답 구조 확인
- XML과 JSON 응답 차이 확인
- 응답 파싱 로직 개선 필요

문제 2. KRX 데이터가 없는 기준일

로그:

KRX 기준일 조회: 20261208
totalCount: 0

다음 기준일:

KRX 기준일 조회: 20261207
totalCount: 2769

원인:

거래일이 아닌 날짜에는 종목 데이터가 반환되지 않을 수 있음.

대응:

- 최근 30일 기준일 탐색
- 데이터가 존재하는 가장 최근 기준일 사용
- 빈 데이터는 다음 날짜로 이동

문제 3. KRX items 형식 오류

로그:

KRX 조회 실패 20261208:
KRX items 형식 오류

원인:

KRX 응답의 "items"가 비어 있거나 예상한 자료형과 다른 경우 발생.

대응:

- 빈 응답 처리
- "items" 자료형 확인
- 페이지별 데이터 수집 로직 개선

문제 4. 유효한 KRX 종목이 없습니다

오류:

실행 오류: 유효한 KRX 종목이 없습니다.

문제 상황:

KRX API에서 정상적으로 2,769개 종목을 가져왔지만 종목코드 정규화 과정에서 데이터가 제거되는 문제 발생.

실제 종목코드 예시:

A900110

기존 정규화 함수는 숫자로만 구성된 종목코드를 허용했기 때문에 "A" 접두어가 붙은 코드를 거부할 수 있었음.

필요한 수정:

A900110 → 900110
005930  → 005930

종목코드 정규화 시 앞의 "A"를 제거한 뒤 6자리 숫자로 변환해야 함.

주의:

원본 종목코드와 정규화된 종목코드를 함께 보관해 데이터 손실을 추적할 것.

문제 5. DART 기업코드 매칭

수집 로그:

DART 기업코드 수집 완료: 120,172개

전체 종목: 2,690
DART 연결 성공: 2,690
DART 연결 실패: 0

연결률: 100.00%

현재 확인된 결과:

- KRX 종목 수집 성공
- DART 기업코드 다운로드 성공
- KRX와 DART 연결 성공률 100%

문제 6. Pandas 경고

로그:

Pandas4Warning:
The inplace keyword in DataFrame.drop is deprecated

수정 권장:

기존:

merged.drop(
    columns=["stock_code"],
    inplace=True
)

변경:

merged = merged.drop(
    columns=["stock_code"]
)

---

4. KRX 수집 현황

2026-12-08 실행 로그 기준:

구분| 수량
KRX 전체 응답| 2,769
최종 유효 종목| 2,690
KOSPI| 823
KOSDAQ| 1,765
KONEX| 102
DART 연결 성공| 2,690
DART 연결 실패| 0

기준 데이터 날짜:

2026-12-07

---

5. 속도 문제 및 병렬 최적화

기존 속도 문제

기존 프로그램은 종목별 API 요청을 순차적으로 실행함.

로그 예시:

2026-12-08 07:36:41
연간 수집 대상: 2,690개

2026-12-08 07:38:00
2021: 100/2,690

2026-12-08 07:39:14
2021: 200/2,690

2026-12-08 07:40:41
2021: 300/2,690

문제:

- 종목별 API 요청이 순차 처리됨
- 네트워크 대기시간이 누적됨
- 5개년 데이터를 수집하면 실행시간이 매우 길어짐

병렬 처리 개선 방향

"ThreadPoolExecutor" 기반 병렬 처리 도입.

권장 작업자 수:

작업자| 용도
3| 안정형
5| 기본 권장
8| 고속
10| API 제한 확인 후 사용

주의사항:

- DART API 호출 제한 준수
- HTTP 429 응답 재시도
- 종목별 체크포인트 유지
- 여러 작업자의 CSV 동시 쓰기 방지
- 오류 발생 시 해당 종목만 재시도
- API 인증 오류 발생 시 전체 작업 중단

중요:

병렬화했다고 해서 DART API의 호출 제한이 늘어나는 것은 아님.

---

6. 현재 stock_worker.py 개선 요구사항

다음 기능을 통합한 전체 교체용 코드를 기준으로 개발을 이어갈 것.

KRX

- XML 및 JSON 응답 대응
- 빈 기준일 자동 건너뛰기
- 최근 유효 거래일 자동 탐색
- "A" 접두어 종목코드 정규화
- 페이지네이션 처리
- 중복 종목 제거
- 시장 분류 검증

DART

- 기업코드 ZIP 캐싱
- KRX-DART 종목 매칭
- CFS 우선, OFS 대체
- 매출액 및 영업이익 추출
- API 재시도 및 오류 기록

성능

- "ThreadPoolExecutor" 병렬 처리
- "--workers" 옵션
- "--resume" 체크포인트 재개
- 요청 간격 및 재시도 제어
- 안전한 결과 저장

결과

- 연간 재무정보
- 분기 누적 재무정보
- 실제 분기 실적
- 데이터 검증
- 실행 정보

---

7. 결과 파일 구조

korea-stock-screener/
│
├── stock_worker.py
├── requirements.txt
├── HISTORY.md
│
├── .github/
│   └── workflows/
│       └── run.yml
│
└── results/
    ├── krx_stocks.csv
    ├── krx_duplicates.csv
    ├── krx_market_conflicts.csv
    ├── dart_corp_codes.csv
    ├── dart_duplicates.csv
    ├── dart_link_errors.csv
    ├── latest.csv
    ├── latest_quarterly.csv
    ├── data_validation.csv
    ├── errors.csv
    ├── run_info.json
    │
    ├── checkpoints/
    │
    └── parts/

---

8. GitHub Actions 설정

현재 사용 중인 워크플로 파일:

.github/workflows/run.yml

권장 실행 명령:

- name: Run Stock Worker
  env:
    DART_API_KEY: ${{ secrets.DART_API_KEY }}
    KRX_API_KEY: ${{ secrets.KRX_API_KEY }}
  run: |
    python stock_worker.py --workers 5 --resume

GitHub Secrets에 등록할 항목:

- "DART_API_KEY"
- "KRX_API_KEY"

주의:

현재 대화에서 제시한 "--workers 5" 명령은 실제 "stock_worker.py"의 argparse에 "--workers" 옵션이 구현되어 있어야 작동함.

---

9. 다음 개발 작업

우선순위 순서:

1. "normalize_stock_code()"의 A 접두어 처리 최종 확인
2. KRX XML/JSON 응답 파싱 안정화
3. KRX 유효 종목 수 2,690개 이상 유지 여부 검증
4. DART 기업코드 매칭률 검증
5. "ThreadPoolExecutor" 병렬 수집 구현
6. "--workers" CLI 옵션 구현
7. 종목별 체크포인트와 병렬 처리 호환성 검증
8. GitHub Actions "run.yml" 전체 교체
9. 실제 GitHub Actions 실행
10. 수집 속도 및 API 오류율 비교

---

10. 현재 프로젝트 상태

기능| 상태
KRX API 연결| 확인
KRX 기준일 자동 탐색| 확인
KRX 페이지 수집| 확인
KRX 종목코드 정규화| 추가 검증 필요
KRX 시장 분류| 확인
DART 기업코드 다운로드| 확인
DART 종목 매칭| 100% 확인
연간 재무정보 수집| 실행 중 속도 개선 필요
분기 재무정보 수집| 추가 검증 필요
실제 분기 변환| 추가 검증 필요
병렬 처리| 구현 및 검증 필요
GitHub Actions| 실행 설정 개선 필요

---

11. 개발 시 반드시 지킬 사항

1. 기존 정상 작동하는 API 주소와 인증 방식을 임의로 변경하지 않는다.
2. KRX 종목코드는 문자열로 유지한다.
3. 종목코드 앞자리 0을 제거하지 않는다.
4. 기존 체크포인트를 유지해 재실행 시간을 절약한다.
5. 병렬 작업에서 동일 CSV 파일을 여러 스레드가 동시에 수정하지 않도록 한다.
6. API 호출 제한을 준수한다.
7. 오류가 발생하면 원인을 로그에 남긴다.
8. 기존 결과 파일과 호환성을 유지한다.
9. 코드 수정 시 부분 코드가 아닌 전체 교체용 파일을 제공한다.
10. 실제 실행 검증 여부를 명확히 구분한다.

---

다음 목표:

Korea Stock Screener 4.3 개발.

KRX 종목코드 정규화 문제를 완전히 해결하고, DART 재무정보 수집을 병렬화하여 GitHub Actions에서 안정적으로 전체 종목 데이터를 수집하는 것이 목표다.
