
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

section[data-testid="stSidebar"] {
    min-width: 260px;
}

</style>
""", unsafe_allow_html=True)


# =====================================================
# 3. 공통 함수
# =====================================================

def read_csv_safe(path):
    """CSV 파일 안전하게 읽기"""

    if not path.exists():
        return pd.DataFrame()

    for encoding in ["utf-8-sig", "utf-8", "cp949"]:

        try:
            return pd.read_csv(
                path,
                encoding=encoding
            )

        except Exception:
            continue

    return pd.DataFrame()


def read_json_safe(path):

    if not path.exists():
        return {}

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        return data if isinstance(data, dict) else {}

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

    if value.lower() in ("nan", "none", ""):
        return ""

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


def safe_growth(current, previous):

    if pd.isna(current) or pd.isna(previous):
        return np.nan

    if previous == 0:
        return np.nan

    return (
        current / abs(previous) - 1
    ) * 100


def empty_with_columns(columns):

    return pd.DataFrame(columns=columns)


def ensure_columns(df, columns):

    df = df.copy()

    for col in columns:

        if col not in df.columns:
            df[col] = np.nan

    return df


def safe_unique_count(df, column):

    if df.empty or column not in df.columns:
        return 0

    return df[column].nunique()


def download_csv(df):

    return df.to_csv(
        index=False,
        encoding="utf-8-sig"
    )


def load_data():

    return (
        read_csv_safe(ANNUAL_FILE),
        read_csv_safe(QUARTERLY_FILE),
        read_json_safe(INFO_FILE),
        read_csv_safe(ERROR_FILE),
        read_csv_safe(QUARTERLY_ERROR_FILE)
    )


# =====================================================
# 4. 연간 데이터 정규화
# =====================================================

def normalize_annual(df):

    columns = [
        "종목명",
        "종목코드",
        "시장",
        "재무제표",
        "연도",
        "매출(억원)",
        "영업이익(억원)",
        "매출 증가율(%)",
        "영업이익 증가율(%)"
    ]

    if df.empty:
        return empty_with_columns(columns)

    df = df.copy()

    if "종목코드" not in df.columns:
        return empty_with_columns(columns)

    if "종목명" not in df.columns:
        df["종목명"] = df["종목코드"]

    if "시장" not in df.columns:
        df["시장"] = ""

    if "재무제표" not in df.columns:
        df["재무제표"] = ""

    df["종목코드"] = df["종목코드"].apply(clean_code)

    df = df[df["종목코드"] != ""].copy()

    metric_columns = [
        c for c in df.columns
        if re.match(
            r"^\d{4} (매출|영업이익)\(억원\)$",
            str(c)
        )
    ]

    years = sorted({
        int(re.match(r"^(\d{4})", c).group(1))
        for c in metric_columns
    })

    records = []

    # 기존 가로형 데이터
    if years:

        for _, row in df.iterrows():

            for year in years:

                sales_col = f"{year} 매출(억원)"
                profit_col = f"{year} 영업이익(억원)"

                records.append({
                    "종목명": row.get("종목명", ""),
                    "종목코드": row["종목코드"],
                    "시장": row.get("시장", ""),
                    "재무제표": row.get("재무제표", ""),
                    "연도": year,
                    "매출(억원)": pd.to_numeric(
                        row.get(sales_col, np.nan),
                        errors="coerce"
                    ),
                    "영업이익(억원)": pd.to_numeric(
                        row.get(profit_col, np.nan),
                        errors="coerce"
                    )
                })

        result = pd.DataFrame(records)

    # 이미 세로형인 데이터
    elif "연도" in df.columns:

        required = [
            "매출(억원)",
            "영업이익(억원)"
        ]

        if not all(c in df.columns for c in required):
            return empty_with_columns(columns)

        result = df[
            [
                "종목명",
                "종목코드",
                "시장",
                "재무제표",
                "연도",
                "매출(억원)",
                "영업이익(억원)"
            ]
        ].copy()

    else:

        return empty_with_columns(columns)

    if result.empty:
        return empty_with_columns(columns)

    result["종목코드"] = result["종목코드"].apply(clean_code)

    result["연도"] = pd.to_numeric(
        result["연도"],
        errors="coerce"
    )

    result["매출(억원)"] = to_number(
        result["매출(억원)"]
    )

    result["영업이익(억원)"] = to_number(
        result["영업이익(억원)"]
    )

    result = result.dropna(
        subset=["연도"]
    )

    result["연도"] = result["연도"].astype(int)

    result = result.sort_values(
        ["종목코드", "연도"]
    )

    result = result.drop_duplicates(
        ["종목코드", "연도"],
        keep="last"
    )

    result["매출 증가율(%)"] = (
        result.groupby("종목코드")["매출(억원)"]
        .pct_change(fill_method=None) * 100
    )

    result["영업이익 증가율(%)"] = (
        result.groupby("종목코드")["영업이익(억원)"]
        .pct_change(fill_method=None) * 100
    )

    return result.reset_index(drop=True)


# =====================================================
# 5. 분기 데이터 정규화
# =====================================================

def normalize_quarterly(df):

    columns = [
        "종목명",
        "종목코드",
        "시장",
        "연도",
        "분기",
        "매출(억원)",
        "영업이익(억원)",
        "전년 동기 매출(억원)",
        "전년 동기 영업이익(억원)",
        "매출 증가율(%)",
        "영업이익 증가율(%)",
        "기간"
    ]

    if df.empty:
        return empty_with_columns(columns)

    df = df.copy()

    required = [
        "종목코드",
        "연도",
        "분기",
        "매출(억원)",
        "영업이익(억원)"
    ]

    if not all(c in df.columns for c in required):
        return empty_with_columns(columns)

    if "종목명" not in df.columns:
        df["종목명"] = df["종목코드"]

    if "시장" not in df.columns:
        df["시장"] = ""

    df["종목코드"] = df["종목코드"].apply(clean_code)

    for col in [
        "연도",
        "분기",
        "매출(억원)",
        "영업이익(억원)"
    ]:

        df[col] = to_number(df[col])

    df = df.dropna(
        subset=[
            "연도",
            "분기",
            "매출(억원)",
            "영업이익(억원)"
        ]
    )

    df = df[df["종목코드"] != ""].copy()

    if df.empty:
        return empty_with_columns(columns)

    df["연도"] = df["연도"].astype(int)
    df["분기"] = df["분기"].astype(int)

    df = df[df["분기"].between(1, 4)]

    df = df.sort_values(
        ["종목코드", "연도", "분기"]
    )

    df = df.drop_duplicates(
        ["종목코드", "연도", "분기"],
        keep="last"
    )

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

    df["매출 증가율(%)"] = [
        safe_growth(a, b)
        for a, b in zip(
            df["매출(억원)"],
            df["전년 동기 매출(억원)"]
        )
    ]

    df["영업이익 증가율(%)"] = [
        safe_growth(a, b)
        for a, b in zip(
            df["영업이익(억원)"],
            df["전년 동기 영업이익(억원)"]
        )
    ]

    df["기간"] = (
        df["연도"].astype(str)
        + "년 "
        + df["분기"].astype(str)
        + "분기"
    )

    return ensure_columns(
        df,
        columns
    ).reset_index(drop=True)


# =====================================================
# 6. 연간 성장 분석
# =====================================================

def analyze_annual(annual):

    if annual.empty:
        return pd.DataFrame()

    records = []

    for code, group in annual.groupby("종목코드"):

        group = group.sort_values("연도")

        # 결산 연도가 연속된 최근 3개 연도인지 확인
        valid = group.dropna(
            subset=["매출(억원)", "영업이익(억원)"]
        )

        if len(valid) < 3:
            continue

        last = valid.tail(3)

        if (
            last["연도"].iloc[1] - last["연도"].iloc[0] != 1
            or last["연도"].iloc[2] - last["연도"].iloc[1] != 1
        ):
            continue

        sales = last["매출(억원)"].tolist()
        profits = last["영업이익(억원)"].tolist()

        if not all(x > 0 for x in sales):
            continue

        if not (sales[0] < sales[1] < sales[2]):
            continue

        if not all(x > 0 for x in profits):
            continue

        recent = last.iloc[-1]

        records.append({
            "종목명": recent["종목명"],
            "종목코드": code,
            "시장": recent["시장"],
            "재무제표": recent["재무제표"],
            "최근 연도": int(recent["연도"]),
            "최근 매출(억원)": sales[-1],
            "최근 영업이익(억원)": profits[-1],
            "최근 매출 증가율(%)": safe_growth(
                sales[-1], sales[-2]
            ),
            "3년 누적 매출 증가율(%)": safe_growth(
                sales[-1], sales[0]
            )
        })

    return pd.DataFrame(records)


# =====================================================
# 7. 분기 성장 분석
# =====================================================

def analyze_quarterly(quarterly):

    if quarterly.empty:
        return pd.DataFrame()

    records = []

    for code, group in quarterly.groupby("종목코드"):

        group = group.sort_values(
            ["연도", "분기"]
        )

        valid = group.dropna(
            subset=["매출 증가율(%)"]
        )

        if valid.empty:
            continue

        recent = valid.iloc[-1]

        if recent["매출 증가율(%)"] <= 0:
            continue

        if recent["매출(억원)"] <= 0:
            continue

        records.append({
            "종목명": recent["종목명"],
            "종목코드": code,
            "시장": recent["시장"],
            "최근 분기": recent["기간"],
            "매출(억원)": recent["매출(억원)"],
            "영업이익(억원)": recent["영업이익(억원)"],
            "매출 증가율(%)": recent["매출 증가율(%)"],
            "영업이익 증가율(%)": recent["영업이익 증가율(%)"]
        })

    return pd.DataFrame(records)


# =====================================================
# 8. 공통 필터
# =====================================================

def apply_filter(df, search_name, selected_market):

    if df.empty:
        return df.copy()

    result = df.copy()

    if search_name and "종목명" in result.columns:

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

    if selected_market != "전체" and "시장" in result.columns:

        result = result[
            result["시장"].astype(str) == selected_market
        ]

    return result.reset_index(drop=True)


# =====================================================
# 9. 데이터 읽기 및 분석
# =====================================================

st.title("📈 국내 주식 통합 재무 대시보드")

st.caption(
    "연간 재무정보 · 분기 재무정보 · 성장성 분석 · 종목 비교"
)

top1, top2 = st.columns(2)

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
        st.cache_data.clear()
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
# 10. 사이드바
# =====================================================

st.sidebar.header("🔎 검색 조건")

search_name = st.sidebar.text_input(
    "종목명 검색",
    placeholder="기업명 입력"
)

selected_market = st.sidebar.selectbox(
    "시장",
    ["전체", "KOSPI", "KOSDAQ"]
)


# =====================================================
# 11. 수집 현황
# =====================================================

with st.expander("📡 데이터 수집 현황"):

    c1, c2, c3 = st.columns(3)

    c1.metric(
        "연간 데이터 종목",
        f"{safe_unique_count(raw_annual, '종목코드'):,}개"
    )

    c2.metric(
        "분기 데이터 종목",
        f"{safe_unique_count(raw_quarterly, '종목코드'):,}개"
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

    if raw_quarterly.empty:
        st.warning("분기 CSV가 없거나 데이터가 비어 있습니다.")

    elif quarterly.empty:
        st.error(
            "분기 CSV는 존재하지만 필수 컬럼을 확인할 수 없습니다."
        )
        st.write("실제 분기 CSV 컬럼:", raw_quarterly.columns.tolist())


# =====================================================
# 12. 통합 KPI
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

k1.metric("연간 성장 조건 충족", f"{len(annual_codes):,}개")
k2.metric("분기 성장 조건 충족", f"{len(quarterly_codes):,}개")
k3.metric("연간·분기 동시 충족", f"{len(both_codes):,}개")
k4.metric(
    "분기 데이터 수집 종목",
    f"{safe_unique_count(quarterly, '종목코드'):,}개"
)


# =====================================================
# 13. 탭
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

        st.warning("연간 재무 데이터가 없습니다.")

    else:

        view = apply_filter(
            annual,
            search_name,
            selected_market
        )

        if view.empty:

            st.info("검색 결과가 없습니다.")

        else:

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

            st.metric("연간 재무 데이터", f"{len(view):,}건")

            st.dataframe(
                view,
                use_container_width=True,
                hide_index=True,
                height=500
            )

            st.download_button(
                "📥 연간 데이터 CSV 다운로드",
                download_csv(view),
                "연간_재무정보.csv",
                "text/csv"
            )

        st.divider()

        st.subheader("연간 성장 조건 충족 종목")

        matches = apply_filter(
            annual_matches,
            search_name,
            selected_market
        )

        if matches.empty:

            st.info("현재 조건에 맞는 종목이 없습니다.")

        else:

            matches = matches.sort_values(
                "3년 누적 매출 증가율(%)",
                ascending=False
            )

            st.dataframe(
                matches,
                use_container_width=True,
                hide_index=True
            )


# =====================================================
# TAB 2. 분기 분석
# =====================================================

with tab2:

    st.subheader("📆 분기 재무 실적")

    if quarterly.empty:

        st.warning(
            "분기 재무 데이터가 없거나 정규화할 수 없습니다."
        )

    else:

        view = apply_filter(
            quarterly,
            search_name,
            selected_market
        )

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

            q1.metric("분기 데이터", f"{len(view):,}건")

            q2.metric(
                "매출 증가 기업",
                f"{(view['매출 증가율(%)'] > 0).sum():,}건"
            )

            q3.metric(
                "영업이익 흑자",
                f"{(view['영업이익(억원)'] > 0).sum():,}건"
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
                download_csv(view),
                "분기_재무정보.csv",
                "text/csv"
            )


# =====================================================
# TAB 3. 통합 검색
# =====================================================

with tab3:

    st.subheader("🔗 연간·분기 동시 성장 기업")

    if not both_codes:

        st.info(
            "두 조건을 동시에 충족하는 종목이 없습니다."
        )

    else:

        both = annual_matches[
            annual_matches["종목코드"].isin(both_codes)
        ].copy()

        latest = (
            quarterly[
                quarterly["종목코드"].isin(both_codes)
            ]
            .sort_values(["연도", "분기"])
            .groupby("종목코드")
            .tail(1)
        )

        merged = both.merge(
            latest[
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

        merged = apply_filter(
            merged,
            search_name,
            selected_market
        )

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
            hide_index=True
        )

        st.download_button(
            "📥 통합 성장 기업 CSV 다운로드",
            download_csv(merged),
            "연간_분기_통합성장기업.csv",
            "text/csv"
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

    if mode == "연간 매출 증가율":

        top_source = annual_matches.copy()
        top_column = "최근 매출 증가율(%)"

    elif mode == "연간 누적 매출 증가율":

        top_source = annual_matches.copy()
        top_column = "3년 누적 매출 증가율(%)"

    elif mode == "분기 매출 증가율":

        top_source = quarterly_matches.copy()
        top_column = "매출 증가율(%)"

    else:

        top_source = quarterly.copy()
        top_column = "영업이익 증가율(%)"

    top_source = apply_filter(
        top_source,
        search_name,
        selected_market
    )

    if (
        top_source.empty
        or top_column not in top_source.columns
    ):

        st.info("해당 기준에 사용할 데이터가 없습니다.")

    else:

        top_source = top_source.copy()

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

    names = {}

    for source in [annual, quarterly]:

        if (
            not source.empty
            and "종목코드" in source.columns
            and "종목명" in source.columns
        ):

            for _, row in source.iterrows():

                code = row["종목코드"]

                if code:
                    names[code] = row["종목명"]

    if not names:

        st.info("상세 분석할 데이터가 없습니다.")

    else:

        options = sorted(
            names.keys(),
            key=lambda x: str(names[x])
        )

        selected_code = st.selectbox(
            "종목 선택",
            options,
            format_func=lambda x: f"{names[x]} ({x})"
        )

        st.markdown(f"### {names[selected_code]}")

        st.caption(f"종목코드: {selected_code}")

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

            company_quarterly = company_quarterly.copy()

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

        if company_annual.empty and company_quarterly.empty:

            st.info("해당 종목의 재무정보가 없습니다.")


# =====================================================
# TAB 6. 데이터 관리
# =====================================================

with tab6:

    st.subheader("⚙️ 데이터 수집 및 검증")

    d1, d2, d3 = st.columns(3)

    d1.metric("연간 데이터 행", f"{len(annual):,}")
    d2.metric("분기 데이터 행", f"{len(quarterly):,}")
    d3.metric("연간 API 오류", f"{len(errors):,}")

    st.divider()

    st.markdown("#### 📋 연간 검색 실행 정보")

    if info:
        st.json(info)
    else:
        st.warning("연간 실행 정보가 없습니다.")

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

        st.info("분기 오류가 없습니다.")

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

            st.write(f"⚪ {path.name} - 미생성")

    st.divider()

    st.markdown("#### 🔎 CSV 컬럼 검증")

    for title, raw in [
        ("연간 CSV", raw_annual),
        ("분기 CSV", raw_quarterly)
    ]:

        with st.expander(title):

            if raw.empty:
                st.warning("데이터가 없습니다.")
            else:
                st.write("행 수:", len(raw))
                st.write("컬럼:", raw.columns.tolist())
                st.dataframe(raw.head(5))


# =====================================================
# 14. 하단 안내
# =====================================================

st.divider()

st.caption(
    "데이터 출처: 금융위원회 기업재무정보 및 KRX 상장종목정보"
)

st.caption(
    "연간 조건: 최근 3개 연속 연도 매출 증가 및 영업이익 흑자"
)

st.caption(
    "분기 조건: 최신 분기 전년 동기 대비 매출 증가"
)

st.caption(
    "전년 동기 데이터가 없으면 성장률은 계산하지 않습니다."
)

st.caption(
    "본 대시보드는 투자 참고용이며 매수 추천이 아닙니다."
)

st.caption(
    f"화면 갱신 시간: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
)
