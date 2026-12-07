
import streamlit as st
import pandas as pd
import json
import numpy as np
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
st.caption("3년 연속 매출 증가 및 영업이익 흑자 종목 검색")

RESULT_DIR = Path("results")

CSV_FILE = RESULT_DIR / "latest.csv"
INFO_FILE = RESULT_DIR / "run_info.json"
ERROR_FILE = RESULT_DIR / "errors.csv"

ACTIONS_URL = (
    "https://github.com/gjhVV/"
    "korea-stock-screener/actions"
)

# ==========================================
# 2. 공통 함수
# ==========================================

def numeric_column(series):
    """문자열, 쉼표, 결측치 등을 안전하게 숫자로 변환"""

    return pd.to_numeric(
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip()
        .replace({
            "": np.nan,
            "-": np.nan,
            "None": np.nan,
            "nan": np.nan
        }),
        errors="coerce"
    ).replace(
        [np.inf, -np.inf],
        np.nan
    )


def move_name_first(data):
    """종목명을 첫 번째 열로 이동"""

    data = data.copy()

    if "종목명" in data.columns:

        columns = data.columns.tolist()
        columns.remove("종목명")
        columns.insert(0, "종목명")

        data = data[columns]

    return data


def format_completed_time(value):
    """검색 완료 시간을 간결하게 표시"""

    if value is None:
        return "-"

    value = str(value).strip()

    if not value or value.lower() in ["none", "nan"]:
        return "-"

    try:
        # ISO 형식 날짜 처리
        dt = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        return dt.strftime("%Y-%m-%d %H:%M")

    except (ValueError, TypeError):

        # 일반 문자열이면 길이를 제한하지 않고 원본 유지
        return value


# ==========================================
# 3. 상단 메뉴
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
    "검색은 GitHub Actions에서 실행됩니다. "
    "사이트를 닫아도 검색 작업은 계속됩니다."
)

# ==========================================
# 4. 결과 파일 확인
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
# 5. CSV 읽기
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
# 6. 실행 정보 읽기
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
# 7. 검색 실행 정보 - 컴팩트 디자인
# ==========================================

st.markdown(
    """
    <style>

    /* 검색 실행 정보 카드 */
    div[data-testid="stMetric"] {
        padding: 5px 8px !important;
        background-color: rgba(128, 128, 128, 0.07);
        border-radius: 7px;
        min-height: 58px;
    }

    /* 항목 제목 */
    div[data-testid="stMetricLabel"] {
        font-size: 11px !important;
    }

    /* 기본 숫자 */
    div[data-testid="stMetricValue"] {
        font-size: 18px !important;
        white-space: normal !important;
    }

    /* 완료 시간만 작게 */
    div[data-testid="stColumn"]:last-child
    div[data-testid="stMetricValue"] {
        font-size: 13px !important;
        line-height: 1.4 !important;
        white-space: nowrap !important;
    }

    </style>
    """,
    unsafe_allow_html=True
)

st.markdown("##### 📋 검색 실행 정보")

# 첫 번째 줄
a, b, c, d = st.columns(4)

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

d.metric(
    "검색 시장",
    str(info.get('market', '-'))
)

# 두 번째 줄
e, f = st.columns([1, 2])

e.metric(
    "검색 연도",
    str(info.get('years', '-'))
)

f.metric(
    "검색 완료 시간",
    format_completed_time(
        info.get('completed_at', '-')
    )
)

if info.get("status") == "failed":

    st.error(
        "최근 검색이 실패했습니다. "
        "표시 결과가 이전 검색 결과일 수 있습니다."
    )

st.divider()

# ==========================================
# 8. 데이터 검증
# ==========================================

if df.empty:

    st.warning(
        "검색 조건을 충족한 종목이 없습니다."
    )

    st.stop()

if "종목명" not in df.columns:

    st.error(
        "CSV에 종목명 컬럼이 없습니다."
    )

    st.stop()

# ==========================================
# 9. 숫자 컬럼 변환
# ==========================================

growth_columns = [
    "최근 매출 증가율(%)",
    "3년 누적 매출 증가율(%)"
]

for column in growth_columns:

    if column in df.columns:

        df[column] = numeric_column(
            df[column]
        )

# ==========================================
# 10. 종목 검색 및 시장 선택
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
# 11. 정렬 기준
# ==========================================

available_sort = [
    column for column in [
        "3년 누적 매출 증가율(%)",
        "최근 매출 증가율(%)"
    ]
    if column in df.columns
]

if available_sort:

    sort_column = st.selectbox(
        "종목 정렬 기준",
        available_sort,
        key="main_sort"
    )

else:

    sort_column = None

# ==========================================
# 12. 필터 적용
# ==========================================

view = df.copy()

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

if (
    selected_market != "전체"
    and "시장" in view.columns
):

    view = view[
        view["시장"].astype(str)
        == selected_market
    ]

growth_column = "최근 매출 증가율(%)"

if growth_column in view.columns:

    min_growth = st.slider(
        "최소 최근 매출 증가율 (%)",
        min_value=0.0,
        max_value=300.0,
        value=0.0,
        step=1.0
    )

    view = view[
        view[growth_column].notna()
        & (view[growth_column] >= min_growth)
    ]

else:

    min_growth = 0

if sort_column:

    view = view.sort_values(
        sort_column,
        ascending=False,
        na_position="last"
    )

# ==========================================
# 13. 검색 결과 요약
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
# 14. 페이지 설정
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

page_key = "stock_current_page"

if page_key not in st.session_state:

    st.session_state[page_key] = 1

current_page = min(
    max(1, st.session_state[page_key]),
    total_pages
)

st.session_state[page_key] = current_page

# ==========================================
# 15. 페이지 이동
# ==========================================

st.markdown("### 📄 페이지 이동")

col1, col2, col3, col4, col5 = st.columns(
    [1, 1, 2, 1, 1]
)

with col1:

    if st.button("⏮ 처음", use_container_width=True):

        st.session_state[page_key] = 1
        st.rerun()

with col2:

    if st.button("◀ 이전", use_container_width=True):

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
        key="page_selector"
    )

    if selected_page != current_page:

        st.session_state[page_key] = selected_page
        st.rerun()

with col4:

    if st.button("다음 ▶", use_container_width=True):

        st.session_state[page_key] = min(
            total_pages,
            current_page + 1
        )

        st.rerun()

with col5:

    if st.button("마지막 ⏭", use_container_width=True):

        st.session_state[page_key] = total_pages
        st.rerun()

# ==========================================
# 16. 현재 페이지 데이터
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

page_df = move_name_first(page_df)

st.caption(
    f"전체 {total_items:,}개 중 "
    f"{start_idx + 1 if total_items else 0:,} "
    f"~ {end_idx:,}번째 종목"
)

# ==========================================
# 17. 종목 테이블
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
# 18. TOP 20 정렬 기준 및 그래프
# ==========================================

st.divider()

st.subheader("🏆 매출 증가율 TOP 20")

top20_options = [
    "최근 매출 증가율(%)",
    "3년 누적 매출 증가율(%)"
]

top20_available = [
    column for column in top20_options
    if column in view.columns
]

if not top20_available:

    st.warning(
        "TOP 20 그래프에 사용할 매출 증가율 컬럼이 없습니다."
    )

else:

    top20_sort = st.selectbox(
        "TOP 20 정렬 기준",
        options=top20_available,
        index=0,
        key="top20_sort"
    )

    # 원본 데이터 보호
    chart_df = view.copy()

    # 숫자 변환
    chart_df[top20_sort] = numeric_column(
        chart_df[top20_sort]
    )

    # 유효한 데이터만 사용
    chart_df = chart_df.dropna(
        subset=[top20_sort, "종목명"]
    )

    # 종목명 문자열 정리
    chart_df["종목명"] = (
        chart_df["종목명"]
        .astype(str)
        .str.strip()
    )

    chart_df = chart_df[
        chart_df["종목명"] != ""
    ]

    # 증가율 내림차순 정렬
    chart_df = chart_df.sort_values(
        by=top20_sort,
        ascending=False
    )

    # 상위 20개
    chart_df = chart_df.head(20).copy()

    if chart_df.empty:

        st.info(
            "표시할 TOP 20 데이터가 없습니다."
        )

    else:

        st.caption(
            f"정렬 기준: {top20_sort}"
        )

        # 종목명 중복 방지용 그래프 라벨
        if "종목코드" in chart_df.columns:

            chart_df["차트명"] = (
                chart_df["종목명"]
                + " ("
                + chart_df["종목코드"]
                .fillna("")
                .astype(str)
                + ")"
            )

        else:

            chart_df["차트명"] = (
                chart_df["종목명"]
                + " #"
                + chart_df.index.astype(str)
            )

        # 그래프 데이터 생성
        chart_data = chart_df[
            ["차트명", top20_sort]
        ].copy()

        chart_data = chart_data.set_index(
            "차트명"
        )

        chart_data = chart_data.sort_values(
            by=top20_sort,
            ascending=True
        )

        # 그래프 출력
        st.markdown("#### 📊 매출 증가율 그래프")

        st.bar_chart(
            chart_data,
            use_container_width=True
        )

        # TOP 20 순위표
        st.markdown("#### 🏅 TOP 20 순위표")

        chart_df.insert(
            0,
            "순위",
            range(1, len(chart_df) + 1)
        )

        display_columns = [
            column for column in [
                "순위",
                "종목명",
                "종목코드",
                "시장",
                "최근 매출 증가율(%)",
                "3년 누적 매출 증가율(%)"
            ]
            if column in chart_df.columns
        ]

        st.dataframe(
            chart_df[display_columns],
            use_container_width=True,
            hide_index=True
        )

# ==========================================
# 19. CSV 다운로드
# ==========================================

st.divider()

st.subheader("📥 검색 결과 다운로드")

csv_data = move_name_first(view)

st.download_button(
    label="📥 현재 검색 결과 CSV 다운로드",
    data=csv_data.to_csv(
        index=False,
        encoding="utf-8-sig"
    ),
    file_name="국내주식_재무검색결과.csv",
    mime="text/csv",
    use_container_width=True
)

# ==========================================
# 20. API 오류 확인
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
# 21. 하단 안내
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
    "검색 결과는 투자 참고자료이며 매수 추천이 아닙니다."
)

st.caption(
    "화면 갱신 시간: "
    + datetime.now().strftime("%Y-%m-%d %H:%M:%S")
)
