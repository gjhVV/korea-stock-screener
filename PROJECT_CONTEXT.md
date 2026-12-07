
# 국내 주식 재무 스크리너 프로젝트 인수인계 문서

## 1. 프로젝트 개요

국내 코스피 및 코스닥 상장기업 중 다음 재무조건을 만족하는 종목을 자동 검색하는 프로그램.

### 핵심 검색 조건

1. 최근 3개 사업연도 매출액이 매년 증가
2. 최근 3개 사업연도 영업이익이 모두 흑자
3. 동일한 재무제표 기준으로 비교
4. 연결재무제표 우선, 불가능하면 별도재무제표 사용

예시:
- 2023년 매출 < 2024년 매출 < 2025년 매출
- 2023년 영업이익 > 0
- 2024년 영업이익 > 0
- 2025년 영업이익 > 0

## 2. GitHub 저장소

저장소:
https://github.com/gjhVV/korea-stock-screener

Streamlit 사이트:
https://korea-stock-screener-abf6id75nanhfnmblqxdqs.streamlit.app/

GitHub Actions:
https://github.com/gjhVV/korea-stock-screener/actions

저장소는 Public으로 설정 완료.

## 3. 사용 API

### 금융위원회 기업재무정보 API

서비스명:
금융위원회_기업재무정보

END POINT:
https://apis.data.go.kr/1160100/service/GetFinaStatInfoService_V2

재무정보 조회:
getSummFinaStat_V2

### KRX 상장종목정보 API

종목 조회:
https://apis.data.go.kr/1160100/GetKrxListedInfoService_V2/getItemInfo_V2

### 인증키

GitHub Secrets에 저장.

- FIN_API_KEY
- KRX_API_KEY

주의:
인증키를 코드, 공개 저장소, README 등에 직접 입력하지 않는다.

## 4. 프로젝트 구성

주요 파일:

- worker.py : 주식 재무정보 수집 및 검색
- app.py : Streamlit 웹사이트
- requirements.txt : Python 라이브러리
- .gitignore : 불필요한 파일 및 비밀정보 제외
- .github/workflows/ : GitHub Actions 설정
- results/latest.csv : 최종 검색 결과
- results/run_info.json : 검색 실행 정보
- results/errors.csv : API 조회 오류
- results/api_sample.json : API 응답 샘플
- results/failure.json : 검색 실패 정보

## 5. 백그라운드 검색 방식

GitHub Actions를 사용한다.

수동으로 검색을 실행하면 다음 작업이 진행된다.

1. KRX 상장종목 조회
2. 코스피 및 코스닥 종목 필터링
3. 금융위원회 API로 3개년 재무정보 조회
4. 매출 증가 여부 확인
5. 영업이익 흑자 여부 확인
6. 조건에 맞는 종목 추출
7. CSV 및 JSON 저장
8. GitHub 저장소에 결과 자동 반영

화면을 닫아도 검색 작업은 계속 진행된다.

## 6. 현재 검색 성능 및 결과

최근 정상 검색 기록:

- 검색 대상: 2,662개
- 조건 충족: 557개
- 오류: 3개
- 검색 시간: 약 13분 46초
- 동시 조회: 6개

이 수치는 특정 실행 결과이며 매번 달라질 수 있다.

이전에는 API 호출 제한 및 인증키 오류가 발생했지만 이후 정상적으로 전체 검색이 완료된 기록이 있다.

## 7. GitHub Actions 설정

워크플로 파일:

.github/workflows/manual-search.yml

주요 기능:

- workflow_dispatch 수동 실행
- 검색연도 선택
- ALL / KOSPI / KOSDAQ 시장 선택
- Python 3.11 실행
- FIN_API_KEY 및 KRX_API_KEY Secrets 사용
- 검색 성공 시 results 폴더 자동 커밋
- 실행 로그 Artifact 업로드

## 8. 현재 Streamlit 웹사이트 기능

app.py에서 구현한 기능:

1. GitHub Actions 검색 실행 페이지 연결
2. 검색 결과 새로고침
3. 검색 실행 정보 표시
4. 전체 검색 대상 종목 표시
5. 조건 충족 종목 수 표시
6. API 오류 수 표시
7. 검색연도 및 시장 표시
8. 종목명 검색
9. 코스피 / 코스닥 필터
10. 최근 매출 증가율 필터
11. 정렬 기준 선택
12. 페이지 방식 종목 목록 표시
13. 종목명을 첫 번째 열에 배치
14. 매출 증가율 TOP 20 그래프
15. TOP 20 순위표
16. CSV 다운로드
17. API 오류 확인

## 9. 최근 수정 작업

### 종목 목록

기존 드래그 방식 대신 페이지 방식으로 변경.

페이지당 표시 수:
- 10개
- 20개
- 30개
- 50개
- 100개

종목명을 첫 번째 열로 배치.

### TOP 20 그래프

정렬 기준:
- 최근 매출 증가율(%)
- 3년 누적 매출 증가율(%)

수정 내용:
- 숫자형 변환
- 결측치 제거
- 무한대 제거
- 종목명 중복 처리
- 상위 20개 정렬
- 그래프 및 순위표 표시

최근 대화에서 전체 app.py 코드를 다시 작성했지만 실제 GitHub 적용 및 실행 성공 여부는 아직 확인되지 않았다.

## 10. 현재 사용 중인 app.py 관련 주의사항

최근 제공된 전체 코드에는 다음 라이브러리가 사용된다.

- streamlit
- pandas
- numpy

requirements.txt에 numpy가 없다면 추가해야 한다.

TOP 20 그래프는 Streamlit의 st.bar_chart를 사용한다.

실제 실행 후 그래프 오류가 재발하면 오류 메시지를 확인하고 수정한다.

## 11. 앞으로 진행할 작업

우선순위:

1. 최신 app.py를 GitHub에 적용
2. Streamlit 사이트에서 정상 작동 여부 확인
3. TOP 20 정렬 기준 변경 시 그래프 오류가 해결되었는지 확인
4. 종목명 검색 및 페이지 이동 테스트
5. CSV 다운로드 테스트
6. GitHub Actions 검색 결과와 웹사이트 데이터 일치 확인
7. API 오류 3건의 원인 분석
8. 전체 검색 속도 추가 개선

## 12. 향후 추가하고 싶은 기능

- 종목 상세 재무정보
- 3개년 매출액 및 영업이익 추이
- 영업이익 증가율
- 영업이익률
- 영업이익률 개선 종목 검색
- 매출 증가율 TOP 50
- 영업이익 증가율 TOP 20
- 시가총액 필터
- PER / PBR 필터
- 부채비율 필터
- 배당수익률 필터
- 관심종목 저장
- 종목별 차트
- 재무정보 상세 페이지

## 13. 개발 진행 시 반드시 지킬 사항

1. 기존 정상 작동 기능을 삭제하지 않는다.
2. 부분 수정 요청이 아닌 전체 코드 요청이면 파일 전체 코드를 제공한다.
3. 인증키는 절대로 코드에 직접 넣지 않는다.
4. GitHub Actions 백그라운드 검색 구조를 유지한다.
5. Streamlit은 GitHub에 저장된 검색 결과를 읽는 구조로 유지한다.
6. API 호출량과 속도를 고려한다.
7. 실제 실행하지 않은 코드를 정상 작동한다고 단정하지 않는다.
8. 재무정보가 없는 종목과 API 오류 종목을 구분한다.
9. 매출 및 영업이익은 동일한 재무제표 기준으로 비교한다.
10. 검색 결과의 정확성을 속도보다 우선한다.

---

# 새 대화에서 이어서 작업하는 방법

이 문서를 새 대화에 첨부하거나 내용을 붙여넣는다.

다음 문장을 함께 입력한다.

"이 문서는 내가 개발 중인 국내 주식 재무 스크리너 프로젝트의 인수인계 문서야. 기존 개발 구조와 진행 상황을 파악하고 이전 작업을 이어서 진행해줘. 기존 정상 기능은 유지하고 수정할 때는 전체 코드를 제공해줘."

