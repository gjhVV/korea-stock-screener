
import json
import re
from pathlib import Path
from datetime import datetime

import numpy as np
import pandas as pd
import streamlit as st


# =====================================================
# 1. 기본 설정
# =====================================================

st.set_page_config(
    page_title="국내 주식 통합 재무 대시보드",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded"
)

RESULT_DIR = Path("results")

ANNUAL_FILE = RESULT_DIR / "latest.csv"
QUARTERLY_FILE = RESULT_DIR / "latest_quarterly.csv"
INFO_FILE = RESULT_DIR / "run_info.json"
ERROR_FILE = RESULT_DIR / "errors.csv"
QUARTERLY_ERROR_FILE = RESULT_DIR / "quarterly_errors.csv"

ACTIONS_URL = (
    "https://github.com/gjhVV/"
    "korea-stock-screener/actions"
)


# =====================================================
# 2. 화면 디자인
# =====================================================

st.markdown("""
<style>
.block-container {
    padding-top: 1.5rem;
    padding-bottom: 3rem;
}

div[data-testid="stMetric"] {
    background: rgba(128,128,128,0.07);
    border: 1px solid rgba(128,128,128,0.15);
    padding: 15px;
    border-radius: 10px;
}

div[data-testid="stMetricValue"] {
    font-size: 25px;
}

[data-testid="stDataFrame"] {
    width: 100%;
}

section[data-testid="stSidebar"] {
    min-width: 260px;
}

</style>
""", unsafe_allow_html=True)


# =====================================================
# 3. 공통 함수
# =====================================================

def read_csv_safe(path):

    if not path.exists():
        return pd.DataFrame()

    try:
        return pd.read_csv(
            path,
            encoding="utf-8-sig"
        )
    except Exception:
        try:
            return pd.read_csv(
                path,
                encoding="utf-8"
            )
        except Exception:
            return pd.DataFrame()


def read_json_safe(path):

    if not path.exists():
        return {}

    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def to_number(series):

    return pd.to_numeric(
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip()
        .replace({
            "": np.nan,
            "-": np.nan,
            "None": np.nan,
            "nan": np.nan,
            "NaN": np.nan
        }),
        errors="coerce"
    ).replace(
        [np.inf, -np.inf],
        np.nan
    )


def clean_code(value):

    if pd.isna(value):
        return ""

    value = str(value).strip()

    value = re.sub(r"\.0$", "", value)

    return value.zfill(6)


def format_time(value):

    if not value:
        return "-"

    try:
        dt = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(value)


def format_억원(value):

    if pd.isna(value):
        return "-"

    return f"{value:,.2f}억"


def safe_growth(current, previous):

    if pd.isna(current) or pd.isna(previous):
        return np.nan

    if previous == 0:
        return np.nan

    return (current / abs(previous) - 1) * 100


def move_name_first(df):

    if "종목명" not in df.columns:
        return df

    cols = df.columns.tolist()
    cols.remove("종목명")
    cols.insert(0, "종목명")

    return df[cols]


def load_data():

    annual = read_csv_safe(ANNUAL_FILE)
    quarterly = read_csv_safe(QUARTERLY_FILE)

    info = read_json_safe(INFO_FILE)

    errors = read_csv_safe(ERROR_FILE)
    quarterly_errors = read_csv_safe(
        QUARTERLY_ERROR_FILE
    )

    return (
        annual,
        quarterly,
        info,
        errors,
        quarterly_errors
    )


# =====================================================
# 4. 연간 데이터 정규화
# =====================================================

def normalize_annual(df):

    if df.empty:
        return pd.DataFrame()

    df = df.copy()

    if "종목코드" in df.columns:
        df["종목코드"] = df["종목코드"].apply(
            clean_code
        )

    metric_columns = [
        c for c in df.columns
        if re.match(r"^\d{4} 매출\(억원\)$", str(c))
        or re.match(r"^\d{4} 영업이익\(억원\)$", str(c))
    ]

    years = sorted(set(
        int(re.match(r"(\d{4})", c).group(1))
        for c in metric_columns
    ))

    records = []

    for _, row in df.iterrows():

        for year in years:

            sales_col = f"{year} 매출(억원)"
            profit_col = f"{year} 영업이익(억원)"

            if (
                sales_col not in df.columns
                or profit_col not in df.columns
            ):
                continue

            records.append({
                "종목명": row.get("종목명", ""),
                "종목코드": row.get("종목코드", ""),
                "시장": row.get("시장", ""),
                "재무제표": row.get("재무제표", ""),
                "연도": year,
                "매출(억원)": pd.to_numeric(
                    row[sales_col],
                    errors="coerce"
                ),
                "영업이익(억원)": pd.to_numeric(
                    row[profit_col],
                    errors="coerce"
                )
            })

    result = pd.DataFrame(records)

    if result.empty:
        return result

    result["매출 증가율(%)"] = (
        result.groupby("종목코드")["매출(억원)"]
        .pct_change(fill_method=None) * 100
    )

    result["영업이익 증가율(%)"] = (
        result.groupby("종목코드")["영업이익(억원)"]
        .pct_change(fill_method=None) * 100
    )

    return result


# =====================================================
# 5. 분기 데이터 정규화
# =====================================================

def normalize_quarterly(df):

    if df.empty:
        return pd.DataFrame()

    df = df.copy()

    required = [
        "종목명",
        "종목코드",
        "연도",
        "분기",
        "매출(억원)",
        "영업이익(억원)"
    ]

    missing = [
        c for c in required
        if c not in df.columns
    ]

    if missing:
        return pd.DataFrame()

    df["종목코드"] = df["종목코드"].apply(
        clean_code
    )

    df["연도"] = pd.to_numeric(
        df["연도"],
        errors="coerce"
    )

    df["분기"] = pd.to_numeric(
        df["분기"],
        errors="coerce"
    )

    df["매출(억원)"] = to_number(
        df["매출(억원)"]
    )

    df["영업이익(억원)"] = to_number(
        df["영업이익(억원)"]
    )

    df = df.dropna(
        subset=[
            "종목코드",
            "연도",
            "분기",
            "매출(억원)",
            "영업이익(억원)"
        ]
    )

    df["연도"] = df["연도"].astype(int)
    df["분기"] = df["분기"].astype(int)

    df = df[
        df["분기"].between(1, 4)
    ]

    df = df.sort_values(
        ["종목코드", "연도", "분기"]
    )

    # 동일 기업, 동일 분기 중복 제거
    df = df.drop_duplicates(
        subset=["종목코드", "연도", "분기"],
        keep="last"
    )

    # 전년 동기 비교용 데이터 생성
    previous = df[
        [
            "종목코드",
            "연도",
            "분기",
            "매출(억원)",
            "영업이익(억원)"
        ]
    ].copy()

    previous["연도"] += 1

    previous = previous.rename(columns={
        "매출(억원)": "전년 동기 매출(억원)",
        "영업이익(억원)": "전년 동기 영업이익(억원)"
    })

    df = df.merge(
        previous,
        on=["종목코드", "연도", "분기"],
        how="left"
    )

    df["매출 증가율(%)"] = df.apply(
        lambda r: safe_growth(
            r["매출(억원)"],
            r["전년 동기 매출(억원)"]
        ),
        axis=1
    )

    df["영업이익 증가율(%)"] = df.apply(
        lambda r: safe_growth(
            r["영업이익(억원)"],
            r["전년 동기 영업이익(억원)"]
        ),
        axis=1
    )

    df["기간"] = (
        df["연도"].astype(str)
        + "년 "
        + df["분기"].astype(str)
        + "분기"
    )

    return df.reset_index(drop=True)


# =====================================================
# 6. 연간 성장 조건 분석
# =====================================================

def analyze_annual(annual):

    if annual.empty:
        return pd.DataFrame()

    records = []

    for code, group in annual.groupby("종목코드"):

        group = group.sort_values("연도")

        group = group.dropna(
            subset=[
                "매출(억원)",
                "영업이익(억원)"
            ]
        )

        if len(group) < 3:
            continue

        last = group.tail(3)

        sales = last["매출(억원)"].tolist()
        profits = last["영업이익(억원)"].tolist()

        if not all(x > 0 for x in sales):
            continue

        if not (
            sales[0] < sales[1] < sales[2]
        ):
            continue

        if not all(x > 0 for x in profits):
            continue

        first = last.iloc[0]
        recent = last.iloc[-1]

        records.append({
            "종목명": recent["종목명"],
            "종목코드": code,
            "시장": recent["시장"],
            "재무제표": recent["재무제표"],
            "최근 연도": int(recent["연도"]),
            "최근 매출(억원)": sales[2],
            "최근 영업이익(억원)": profits[2],
            "최근 매출 증가율(%)":
                safe_growth(sales[2], sales[1]),
            "3년 누적 매출 증가율(%)":
                safe_growth(sales[2], sales[0])
        })

    return pd.DataFrame(records)


# =====================================================
# 7. 분기 성장 조건 분석
# =====================================================

def analyze_quarterly(quarterly):

    if quarterly.empty:
        return pd.DataFrame()

    records = []

    for code, group in quarterly.groupby("종목코드"):

        group = group.sort_values(
            ["연도", "분기"]
        )

        group = group.dropna(
            subset=["매출 증가율(%)"]
        )

        if group.empty:
            continue

        recent = group.iloc[-1]

        # 최신 분기의 전년 동기 매출 증가
        if recent["매출 증가율(%)"] <= 0:
            continue

        if recent["매출(억원)"] <= 0:
            continue

        records.append({
            "종목명": recent["종목명"],
            "종목코드": code,
            "시장": recent.get("시장", ""),
            "최근 분기": recent["기간"],
            "매출(억원)": recent["매출(억원)"],
            "영업이익(억원)": recent["영업이익(억원)"],
            "매출 증가율(%)": recent["매출 증가율(%)"],
            "영업이익 증가율(%)":
                recent["영업이익 증가율(%)"]
        })

    return pd.DataFrame(records)


# =====================================================
# 8. 상단 헤더 및 데이터 읽기
# =====================================================

st.title("📈 국내 주식 통합 재무 대시보드")

st.caption(
    "연간 재무정보 · 분기 재무정보 · 성장성 분석 · 종목 비교"
)

top1, top2 = st.columns([1, 1])

with top1:
    st.link_button(
        "🚀 백그라운드 검색 실행",
        ACTIONS_URL,
        use_container_width=True
    )

with top2:
    if st.button(
        "🔄 데이터 새로고침",
        use_container_width=True
    ):
        st.rerun()


(
    raw_annual,
    raw_quarterly,
    info,
    errors,
    quarterly_errors
) = load_data()

annual = normalize_annual(raw_annual)
quarterly = normalize_quarterly(raw_quarterly)

annual_matches = analyze_annual(annual)
quarterly_matches = analyze_quarterly(quarterly)


# =====================================================
# 9. 데이터 수집 현황
# =====================================================

with st.expander("📡 데이터 수집 현황", expanded=False):

    c1, c2, c3 = st.columns(3)

    c1.metric(
        "연간 데이터 종목",
        f"{raw_annual['종목코드'].nunique():,}개"
        if "종목코드" in raw_annual.columns else "0개"
    )

    c2.metric(
        "분기 데이터 종목",
        f"{raw_quarterly['종목코드'].nunique():,}개"
        if "종목코드" in raw_quarterly.columns else "0개"
    )

    c3.metric(
        "연간 조회 오류",
        f"{len(errors):,}건"
    )

    st.write(
        "연간 검색 상태:",
        info.get("status", "정보 없음")
    )

    st.write(
        "연간 검색 완료:",
        format_time(info.get("completed_at"))
    )

    if not QUARTERLY_FILE.exists():
        st.warning(
            "분기 데이터 파일이 아직 없습니다. "
            "분기 수집 프로그램 연결이 필요합니다."
        )


# =====================================================
# 10. 통합 KPI
# =====================================================

annual_codes = set(
    annual_matches["종목코드"].astype(str)
) if not annual_matches.empty else set()

quarterly_codes = set(
    quarterly_matches["종목코드"].astype(str)
) if not quarterly_matches.empty else set()

both_codes = annual_codes & quarterly_codes

st.divider()

st.subheader("📊 통합 성장성 현황")

k1, k2, k3, k4 = st.columns(4)

k1.metric(
    "연간 성장 조건 충족",
    f"{len(annual_codes):,}개"
)

k2.metric(
    "분기 성장 조건 충족",
    f"{len(quarterly_codes):,}개"
)

k3.metric(
    "연간·분기 동시 충족",
    f"{len(both_codes):,}개"
)

k4.metric(
    "분기 데이터 수집 종목",
    f"{quarterly['종목코드'].nunique():,}개"
    if not quarterly.empty else "0개"
)


# =====================================================
# 11. 사이드바 필터
# =====================================================

st.sidebar.header("🔎 검색 조건")

search_name = st.sidebar.text_input(
    "종목명 검색",
    placeholder="기업명 입력"
)

market_options = ["전체", "KOSPI", "KOSDAQ"]

selected_market = st.sidebar.selectbox(
    "시장",
    market_options
)

st.sidebar.divider()

st.sidebar.caption(
    "필터는 각 분석 화면에 공통 적용됩니다."
)


def apply_filter(df):

    if df.empty:
        return df.copy()

    result = df.copy()

    if search_name:

        result = result[
            result["종목명"]
            .astype(str)
            .str.contains(
                search_name,
                case=False,
                regex=False,
                na=False
            )
        ]

    if (
        selected_market != "전체"
        and "시장" in result.columns
    ):

        result = result[
            result["시장"] == selected_market
        ]

    return result.reset_index(drop=True)


# =====================================================
# 12. 통합 메뉴
# =====================================================

tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs([
    "📅 연간 분석",
    "📆 분기 분석",
    "🔗 통합 검색",
    "🏆 TOP 20",
    "🔍 종목 상세",
    "⚙️ 데이터 관리"
])


# =====================================================
# TAB 1. 연간 분석
# =====================================================

with tab1:

    st.subheader("📅 연간 재무 실적")

    if annual.empty:

        st.warning(
            "연간 재무 데이터가 없습니다."
        )

    else:

        view = apply_filter(annual)

        sort_col = st.selectbox(
            "정렬 기준",
            [
                "매출(억원)",
                "영업이익(억원)",
                "매출 증가율(%)",
                "영업이익 증가율(%)"
            ],
            key="annual_sort"
        )

        view = view.sort_values(
            sort_col,
            ascending=False,
            na_position="last"
        )

        st.metric(
            "연간 재무 데이터",
            f"{len(view):,}건"
        )

        st.dataframe(
            view,
            use_container_width=True,
            hide_index=True,
            height=550
        )

        st.download_button(
            "📥 연간 데이터 CSV 다운로드",
            data=view.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            file_name="연간_재무정보.csv",
            mime="text/csv"
        )

        st.divider()

        st.subheader(
            "연간 성장 조건 충족 종목"
        )

        matches = apply_filter(annual_matches)

        if not matches.empty:

            matches = matches.sort_values(
                "3년 누적 매출 증가율(%)",
                ascending=False
            )

            st.dataframe(
                matches,
                use_container_width=True,
                hide_index=True
            )

        else:
            st.info(
                "현재 조건에 맞는 종목이 없습니다."
            )


# =====================================================
# TAB 2. 분기 분석
# =====================================================

with tab2:

    st.subheader("📆 분기 재무 실적")

    if quarterly.empty:

        st.warning(
            "분기 재무 데이터가 아직 연결되지 않았습니다."
        )

        st.markdown("""
        분기 데이터 수집기를 연결하면 다음 분석이 가능합니다.

        - 분기별 매출 및 영업이익
        - 전년 동기 매출 증가율
        - 전년 동기 영업이익 증가율
        - 분기별 성장 추세
        - 최근 분기 성장 기업
        """)

    else:

        view = apply_filter(quarterly)

        if view.empty:

            st.info("검색 결과가 없습니다.")

        else:

            years = sorted(
                view["연도"].unique(),
                reverse=True
            )

            selected_year = st.selectbox(
                "사업연도",
                ["전체"] + [str(y) for y in years],
                key="quarter_year"
            )

            if selected_year != "전체":

                view = view[
                    view["연도"] == int(selected_year)
                ]

            q1, q2, q3 = st.columns(3)

            q1.metric(
                "분기 데이터",
                f"{len(view):,}건"
            )

            q2.metric(
                "매출 증가 기업",
                f"{(view['매출 증가율(%)'] > 0).sum():,}개"
            )

            q3.metric(
                "영업이익 흑자 기업",
                f"{(view['영업이익(억원)'] > 0).sum():,}개"
            )

            sort_col = st.selectbox(
                "정렬 기준",
                [
                    "매출 증가율(%)",
                    "영업이익 증가율(%)",
                    "매출(억원)",
                    "영업이익(억원)"
                ],
                key="quarter_sort"
            )

            view = view.sort_values(
                sort_col,
                ascending=False,
                na_position="last"
            )

            st.dataframe(
                view,
                use_container_width=True,
                hide_index=True,
                height=500
            )

            st.download_button(
                "📥 분기 데이터 CSV 다운로드",
                data=view.to_csv(
                    index=False,
                    encoding="utf-8-sig"
                ),
                file_name="분기_재무정보.csv",
                mime="text/csv"
            )


# =====================================================
# TAB 3. 연간 + 분기 통합 검색
# =====================================================

with tab3:

    st.subheader(
        "🔗 연간·분기 동시 성장 기업"
    )

    st.caption(
        "연간 3년 연속 매출 증가 및 영업이익 흑자 "
        "+ 최신 분기 전년 동기 매출 증가"
    )

    if not both_codes:

        st.info(
            "두 조건을 동시에 충족하는 종목이 없거나 "
            "분기 데이터가 아직 충분하지 않습니다."
        )

    else:

        both = annual_matches[
            annual_matches["종목코드"].isin(both_codes)
        ].copy()

        latest_quarters = (
            quarterly[
                quarterly["종목코드"].isin(both_codes)
            ]
            .sort_values(["연도", "분기"])
            .groupby("종목코드")
            .tail(1)
        )

        merged = both.merge(
            latest_quarters[
                [
                    "종목코드",
                    "기간",
                    "매출(억원)",
                    "영업이익(억원)",
                    "매출 증가율(%)",
                    "영업이익 증가율(%)"
                ]
            ],
            on="종목코드",
            how="inner",
            suffixes=("_연간", "_분기")
        )

        merged = apply_filter(merged)

        merged = merged.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

        st.metric(
            "연간·분기 동시 성장 기업",
            f"{len(merged):,}개"
        )

        st.dataframe(
            merged,
            use_container_width=True,
            hide_index=True,
            height=500
        )

        st.download_button(
            "📥 통합 성장 기업 CSV 다운로드",
            data=merged.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            file_name="연간_분기_통합성장기업.csv",
            mime="text/csv"
        )


# =====================================================
# TAB 4. TOP 20
# =====================================================

with tab4:

    st.subheader("🏆 성장률 TOP 20")

    mode = st.radio(
        "분석 기준",
        [
            "연간 매출 증가율",
            "연간 누적 매출 증가율",
            "분기 매출 증가율",
            "분기 영업이익 증가율"
        ],
        horizontal=True,
        key="top_mode"
    )

    top_source = pd.DataFrame()
    top_column = None

    if mode == "연간 매출 증가율":

        top_source = annual_matches.copy()
        top_column = "최근 매출 증가율(%)"

    elif mode == "연간 누적 매출 증가율":

        top_source = annual_matches.copy()
        top_column = "3년 누적 매출 증가율(%)"

    elif mode == "분기 매출 증가율":

        top_source = quarterly_matches.copy()
        top_column = "매출 증가율(%)"

    elif mode == "분기 영업이익 증가율":

        top_source = quarterly.copy()
        top_column = "영업이익 증가율(%)"

    top_source = apply_filter(top_source)

    if (
        top_source.empty
        or top_column not in top_source.columns
    ):

        st.info(
            "해당 분석 기준에 사용할 데이터가 없습니다."
        )

    else:

        top_source[top_column] = to_number(
            top_source[top_column]
        )

        top_source = top_source.dropna(
            subset=[top_column]
        )

        top_source = top_source.sort_values(
            top_column,
            ascending=False
        ).head(20)

        if not top_source.empty:

            chart = top_source[
                ["종목명", top_column]
            ].copy()

            chart = chart.set_index("종목명")

            chart = chart.sort_values(
                top_column,
                ascending=True
            )

            st.bar_chart(
                chart,
                horizontal=True
            )

            st.dataframe(
                top_source,
                use_container_width=True,
                hide_index=True
            )


# =====================================================
# TAB 5. 종목 상세
# =====================================================

with tab5:

    st.subheader("🔍 기업별 재무 추세 분석")

    available_codes = set()

    if not annual.empty:
        available_codes.update(
            annual["종목코드"].dropna().unique()
        )

    if not quarterly.empty:
        available_codes.update(
            quarterly["종목코드"].dropna().unique()
        )

    names = {}

    for source in [annual, quarterly]:

        if not source.empty:

            for _, row in source.iterrows():

                names[row["종목코드"]] = row["종목명"]

    if not names:

        st.info("상세 분석할 데이터가 없습니다.")

    else:

        options = sorted(
            names.keys(),
            key=lambda x: names[x]
        )

        selected_code = st.selectbox(
            "종목 선택",
            options,
            format_func=lambda x: (
                f"{names[x]} ({x})"
            )
        )

        st.markdown(
            f"### {names[selected_code]}"
        )

        st.caption(
            f"종목코드: {selected_code}"
        )

        company_annual = annual[
            annual["종목코드"] == selected_code
        ].sort_values("연도")

        company_quarterly = quarterly[
            quarterly["종목코드"] == selected_code
        ].sort_values(["연도", "분기"])

        if not company_annual.empty:

            st.markdown("#### 📅 연간 매출 및 영업이익")

            annual_chart = company_annual[
                [
                    "연도",
                    "매출(억원)",
                    "영업이익(억원)"
                ]
            ].set_index("연도")

            st.line_chart(annual_chart)

            st.dataframe(
                company_annual,
                use_container_width=True,
                hide_index=True
            )

        if not company_quarterly.empty:

            st.markdown("#### 📆 분기별 매출 및 영업이익")

            company_quarterly = (
                company_quarterly.copy()
            )

            company_quarterly["분기명"] = (
                company_quarterly["연도"].astype(str)
                + " Q"
                + company_quarterly["분기"].astype(str)
            )

            quarter_chart = company_quarterly[
                [
                    "분기명",
                    "매출(억원)",
                    "영업이익(억원)"
                ]
            ].set_index("분기명")

            st.line_chart(quarter_chart)

            st.dataframe(
                company_quarterly,
                use_container_width=True,
                hide_index=True
            )

        if (
            company_annual.empty
            and company_quarterly.empty
        ):
            st.info("해당 종목의 재무정보가 없습니다.")


# =====================================================
# TAB 6. 데이터 관리
# =====================================================

with tab6:

    st.subheader("⚙️ 데이터 수집 및 검증")

    d1, d2, d3 = st.columns(3)

    d1.metric(
        "연간 데이터 행",
        f"{len(annual):,}"
    )

    d2.metric(
        "분기 데이터 행",
        f"{len(quarterly):,}"
    )

    d3.metric(
        "연간 API 오류",
        f"{len(errors):,}"
    )

    st.divider()

    st.markdown("#### 📋 연간 검색 실행 정보")

    if info:

        st.json(info)

    else:

        st.warning(
            "연간 실행 정보가 없습니다."
        )

    st.markdown("#### 📋 연간 API 오류")

    if not errors.empty:

        st.dataframe(
            errors,
            use_container_width=True,
            hide_index=True
        )

    else:

        st.success("연간 조회 오류가 없습니다.")

    st.markdown("#### 📋 분기 API 오류")

    if not quarterly_errors.empty:

        st.dataframe(
            quarterly_errors,
            use_container_width=True,
            hide_index=True
        )

    else:

        st.info(
            "분기 오류 파일이 없거나 조회 오류가 없습니다."
        )

    st.divider()

    st.markdown("#### 📁 데이터 파일 상태")

    for path in [
        ANNUAL_FILE,
        QUARTERLY_FILE,
        INFO_FILE,
        ERROR_FILE,
        QUARTERLY_ERROR_FILE
    ]:

        if path.exists():

            st.write(
                f"🟢 {path.name} "
                f"({path.stat().st_size:,} bytes)"
            )

        else:

            st.write(
                f"⚪ {path.name} - 미생성"
            )


# =====================================================
# 13. 하단 안내
# =====================================================

st.divider()

st.caption(
    "데이터 출처: 금융위원회 기업재무정보 및 "
    "KRX 상장종목정보"
)

st.caption(
    "연간 조건: 최근 3개 연도 매출 연속 증가 "
    "및 영업이익 연속 흑자"
)

st.caption(
    "분기 조건: 최신 분기 전년 동기 대비 매출 증가"
)

st.caption(
    "분기 성장률은 동일 분기 전년 대비(YoY) 기준입니다. "
    "전년 동기 데이터가 없으면 성장률은 표시하지 않습니다."
)

st.caption(
    "이 대시보드는 투자 참고용이며 매수 추천이 아닙니다."
)

st.caption(
    f"화면 갱신 시간: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
)
