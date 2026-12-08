국내 주식 연간·분기 통합 재무 스크리너 개발 이력

1. 프로젝트 개요

국내 KOSPI 및 KOSDAQ 상장기업을 대상으로 연간·분기 재무정보를 수집하고, 매출 및 영업이익 성장성을 분석하는 Python 기반 주식 스크리너 프로젝트.

주요 목적:

- 국내 상장기업 재무정보 자동 수집
- 최근 3개년 매출 성장 기업 발굴
- 영업이익 흑자 및 성장성 분석
- 전년 동기 대비 분기별 실적 비교
- 연결재무제표 우선 분석
- CSV 및 JSON 결과 자동 생성
- GitHub Actions 수동 실행 지원
- 체크포인트 및 캐시를 통한 작업 재개

---

2. 데이터 수집 API

2.1 금융위원회 공공데이터 API

사용 목적:

- 기업별 연간 재무정보 수집
- 매출액 조회
- 영업이익 조회
- 법인등록번호(CRNO) 기반 기업 조회

환경변수:

- FIN_API_KEY

2.2 KRX 상장종목 API

사용 목적:

- 국내 상장기업 목록 조회
- 종목코드 조회
- 기업명 조회
- 시장 구분 조회
- 법인등록번호 조회

환경변수:

- KRX_API_KEY

대상 시장:

- KOSPI
- KOSDAQ
- ALL

2.3 금융감독원 DART API

사용 목적:

- 기업 고유번호 조회
- 연간 및 분기 재무제표 수집
- 연결재무제표 우선 조회
- 별도재무제표 대체 조회
- 누적 실적을 개별 분기 실적으로 환산

환경변수:

- DART_API_KEY

---

3. 연간 재무 분석 기능

최근 3개년 재무정보를 비교한다.

기본 분석 조건:

1. 최근 3개년 매출액이 연속 증가
2. 최근 3개년 영업이익이 모두 흑자
3. 매출액이 양수
4. 비교 가능한 동일 재무제표 기준 사용
5. 연결재무제표 우선 적용
6. 연결 기준이 불가능한 경우 별도 기준 적용

주요 분석 항목:

- 연도별 매출액
- 연도별 영업이익
- 연도별 영업이익률
- 최근 매출 증가율
- 3년 누적 매출 증가율
- 최근 영업이익 증가율

금액 단위:

- 원 단위 API 데이터
- 결과 파일은 억원 단위로 변환

---

4. 분기 재무 분석 기능

DART 재무제표를 이용하여 최근 2개 연도의 실적을 비교한다.

수집 대상:

- 1분기
- 반기
- 3분기
- 연간

분기 환산 방식:

- 1분기 = 1분기 누적 실적
- 2분기 = 반기 누적 실적 - 1분기 누적 실적
- 3분기 = 3분기 누적 실적 - 반기 누적 실적
- 4분기 = 연간 누적 실적 - 3분기 누적 실적

분석 항목:

- 분기별 매출액
- 분기별 영업이익
- 매출 증가율
- 영업이익 증가율
- 영업이익률
- 전년 동기 대비 실적

연결재무제표(CFS)를 우선 사용하며, 수집에 실패한 경우 별도재무제표(OFS)를 대체 기준으로 검토한다.

---

5. 데이터 저장 및 복구 기능

5.1 원자적 저장

CSV 및 JSON 파일 저장 중 오류가 발생해 기존 결과가 손상되는 것을 방지하기 위해 임시 파일 저장 후 교체하는 방식을 적용한다.

5.2 체크포인트

기업별 데이터 수집이 완료되면 JSONL 형식으로 체크포인트를 기록한다.

목적:

- 작업 중단 후 재실행
- 이미 완료된 기업 재수집 방지
- 대량 API 요청 작업의 복구
- 진행 상황 보존

5.3 DART 캐시

기업별 분기 재무정보를 JSON으로 저장한다.

캐시 설정:

- 캐시 버전 관리
- 비교연도 검증
- 성공 데이터 재사용
- 강제 새로고침 지원

---

6. API 안정성 및 오류 처리

적용 기능:

- HTTP 요청 재시도
- 지수형 대기시간
- 무작위 대기시간 추가
- HTTP 429 호출 제한 대응
- HTTP 5xx 서버 오류 대응
- 인증 오류 분리
- 연결 및 응답 타임아웃
- API 키 오류 메시지 마스킹
- 전역 요청 간격 제어

기본 설정:

- 최대 작업 스레드: 5개
- 기본 작업 스레드: 3개
- API 요청 간격: 1초
- 최대 재시도: 6회
- 연결 타임아웃: 15초
- 응답 타임아웃: 60초

---

7. 결과 파일

모든 결과는 "results/" 디렉터리에 저장한다.

연간 분석

- latest.csv
- latest.json
- errors.csv
- no_data.csv
- retry_list.csv
- run_info.json

분기 분석

- quarterly.csv
- quarterly_detail.csv
- quarterly_cumulative.csv
- quarterly_top.csv
- quarterly_errors.csv
- quarterly_no_data.csv
- quarterly.json
- quarterly_company.json
- quarterly_run_info.json

통합 분석

- annual_quarterly.csv
- annual_quarterly.json
- integrated_run_info.json

캐시 및 체크포인트

- corp_code.json
- dart_cache/
- checkpoints/

실패 기록

- failure.json

---

8. 실행 옵션

Python 프로그램은 다음 실행 옵션을 지원한다.

연간 검색

python main.py

특정 연도 기준 연간 검색

python main.py --end-year 2025

KOSPI 검색

python main.py --market KOSPI

KOSDAQ 검색

python main.py --market KOSDAQ

분기 검색

python main.py --quarterly

비교연도 지정

python main.py --quarterly --quarterly-years 2024,2025

연간 및 분기 통합 실행

python main.py --all

기존 체크포인트 사용

python main.py --resume

DART 캐시 강제 갱신

python main.py --quarterly --force-refresh

---

9. GitHub Actions 구성

현재 확인된 워크플로 파일:

.github/
└── workflows/
    └── manual-screen.yml

GitHub Actions를 통한 수동 실행 환경을 구성하는 단계이다.

필요한 GitHub Secrets:

Secret| 설명
FIN_API_KEY| 금융위원회 API 인증키
KRX_API_KEY| KRX API 인증키
DART_API_KEY| DART API 인증키

인증키는 코드에 직접 입력하지 않고 GitHub Secrets 환경변수로 관리한다.

---

10. requirements.txt

현재 Python 코드에 필요한 외부 패키지:

requests>=2.31.0,<3.0.0
pandas>=2.1.0,<4.0.0
certifi>=2023.7.22
urllib3>=2.0.0,<3.0.0
charset-normalizer>=3.2.0
idna>=3.4

설치 명령:

pip install -r requirements.txt

그 외 사용 모듈은 Python 표준 라이브러리를 사용한다.

---

11. 현재 프로젝트 파일 구성

project/
│
├── .github/
│   └── workflows/
│       └── manual-screen.yml
│
├── main.py
│
├── requirements.txt
│
├── HISTORY.md
│
└── results/
    ├── dart_cache/
    └── checkpoints/

---

12. 향후 개선 예정 사항

우선 개선 항목

- [ ] GitHub Actions 실행 설정 검증
- [ ] requirements.txt 설치 테스트
- [ ] API 인증 및 응답 테스트
- [ ] 전체 종목 수집 테스트
- [ ] 중단 후 체크포인트 복구 테스트
- [ ] 연간 및 분기 결과 검증
- [ ] 통합 CSV 생성 검증

데이터 품질 개선

- [ ] 재무제표 계정명 및 계정코드 매핑 개선
- [ ] 중복 계정 검증 강화
- [ ] 분기 누적 실적 환산 검증
- [ ] 연결 및 별도 재무제표 비교 검증
- [ ] 결측 데이터와 API 오류 구분 강화
- [ ] 잠정 실적 및 정정 공시 반영 정책 검토

분석 기능 개선

- [ ] 매출 성장률 순위
- [ ] 영업이익 성장률 순위
- [ ] 영업이익률 개선 기업 탐색
- [ ] 연간 및 분기 성장률 통합 분석
- [ ] 지속 성장 기업 별도 분류
- [ ] 결과 요약 리포트 생성

운영 기능 개선

- [ ] GitHub Actions 실행 결과 자동 업로드
- [ ] 실행 로그 보존
- [ ] 작업 실패 알림
- [ ] 결과 파일 버전 관리
- [ ] API 요청량 최적화
- [ ] 캐시 만료 및 복구 정책 개선

---

13. 개발 진행 현황

항목| 진행 상태
Python 통합 스크리너 코드| 작성본 확보
연간 재무 분석| 구현
분기 재무 분석| 구현
DART API 연동| 구현
KRX 종목 조회| 구현
체크포인트| 구현
JSON 캐시| 구현
CSV 및 JSON 저장| 구현
requirements.txt| 작성
GitHub Actions 워크플로| 파일 존재 확인
HISTORY.md| 작성
전체 실행 검증| 미확인

※ 구현 여부와 실제 정상 작동 검증 여부는 구분한다. 실제 API 실행 및 결과 검증 전에는 정상 작동이 확인된 것으로 간주하지 않는다.

---

14. 버전 이력

Version 10.0

- 연간 및 분기 재무정보 통합 구조
- KRX 상장종목 수집
- 금융위원회 연간 재무정보 연동
- DART 분기 재무정보 연동
- 연결재무제표 우선 수집
- 개별 분기 실적 환산
- API 재시도 및 호출 제한 대응
- JSONL 체크포인트
- 기업별 분기 캐시
- CSV 및 JSON 통합 결과 저장
- 실행 상태 및 오류 기록

---

마지막 업데이트: 2026-12-08

현재 개발 단계: GitHub Actions 자동화 및 전체 실행 안정성 검증 준비
