
import streamlit as st
import pandas as pd
import json
from pathlib import Path
from datetime import datetime

# ==========================================
# 1. 기본 설정
# ==========================================

st.set_page_config(
    page_title="국내 주식 재무 스크리너",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed"
)

st.title("📈 국내 주식 재무 스크리너")
st.caption(
    "국내 상장기업 3년 연속 매출 증가 및 "
    "영업이익 흑자 종목 검색"
)

RESULT_DIR = Path("results")

CSV_FILE = RESULT_DIR / "latest.csv"
INFO_FILE = RESULT_DIR / "run_info.json"
ERROR_FILE = RESULT_DIR / "errors.csv"

ACTIONS_URL = (
    "https://github.com/gjhVV/"
    "korea-stock-screener/actions"
)

# ==========================================
# 2. 상단 메뉴
# ==========================================

col1, col2 = st.columns(2)

with col1:
    st.link_button(
        "🚀 백그라운드 검색 실행",
        ACTIONS_URL,
        use_container_width=True
    )

with col2:
    if st.button(
        "🔄 검색 결과 새로고침",
        use_container_width=True
    ):
        st.rerun()

st.info(
    "검색은 GitHub Actions에서 백그라운드로 실행됩니다. "
    "사이트를 닫아도 검색 작업은 계속됩니다."
)

# ==========================================
# 3. 결과 파일 확인
# ==========================================

if not CSV_FILE.exists():

    st.warning(
        "아직 검색 결과가 없습니다. "
        "GitHub Actions에서 검색을 실행해주세요."
    )

    st.link_button(
        "GitHub Actions 열기",
        ACTIONS_URL
    )

    st.stop()

# ==========================================
# 4. CSV 데이터 읽기
# ==========================================

try:

    df = pd.read_csv(
        CSV_FILE,
        encoding="utf-8-sig"
    )

except Exception as error:

    st.error(
        f"검색 결과 파일 읽기 실패: {error}"
    )

    st.stop()

# ==========================================
# 5. 실행 정보 읽기
# ==========================================

info = {}

if INFO_FILE.exists():

    try:

        with open(
            INFO_FILE,
            "r",
            encoding="utf-8"
        ) as file:

            info = json.load(file)

    except Exception as error:

        st.warning(
            f"검색 실행 정보 읽기 실패: {error}"
        )

# ==========================================
# 6. 검색 실행 정보
# ==========================================

st.subheader("📋 검색 실행 정보")

a, b, c = st.columns(3)

a.metric(
    "검색 대상",
    f"{info.get('total_stocks', 0):,}개"
)

b.metric(
    "조건 충족",
    f"{info.get('matched_stocks', len(df)):,}개"
)

c.metric(
    "조회 오류",
    f"{info.get('error_count', 0):,}건"
)

d, e, f = st.columns(3)

d.metric(
    "검색 시장",
    str(info.get("market", "-"))
)

e.metric(
    "검색 연도",
    str(info.get("years", "-"))
)

f.metric(
    "검색 완료 시간",
    str(info.get("completed_at", "-"))
)

if info.get("status") == "failed":

    st.error(
        "최근 검색이 실패했습니다. "
        "표시된 결과가 이전 검색 결과일 수 있습니다."
    )

st.divider()

# ==========================================
# 7. 데이터 검증
# ==========================================

if df.empty:

    st.warning(
        "검색 조건을 충족한 종목이 없습니다."
    )

    st.stop()

if "종목명" not in df.columns:

    st.error(
        "CSV에 종목명 컬럼이 없습니다. "
        "worker.py의 결과 저장 형식을 확인해주세요."
    )

    st.stop()

# ==========================================
# 8. 검색 및 필터
# ==========================================

st.subheader("🔎 종목 검색 및 조건 설정")

col1, col2 = st.columns(2)

with col1:

    search_name = st.text_input(
        "종목명 검색",
        placeholder="종목명을 입력하세요"
    )

with col2:

    market_options = ["전체"]

    if "시장" in df.columns:

        market_options += sorted(
            df["시장"]
            .dropna()
            .astype(str)
            .unique()
            .tolist()
        )

    selected_market = st.selectbox(
        "시장 선택",
        market_options
    )

# ==========================================
# 9. 정렬 기준
# ==========================================

sort_options = [
    "3년 누적 매출 증가율(%)",
    "최근 매출 증가율(%)"
]

available_sort = [
    col for col in sort_options
    if col in df.columns
]

if available_sort:

    sort_column = st.selectbox(
        "종목 정렬 기준",
        available_sort
    )

else:

    sort_column = None

# ==========================================
# 10. 필터 적용
# ==========================================

view = df.copy()

# 종목명 검색

if search_name:

    view = view[
        view["종목명"]
        .astype(str)
        .str.contains(
            search_name,
            case=False,
            na=False
        )
    ]

# 시장 필터

if (
    selected_market != "전체"
    and "시장" in view.columns
):

    view = view[
        view["시장"] == selected_market
    ]

# 최근 매출 증가율 숫자 변환

growth_column = "최근 매출 증가율(%)"

if growth_column in view.columns:

    view[growth_column] = pd.to_numeric(
        view[growth_column],
        errors="coerce"
    )

    min_growth = st.slider(
        "최소 최근 매출 증가율 (%)",
        min_value=0,
        max_value=300,
        value=0,
        step=1
    )

    view = view[
        view[growth_column] >= min_growth
    ]

# 정렬

if sort_column:

    view[sort_column] = pd.to_numeric(
        view[sort_column],
        errors="coerce"
    )

    view = view.sort_values(
        sort_column,
        ascending=False,
        na_position="last"
    )

# ==========================================
# 11. 검색 결과 요약
# ==========================================

st.divider()

st.subheader("📊 검색 결과")

col1, col2 = st.columns(2)

col1.metric(
    "전체 조건 충족 종목",
    f"{len(df):,}개"
)

col2.metric(
    "현재 검색 결과",
    f"{len(view):,}개"
)

# ==========================================
# 12. 페이지 설정
# ==========================================

page_size = st.selectbox(
    "페이지당 표시 종목 수",
    [10, 20, 30, 50, 100],
    index=1
)

total_items = len(view)

total_pages = max(
    1,
    (total_items + page_size - 1) // page_size
)

# 필터 조건별 페이지 상태 구분

page_key = (
    "stock_page_"
    + str(selected_market)
    + "_"
    + str(search_name)
    + "_"
    + str(min_growth if growth_column in df.columns else 0)
    + "_"
    + str(page_size)
)

if page_key not in st.session_state:

    st.session_state[page_key] = 1

current_page = st.session_state[page_key]

current_page = min(
    max(1, current_page),
    total_pages
)

st.session_state[page_key] = current_page

# ==========================================
# 13. 페이지 이동
# ==========================================

st.markdown("### 📄 페이지 이동")

col1, col2, col3, col4, col5 = st.columns(
    [1, 1, 2, 1, 1]
)

with col1:

    if st.button(
        "⏮ 처음",
        use_container_width=True
    ):

        st.session_state[page_key] = 1
        st.rerun()

with col2:

    if st.button(
        "◀ 이전",
        use_container_width=True
    ):

        st.session_state[page_key] = max(
            1,
            current_page - 1
        )

        st.rerun()

with col3:

    selected_page = st.selectbox(
        "페이지 선택",
        options=list(range(1, total_pages + 1)),
        index=current_page - 1,
        label_visibility="collapsed",
        key=page_key + "_selector"
    )

    if selected_page != current_page:

        st.session_state[page_key] = selected_page
        st.rerun()

with col4:

    if st.button(
        "다음 ▶",
        use_container_width=True
    ):

        st.session_state[page_key] = min(
            total_pages,
            current_page + 1
        )

        st.rerun()

with col5:

    if st.button(
        "마지막 ⏭",
        use_container_width=True
    ):

        st.session_state[page_key] = total_pages
        st.rerun()

# ==========================================
# 14. 현재 페이지 데이터
# ==========================================

start_idx = (
    st.session_state[page_key] - 1
) * page_size

end_idx = min(
    start_idx + page_size,
    total_items
)

page_df = view.iloc[
    start_idx:end_idx
].copy()

st.caption(
    f"전체 {total_items:,}개 중 "
    f"{start_idx + 1 if total_items else 0:,} "
    f"~ {end_idx:,}번째 종목"
)

# ==========================================
# 15. 종목 테이블
# ==========================================

if page_df.empty:

    st.warning(
        "검색 조건에 해당하는 종목이 없습니다."
    )

else:

    st.dataframe(
        page_df,
        use_container_width=True,
        hide_index=True,
        height=650
    )

st.caption(
    f"현재 페이지: "
    f"{st.session_state[page_key]} / "
    f"{total_pages}"
)

# ==========================================
# 16. TOP 20 차트
# ==========================================

st.divider()

st.subheader("🏆 매출 증가율 TOP 20")

if sort_column and not view.empty:

    chart = view.head(20).copy()

    if "종목명" in chart.columns:

        chart = chart.set_index("종목명")

        st.bar_chart(
            chart[sort_column]
        )

else:

    st.info(
        "차트 데이터가 없습니다."
    )

# ==========================================
# 17. CSV 다운로드
# ==========================================

st.divider()

st.subheader("📥 검색 결과 다운로드")

csv_data = view.to_csv(
    index=False,
    encoding="utf-8-sig"
)

st.download_button(
    label="📥 현재 검색 결과 CSV 다운로드",
    data=csv_data,
    file_name="국내주식_재무검색결과.csv",
    mime="text/csv",
    use_container_width=True
)

# ==========================================
# 18. API 오류 확인
# ==========================================

with st.expander("🔎 API 조회 오류 확인"):

    if ERROR_FILE.exists():

        try:

            errors = pd.read_csv(
                ERROR_FILE,
                encoding="utf-8-sig"
            )

            st.write(
                f"조회 오류: {len(errors):,}건"
            )

            st.dataframe(
                errors,
                use_container_width=True,
                hide_index=True
            )

        except Exception as error:

            st.error(
                f"오류 파일 읽기 실패: {error}"
            )

    else:

        st.success(
            "오류 파일이 없거나 조회 오류가 없습니다."
        )

# ==========================================
# 19. 데이터 안내
# ==========================================

st.divider()

st.caption(
    "데이터 출처: 금융위원회 기업재무정보 및 "
    "KRX 상장종목정보"
)

st.caption(
    "검색 기준: 3년 연속 매출 증가 및 "
    "3년 연속 영업이익 흑자"
)

st.caption(
    "검색 결과는 투자 참고자료이며 "
    "매수 추천이 아닙니다."
)

st.caption(
    "화면 갱신 시간: "
    + datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )
)
