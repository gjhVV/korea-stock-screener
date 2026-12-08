
import json
import re
from pathlib import Path
from datetime import datetime

import numpy as np
import pandas as pd
import streamlit as st


# =========================================================
# 1. 기본 설정
# =========================================================

st.set_page_config(
    page_title="국내 주식 통합 재무 분석 시스템",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded"
)

BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"

ANNUAL_FILE = RESULT_DIR / "latest.csv"
QUARTERLY_FILE = RESULT_DIR / "latest_quarterly.csv"
INFO_FILE = RESULT_DIR / "run_info.json"
ERROR_FILE = RESULT_DIR / "errors.csv"
QUARTERLY_ERROR_FILE = RESULT_DIR / "quarterly_errors.csv"

ACTIONS_URL = (
    "https://github.com/gjhVV/"
    "korea-stock-screener/actions"
)


# =========================================================
# 2. 화면 디자인
# =========================================================

st.markdown("""
<style>
.block-container {
    padding-top: 1.2rem;
    padding-bottom: 3rem;
}

div[data-testid="stMetric"] {
    background: rgba(128,128,128,0.07);
    border: 1px solid rgba(128,128,128,0.15);
    padding: 15px;
    border-radius: 12px;
}

div[data-testid="stMetricValue"] {
    font-size: 25px;
}

section[data-testid="stSidebar"] {
    min-width: 260px;
}

h1 {
    font-weight: 800;
}

.stDataFrame {
    width: 100%;
}
</style>
""", unsafe_allow_html=True)


# =========================================================
# 3. 공통 데이터 처리 함수
# =========================================================

def empty_df():
    return pd.DataFrame()


def read_csv_safe(path):

    if not path.exists():
        return empty_df()

    for encoding in ["utf-8-sig", "utf-8", "cp949"]:

        try:
            return pd.read_csv(
                path,
                encoding=encoding,
                low_memory=False
            )
        except Exception:
            continue

    return empty_df()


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
    ).replace([np.inf, -np.inf], np.nan)


def clean_code(value):

    if pd.isna(value):
        return ""

    value = str(value).strip()

    value = re.sub(r"\.0$", "", value)

    if value in ("", "nan", "None"):
        return ""

    if value.isdigit():
        return value.zfill(6)

    return value


def safe_growth(current, previous):

    if pd.isna(current) or pd.isna(previous):
        return np.nan

    if previous == 0:
        return np.nan

    return (
        current / abs(previous) - 1
    ) * 100


def format_time(value):

    if not value:
        return "-"

    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        ).strftime("%Y-%m-%d %H:%M")

    except Exception:
        return str(value)


def safe_sort(df, column, ascending=False):

    if df.empty or column not in df.columns:
        return df.copy()

    result = df.copy()
    result[column] = to_number(result[column])

    return result.sort_values(
        column,
        ascending=ascending,
        na_position="last"
    )


def load_data():

    return (
        read_csv_safe(ANNUAL_FILE),
        read_csv_safe(QUARTERLY_FILE),
        read_json_safe(INFO_FILE),
        read_csv_safe(ERROR_FILE),
        read_csv_safe(QUARTERLY_ERROR_FILE)
    )


# =========================================================
# 4. 연간 재무 데이터 정규화
# =========================================================

def normalize_annual(df):

    if df.empty:
        return empty_df()

    df = df.copy()

    required = ["종목코드"]

    if any(c not in df.columns for c in required):
        return empty_df()

    df["종목코드"] = df["종목코드"].apply(clean_code)

    df = df[df["종목코드"] != ""]

    metric_pattern = re.compile(
        r"^(\d{4})\s+(매출|영업이익)\(억원\)$"
    )

    metric_map = {}

    for col in df.columns:

        match = metric_pattern.match(str(col))

        if match:
            year = int(match.group(1))
            metric = match.group(2)

            metric_map.setdefault(year, {})[metric] = col

    records = []

    for _, row in df.iterrows():

        for year, columns in metric_map.items():

            sales_col = columns.get("매출")
            profit_col = columns.get("영업이익")

            sales = (
                row.get(sales_col)
                if sales_col else np.nan
            )

            profit = (
                row.get(profit_col)
                if profit_col else np.nan
            )

            records.append({
                "종목명": row.get("종목명", ""),
                "종목코드": row["종목코드"],
                "시장": row.get("시장", ""),
                "재무제표": row.get("재무제표", ""),
                "연도": year,
                "매출(억원)": pd.to_numeric(
                    sales, errors="coerce"
                ),
                "영업이익(억원)": pd.to_numeric(
                    profit, errors="coerce"
                )
            })

    result = pd.DataFrame(records)

    if result.empty:
        return empty_df()

    result = result.drop_duplicates(
        subset=["종목코드", "연도", "재무제표"],
        keep="last"
    )

    return result.sort_values(
        ["종목코드", "연도"]
    ).reset_index(drop=True)


# =========================================================
# 5. 연간 성장률 계산
# =========================================================

def calculate_annual_growth(df):

    if df.empty:
        return empty_df()

    df = df.copy()

    df = df.sort_values(
        ["종목코드", "연도"]
    )

    grouped = df.groupby("종목코드", sort=False)

    df["매출 증가율(%)"] = grouped[
        "매출(억원)"
    ].transform(
        lambda x: x.pct_change(fill_method=None) * 100
    )

    df["영업이익 증가율(%)"] = grouped[
        "영업이익(억원)"
    ].transform(
        lambda x: x.pct_change(fill_method=None) * 100
    )

    return df


# =========================================================
# 6. 종목별 연간 1행 요약
# =========================================================

def summarize_annual(df):

    if df.empty:
        return empty_df()

    records = []

    for code, group in df.groupby("종목코드"):

        group = group.sort_values("연도")

        latest = group.iloc[-1]

        record = {
            "종목명": latest["종목명"],
            "종목코드": code,
            "시장": latest["시장"],
            "최근 연도": int(latest["연도"]),
            "최근 매출(억원)": latest["매출(억원)"],
            "최근 영업이익(억원)": latest["영업이익(억원)"],
            "최근 매출 증가율(%)": latest["매출 증가율(%)"],
            "최근 영업이익 증가율(%)": latest["영업이익 증가율(%)"]
        }

        for _, row in group.tail(5).iterrows():

            year = int(row["연도"])

            record[f"{year} 매출"] = row["매출(억원)"]
            record[f"{year} 영업이익"] = row["영업이익(억원)"]

        valid = group.dropna(
            subset=["매출(억원)", "영업이익(억원)"]
        )

        last3 = valid.tail(3)

        record["3년 연속 매출 증가"] = (
            len(last3) == 3
            and last3["매출(억원)"].gt(0).all()
            and last3["매출(억원)"].is_monotonic_increasing
            and last3["매출(억원)"].is_unique
        )

        record["최근 3년 영업이익 흑자"] = (
            len(last3) == 3
            and last3["영업이익(억원)"].gt(0).all()
        )

        if len(last3) == 3:
            record["3년 누적 매출 증가율(%)"] = safe_growth(
                last3.iloc[-1]["매출(억원)"],
                last3.iloc[0]["매출(억원)"]
            )
        else:
            record["3년 누적 매출 증가율(%)"] = np.nan

        records.append(record)

    result = pd.DataFrame(records)

    return result.sort_values(
        "최근 매출(억원)",
        ascending=False,
        na_position="last"
    ).reset_index(drop=True)


# =========================================================
# 7. 분기 데이터 정규화
# =========================================================

def normalize_quarterly(df):

    if df.empty:
        return empty_df()

    df = df.copy()

    required = [
        "종목코드",
        "연도",
        "분기",
        "매출(억원)",
        "영업이익(억원)"
    ]

    if any(c not in df.columns for c in required):
        return empty_df()

    if "종목명" not in df.columns:
        df["종목명"] = ""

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

    df["연도"] = df["연도"].astype(int)
    df["분기"] = df["분기"].astype(int)

    df = df[
        df["분기"].between(1, 4)
        & (df["종목코드"] != "")
    ]

    df = df.sort_values(
        ["종목코드", "연도", "분기"]
    )

    df = df.drop_duplicates(
        subset=["종목코드", "연도", "분기"],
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
        how="left",
        validate="one_to_one"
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

    return df.reset_index(drop=True)


# =========================================================
# 8. 분기 종목별 최신 데이터
# =========================================================

def summarize_quarterly(df):

    if df.empty:
        return empty_df()

    latest = (
        df.sort_values(["연도", "분기"])
        .groupby("종목코드", as_index=False)
        .tail(1)
        .copy()
    )

    return latest.reset_index(drop=True)


# =========================================================
# 9. 필터 함수
# =========================================================

def apply_filter(
    df,
    search_name="",
    market="전체"
):

    if df.empty:
        return df.copy()

    result = df.copy()

    if search_name and "종목명" in result.columns:

        result = result[
            result["종목명"].astype(str).str.contains(
                search_name,
                case=False,
                regex=False,
                na=False
            )
        ]

    if market != "전체" and "시장" in result.columns:

        result = result[
            result["시장"].astype(str) == market
        ]

    return result.reset_index(drop=True)


# =========================================================
# 10. 성장 조건 분석
# =========================================================

def analyze_turnaround(annual):

    if annual.empty:
        return empty_df()

    records = []

    for code, group in annual.groupby("종목코드"):

        group = group.sort_values("연도")

        group = group.dropna(
            subset=["영업이익(억원)"]
        )

        if len(group) < 2:
            continue

        previous = group.iloc[-2]
        current = group.iloc[-1]

        if (
            previous["영업이익(억원)"] < 0
            and current["영업이익(억원)"] > 0
        ):

            records.append({
                "종목명": current["종목명"],
                "종목코드": code,
                "시장": current["시장"],
                "전년 영업이익(억원)": previous["영업이익(억원)"],
                "최근 영업이익(억원)": current["영업이익(억원)"],
                "최근 연도": current["연도"]
            })

    return pd.DataFrame(records)


def analyze_growth(annual_summary, quarterly_summary):

    if annual_summary.empty:
        return empty_df()

    result = annual_summary.copy()

    result["고성장 조건"] = (
        (result["최근 매출 증가율(%)"] > 0)
        & (result["최근 영업이익 증가율(%)"] > 0)
    )

    if not quarterly_summary.empty:

        q = quarterly_summary[
            [
                "종목코드",
                "매출 증가율(%)",
                "영업이익 증가율(%)"
            ]
        ].rename(columns={
            "매출 증가율(%)": "분기 매출 증가율(%)",
            "영업이익 증가율(%)": "분기 영업이익 증가율(%)"
        })

        result = result.merge(
            q,
            on="종목코드",
            how="left"
        )

    return result


# =========================================================
# 11. 화면 데이터 로딩
# =========================================================

st.title("📈 국내 주식 통합 재무 분석 시스템")

st.caption(
    "연간 재무 · 분기 재무 · 성장주 발굴 · 턴어라운드 · 종목 상세"
)

c1, c2 = st.columns(2)

with c1:
    st.link_button(
        "🚀 GitHub Actions 검색 실행",
        ACTIONS_URL,
        use_container_width=True
    )

with c2:
    if st.button(
        "🔄 데이터 새로고침",
        use_container_width=True
    ):
        st.rerun()


raw_annual, raw_quarterly, info, errors, quarterly_errors = load_data()

annual = calculate_annual_growth(
    normalize_annual(raw_annual)
)

quarterly = normalize_quarterly(raw_quarterly)

annual_summary = summarize_annual(annual)

quarterly_summary = summarize_quarterly(quarterly)

turnaround = analyze_turnaround(annual)

growth = analyze_growth(
    annual_summary,
    quarterly_summary
)


# =========================================================
# 12. 사이드바
# =========================================================

st.sidebar.header("🔎 검색 및 필터")

search_name = st.sidebar.text_input(
    "종목명",
    placeholder="기업명 검색"
)

market = st.sidebar.selectbox(
    "시장",
    ["전체", "KOSPI", "KOSDAQ"]
)

st.sidebar.caption(
    "모든 분석 화면에 공통 적용됩니다."
)


# =========================================================
# 13. 데이터 수집 현황
# =========================================================

with st.expander("📡 데이터 수집 현황", expanded=False):

    a, b, c, d = st.columns(4)

    a.metric(
        "연간 종목 수",
        f"{annual['종목코드'].nunique():,}"
        if not annual.empty else "0"
    )

    b.metric(
        "연간 원본 행",
        f"{len(raw_annual):,}"
    )

    c.metric(
        "분기 종목 수",
        f"{quarterly['종목코드'].nunique():,}"
        if not quarterly.empty else "0"
    )

    d.metric(
        "API 오류",
        f"{len(errors) + len(quarterly_errors):,}"
    )

    st.write(
        "최근 수집 상태:",
        info.get("status", "정보 없음")
    )

    st.write(
        "수집 완료 시간:",
        format_time(info.get("completed_at"))
    )


# =========================================================
# 14. KPI
# =========================================================

st.divider()

st.subheader("📊 시장 성장성 현황")

filtered_annual = apply_filter(
    annual_summary,
    search_name,
    market
)

filtered_quarterly = apply_filter(
    quarterly_summary,
    search_name,
    market
)

filtered_turnaround = apply_filter(
    turnaround,
    search_name,
    market
)

filtered_growth = apply_filter(
    growth,
    search_name,
    market
)

k1, k2, k3, k4 = st.columns(4)

k1.metric(
    "연간 분석 종목",
    f"{len(filtered_annual):,}개"
)

k2.metric(
    "분기 분석 종목",
    f"{len(filtered_quarterly):,}개"
)

k3.metric(
    "턴어라운드",
    f"{len(filtered_turnaround):,}개"
)

k4.metric(
    "매출·영업이익 동시 성장",
    f"{int(filtered_growth['고성장 조건'].sum()):,}개"
    if not filtered_growth.empty else "0개"
)


# =========================================================
# 15. 탭 구성
# =========================================================

tabs = st.tabs([
    "📅 연간 분석",
    "📆 분기 분석",
    "🚀 성장주 발굴",
    "🔄 턴어라운드",
    "🏆 TOP 20",
    "🔍 종목 상세",
    "⚙️ 데이터 관리"
])


# =========================================================
# TAB 1. 연간 분석
# =========================================================

with tabs[0]:

    st.subheader("📅 종목별 연간 재무 분석")

    st.caption(
        "종목별 1행으로 표시합니다. "
        "연도별 상세 데이터는 아래에서 별도로 확인할 수 있습니다."
    )

    if filtered_annual.empty:

        st.warning("연간 재무 데이터가 없습니다.")

    else:

        sort_column = st.selectbox(
            "정렬 기준",
            [
                "최근 매출(억원)",
                "최근 영업이익(억원)",
                "최근 매출 증가율(%)",
                "최근 영업이익 증가율(%)",
                "3년 누적 매출 증가율(%)"
            ],
            key="annual_sort"
        )

        view = safe_sort(
            filtered_annual,
            sort_column
        )

        st.metric(
            "조회 종목 수",
            f"{view['종목코드'].nunique():,}개"
        )

        st.dataframe(
            view,
            use_container_width=True,
            hide_index=True,
            height=550
        )

        st.download_button(
            "📥 종목별 연간 요약 다운로드",
            view.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            "연간_종목별_요약.csv",
            "text/csv"
        )

        st.divider()

        st.subheader("연도별 원본 재무 데이터")

        detail = annual[
            annual["종목코드"].isin(
                view["종목코드"]
            )
        ].copy()

        st.dataframe(
            detail,
            use_container_width=True,
            hide_index=True,
            height=450
        )

        st.download_button(
            "📥 연간 전체 데이터 다운로드",
            detail.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            "연간_전체_재무정보.csv",
            "text/csv"
        )


# =========================================================
# TAB 2. 분기 분석
# =========================================================

with tabs[1]:

    st.subheader("📆 분기별 재무 분석")

    if filtered_quarterly.empty:

        st.warning(
            "분기 데이터가 없거나 검색 결과가 없습니다."
        )

    else:

        years = sorted(
            filtered_quarterly["연도"].unique(),
            reverse=True
        )

        selected_year = st.selectbox(
            "사업연도",
            ["전체"] + [str(y) for y in years]
        )

        view = filtered_quarterly.copy()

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
            f"{(view['매출 증가율(%)'] > 0).sum():,}건"
        )

        q3.metric(
            "영업이익 흑자",
            f"{(view['영업이익(억원)'] > 0).sum():,}건"
        )

        st.dataframe(
            view.sort_values(
                ["연도", "분기"],
                ascending=False
            ),
            use_container_width=True,
            hide_index=True,
            height=500
        )

        st.download_button(
            "📥 분기 재무 다운로드",
            view.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            "분기_재무정보.csv",
            "text/csv"
        )


# =========================================================
# TAB 3. 성장주 발굴
# =========================================================

with tabs[2]:

    st.subheader("🚀 성장 기업 발굴")

    st.caption(
        "최근 3개 관측 연도의 매출이 연속 증가하고 "
        "3개 연도 모두 영업이익 흑자인 기업을 표시합니다."
    )

    candidates = filtered_annual[
        filtered_annual["3년 연속 매출 증가"]
        & filtered_annual["최근 3년 영업이익 흑자"]
    ].copy() if not filtered_annual.empty else empty_df()

    if candidates.empty:

        st.info(
            "현재 조건을 충족하는 기업이 없습니다."
        )

    else:

        candidates = safe_sort(
            candidates,
            "3년 누적 매출 증가율(%)"
        )

        st.metric(
            "성장 조건 충족 기업",
            f"{len(candidates):,}개"
        )

        st.dataframe(
            candidates,
            use_container_width=True,
            hide_index=True
        )

        st.download_button(
            "📥 성장주 다운로드",
            candidates.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            "성장주.csv",
            "text/csv"
        )

    st.divider()

    st.subheader("매출·영업이익 동시 성장")

    high_growth = filtered_growth[
        filtered_growth["고성장 조건"]
    ].copy() if not filtered_growth.empty else empty_df()

    if high_growth.empty:

        st.info("동시 성장 기업이 없습니다.")

    else:

        high_growth = safe_sort(
            high_growth,
            "최근 영업이익 증가율(%)"
        )

        st.dataframe(
            high_growth,
            use_container_width=True,
            hide_index=True
        )


# =========================================================
# TAB 4. 턴어라운드
# =========================================================

with tabs[3]:

    st.subheader("🔄 흑자 전환 기업")

    st.caption(
        "가장 최근 관측 연도 영업이익이 전년도 적자에서 "
        "흑자로 전환된 기업입니다."
    )

    if filtered_turnaround.empty:

        st.info("흑자 전환 기업이 없습니다.")

    else:

        st.dataframe(
            filtered_turnaround,
            use_container_width=True,
            hide_index=True
        )

        st.download_button(
            "📥 턴어라운드 다운로드",
            filtered_turnaround.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            "턴어라운드.csv",
            "text/csv"
        )


# =========================================================
# TAB 5. TOP 20
# =========================================================

with tabs[4]:

    st.subheader("🏆 성장률 TOP 20")

    mode = st.selectbox(
        "분석 기준",
        [
            "연간 매출 증가율",
            "3년 누적 매출 증가율",
            "연간 영업이익 증가율",
            "분기 매출 증가율",
            "분기 영업이익 증가율"
        ]
    )

    source = empty_df()
    column = None

    if mode == "연간 매출 증가율":

        source = filtered_annual.copy()
        column = "최근 매출 증가율(%)"

    elif mode == "3년 누적 매출 증가율":

        source = filtered_annual.copy()
        column = "3년 누적 매출 증가율(%)"

    elif mode == "연간 영업이익 증가율":

        source = filtered_annual.copy()
        column = "최근 영업이익 증가율(%)"

    elif mode == "분기 매출 증가율":

        source = filtered_quarterly.copy()
        column = "매출 증가율(%)"

    elif mode == "분기 영업이익 증가율":

        source = filtered_quarterly.copy()
        column = "영업이익 증가율(%)"

    if not source.empty and column in source.columns:

        source = safe_sort(source, column).dropna(
            subset=[column]
        ).head(20)

        if not source.empty:

            chart = source[
                ["종목명", column]
            ].copy()

            chart = chart.set_index("종목명")

            st.bar_chart(
                chart.sort_values(
                    column,
                    ascending=True
                ),
                horizontal=True
            )

            st.dataframe(
                source,
                use_container_width=True,
                hide_index=True
            )

            st.download_button(
                "📥 TOP 20 다운로드",
                source.to_csv(
                    index=False,
                    encoding="utf-8-sig"
                ),
                "성장률_TOP20.csv",
                "text/csv"
            )

    else:

        st.info("해당 기준의 데이터가 없습니다.")


# =========================================================
# TAB 6. 종목 상세
# =========================================================

with tabs[5]:

    st.subheader("🔍 종목별 재무 상세 분석")

    names = {}

    for source in [annual, quarterly]:

        if not source.empty:

            for _, row in source.iterrows():

                names[row["종목코드"]] = row["종목명"]

    if not names:

        st.info("상세 분석 데이터가 없습니다.")

    else:

        codes = sorted(
            names.keys(),
            key=lambda x: names[x]
        )

        selected_code = st.selectbox(
            "종목 선택",
            codes,
            format_func=lambda x: (
                f"{names[x]} ({x})"
            )
        )

        company_annual = annual[
            annual["종목코드"] == selected_code
        ].sort_values("연도")

        company_quarterly = quarterly[
            quarterly["종목코드"] == selected_code
        ].sort_values(["연도", "분기"])

        st.markdown(
            f"### {names[selected_code]}"
        )

        st.caption(
            f"종목코드: {selected_code}"
        )

        if not company_annual.empty:

            st.markdown("#### 📅 연간 매출 및 영업이익")

            chart = company_annual[
                [
                    "연도",
                    "매출(억원)",
                    "영업이익(억원)"
                ]
            ].copy()

            chart = chart.set_index("연도")

            st.line_chart(chart)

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

            chart = company_quarterly[
                [
                    "분기명",
                    "매출(억원)",
                    "영업이익(억원)"
                ]
            ].set_index("분기명")

            st.line_chart(chart)

            st.dataframe(
                company_quarterly,
                use_container_width=True,
                hide_index=True
            )

        if company_annual.empty and company_quarterly.empty:

            st.info("해당 종목의 재무 데이터가 없습니다.")


# =========================================================
# TAB 7. 데이터 관리
# =========================================================

with tabs[6]:

    st.subheader("⚙️ 데이터 관리 및 검증")

    d1, d2, d3, d4 = st.columns(4)

    d1.metric("연간 원본 행", f"{len(raw_annual):,}")

    d2.metric("연간 정규화 행", f"{len(annual):,}")

    d3.metric("분기 데이터 행", f"{len(quarterly):,}")

    d4.metric(
        "연간 중복 종목 수",
        f"{annual['종목코드'].duplicated().sum():,}"
        if not annual.empty else "0"
    )

    st.divider()

    st.markdown("#### 📋 실행 정보")

    if info:
        st.json(info)
    else:
        st.info("실행 정보가 없습니다.")

    st.markdown("#### 📋 연간 API 오류")

    if not errors.empty:

        st.dataframe(
            errors,
            use_container_width=True,
            hide_index=True
        )

    else:

        st.success("연간 API 오류가 없습니다.")

    st.markdown("#### 📋 분기 API 오류")

    if not quarterly_errors.empty:

        st.dataframe(
            quarterly_errors,
            use_container_width=True,
            hide_index=True
        )

    else:

        st.info("분기 오류 데이터가 없습니다.")

    st.divider()

    st.markdown("#### 📁 파일 상태")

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


# =========================================================
# 16. 하단 안내
# =========================================================

st.divider()

st.caption(
    "데이터 출처: 기존 수집 프로그램에서 생성한 CSV 파일"
)

st.caption(
    "연간 성장 조건: 최근 3개 관측 연도 매출 증가 및 영업이익 흑자"
)

st.caption(
    "분기 성장률: 전년 동기 대비(YoY)"
)

st.caption(
    "본 대시보드는 투자 참고용이며 매수 추천이 아닙니다."
)

st.caption(
    f"화면 갱신 시간: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
)
