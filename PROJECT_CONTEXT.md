국내 주식 재무 스크리너 프로젝트 – 작업 인수인계

1. 프로젝트 목적

GitHub Actions와 Python을 이용해 국내 상장기업(KOSPI·KOSDAQ)의 재무 데이터를 자동 수집하고, 매출 및 영업이익 성장 조건에 맞는 종목을 선별하는 시스템을 구축한다.

주요 목표:

- 국내 상장기업 전체 자동 검색
- 연간 재무제표 기반 성장주 선별
- 분기별 매출 및 영업이익 성장률 비교
- CSV 및 JSON 결과 자동 저장
- GitHub Actions 자동 실행
- 체크포인트를 이용한 중단 후 재개
- 검색 결과를 GitHub 저장소에 자동 반영

2. 사용 API

필수 API

- 금융위원회 기업 재무정보 API
- 한국거래소(KRX) 상장종목 API

선택 API

- 금융감독원 DART API

현재 DART API는 승인 대기 중이다.

따라서 DART API가 없어도 연간 검색이 정상적으로 실행되어야 한다.

DART 승인 후에는 분기 검색을 활성화할 예정이다.

3. 개발 환경

- GitHub 저장소
- GitHub Actions
- Python 3.11
- pandas
- requests

현재 프로젝트 파일:

- ".github/workflows/stock-screener.yml"
- "worker.py"
- "requirements.txt"

4. GitHub Actions 실행 옵션

워크플로 이름:
Korea Stock Screener

실행 입력값:

옵션| 설명
mode| all / annual / quarterly
market| ALL / KOSPI / KOSDAQ
end_year| 연간 종료 연도
quarterly_years| 분기 비교 연도
resume| 체크포인트 사용 여부

DART 승인 전에는 "annual" 모드로 실행한다.

"all" 모드에서는 DART가 없으면 연간 검색만 실행하고 분기 검색은 건너뛰어야 한다.

5. GitHub Secrets

필수:

- FIN_API_KEY
- KRX_API_KEY

선택:

- DART_API_KEY

DART_API_KEY가 없어도 연간 검색이 실패해서는 안 된다.

6. 기존 Python 코드의 주요 기능

기존 worker.py에는 다음 기능이 구현되어 있었다.

1. KRX 상장종목 조회
2. 금융위원회 연간 재무정보 조회
3. 연결·별도 재무제표 구분
4. 3개 연도 매출 및 영업이익 분석
5. 매출 연속 성장 조건 검사
6. 체크포인트 저장 및 재개
7. DART 기업코드 다운로드 및 캐시
8. DART 분기별 누적 재무정보 조회
9. 누적 데이터를 개별 분기로 환산
10. 분기별 성장률 분석
11. CSV 및 JSON 결과 저장
12. 연간·분기 통합 데이터 생성
13. API 재시도 및 호출 제한 대응
14. 오류 및 실행 상태 기록

7. 연간 검색 조건

기존 코드의 핵심 조건은 다음과 같다.

- 3개 연도 매출이 연속 증가
- 3개 연도 영업이익이 모두 흑자
- 매출액이 양수
- 동일한 재무제표 기준(연결 또는 별도)으로 비교
- 매출 증가율 및 영업이익 증가율 계산

예를 들어 종료 연도가 2025년이면 2023년, 2024년, 2025년을 비교한다.

8. 분기 검색 조건

DART 승인 후 활성화할 기능:

- 1분기
- 반기
- 3분기
- 사업보고서 연간 데이터
- 개별 분기 환산
- 전년 동기 대비 매출 증가율
- 전년 동기 대비 영업이익 증가율
- 영업이익률 비교

분기 데이터는 DART API의 누적 실적을 이용해 개별 분기로 환산한다.

9. 결과 파일

연간:

- latest.csv
- latest.json
- errors.csv
- no_data.csv
- retry_list.csv
- run_info.json

분기:

- quarterly.csv
- quarterly_detail.csv
- quarterly_cumulative.csv
- quarterly_top.csv
- quarterly_errors.csv
- quarterly_no_data.csv
- quarterly.json
- quarterly_company.json
- quarterly_run_info.json

통합:

- annual_quarterly.csv
- annual_quarterly.json
- integrated_run_info.json

10. 현재까지 확인해야 할 문제

기존 worker.py는 전체적으로 기능이 많지만 실전 실행 전에 다음 사항을 검증해야 한다.

1. 금융위원회 API의 실제 응답 필드와 재무정보 추출 정확성
2. KRX 상장종목 API의 실제 응답 구조
3. 연결·별도 재무제표 구분의 정확성
4. API 인증 실패와 승인 대기 상태 처리
5. 연간 체크포인트의 중단 후 재개 정확성
6. 분기 검색에서 DART 계정명 중복 처리
7. 분기별 누적 데이터의 개별 분기 환산 정확성
8. 결과 파일의 누락 및 중복 여부
9. GitHub Actions의 전체 실행 시간과 API 호출 제한

이전 답변에서 개선된 전체 코드 제공을 진행했으나, 실데이터 검증은 아직 완료되지 않았다.

11. 앞으로 진행할 작업

우선순위:

1. DART 없이 작동하는 연간 검색 완성
2. worker.py 최종 전체 코드 정리
3. YAML 워크플로 전체 코드 정리
4. requirements.txt 확정
5. API 인증 및 응답 필드 검증
6. 연간 검색 실제 테스트
7. 체크포인트 재개 테스트
8. 결과 CSV 정확성 검증
9. DART 승인 완료 후 분기 검색 활성화
10. 연간·분기 통합 검색 완성

12. 다음 대화에서 반드시 지킬 사항

- 기존 코드를 부분 수정하는 방식보다 교체 가능한 전체 코드를 우선 제공한다.
- YAML과 Python 코드는 서로 호환되어야 한다.
- 실제 존재하지 않는 명령행 인자를 추가하지 않는다.
- DART API 승인 전에도 연간 검색이 가능해야 한다.
- DART API가 없는 경우 분기 검색을 자동으로 건너뛴다.
- API 키를 코드에 직접 입력하지 않고 GitHub Secrets를 이용한다.
- 오류가 발생하면 원인을 확인할 수 있도록 로그를 남긴다.
- 중단 후 재실행 시 이미 수집한 데이터를 최대한 재사용한다.
- 실제 API 필드와 일치하는지 검증하지 않은 기능을 정상 작동한다고 단정하지 않는다.
- 최종 코드는 복사해서 바로 붙여넣을 수 있도록 파일별 전체 코드로 제공한다.

현재 최우선 목표: DART 승인 없이 금융위원회 API와 KRX API만으로 국내 주식 전체 연간 재무 스크리닝을 안정적으로 실행하는 완성본을 만드는 것.
