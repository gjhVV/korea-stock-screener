
import streamlit as st
import requests
import pandas as pd
import time
import os
from datetime import date, timedelta

st.set_page_config(
    page_title="국내 주식 재무 스크리너",
    page_icon="📈",
    layout="wide"
)

FIN_URL = (
    "https://apis.data.go.kr/1160100/service/"
    "GetFinaStatInfoService_V2"
)
KRX_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetKrxListedInfoService_V2"
)

st.title("📈 국내 주식 재무 스크리너")
st.caption("금융위원회 기업재무정보 + KRX 상장종목정보")

# 인증키는 Streamlit Secrets 또는 환경변수에서 읽음
def get_key(name):
    try:
        value = st.secrets.get(name, "")
        if value:
            return value
    except Exception:
        pass
    return os.getenv(name, "")

FIN_KEY = get_key("FIN_API_KEY")
KRX_KEY = get_key("KRX_API_KEY")


def parse_items(data):
    """공공데이터포털 JSON 응답에서 item 추출"""
    response = data.get("response", data)
    body = response.get("body", {})
    items = body.get("items", {})
    result = items.get("item", []) if isinstance(items, dict) else []

    if isinstance(result, dict):
        return [result]
    if isinstance(result, list):
        return result
    return []


def api_get(url, key, params):
    params = {
        **params,
        "serviceKey": key,
        "resultType": "json"
    }

    for attempt in range(3):
        try:
            r = requests.get(
                url,
                params=params,
                timeout=25
            )
            r.raise_for_status()
            data = r.json()

            header = data.get("response", {}).get("header", {})
            code = str(header.get("resultCode", "00"))

            if code not in ("00", "0"):
                raise RuntimeError(
                    header.get("resultMsg", "API 오류")
                )

            return data

        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5)

    return {}


def number(value):
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


@st.cache_data(ttl=86400)
def get_krx_stocks(api_key):
    """최근 기준일의 상장종목 목록 조회"""
    today = date.today()
    stocks = []

    # 휴일 및 데이터 갱신 지연 대비 최근 14일 확인
    for offset in range(14):
        bas_dt = (today - timedelta(days=offset)).strftime("%Y%m%d")
        found = []
        page = 1

        while True:
            data = api_get(
                f"{KRX_URL}/getItemInfo_V2",
                api_key,
                {
                    "basDt": bas_dt,
                    "numOfRows": 1000,
                    "pageNo": page
                }
            )

            rows = parse_items(data)
            if not rows:
                break

            found.extend(rows)

            total = int(
                data.get("response", {})
                    .get("body", {})
                    .get("totalCount", 0) or 0
            )

            if not total or page * 1000 >= total:
                break

            page += 1

        if found:
            stocks = found
            break

    if not stocks:
        raise RuntimeError(
            "KRX 종목정보가 없습니다. API 승인 및 기준일자를 확인하세요."
        )

    df = pd.DataFrame(stocks)

    required = ["srtnCd", "itmsNm", "mrktCtg", "crno"]
    missing = [x for x in required if x not in df.columns]

    if missing:
        raise RuntimeError(
            "KRX 응답 필드 누락: " + ", ".join(missing)
        )

    df = df.dropna(subset=["crno", "srtnCd"])
    df["srtnCd"] = df["srtnCd"].astype(str).str.zfill(6)
    df["crno"] = df["crno"].astype(str).str.replace(
        r"\.0$", "", regex=True
    )

    df = df.drop_duplicates("srtnCd")

    # ETF 등 일반 기업이 아닌 상품 제외는
    # KRX 종목 유형 정보 확인 후 추가할 수 있음
    return df


@st.cache_data(ttl=86400)
def get_financial(api_key, crno, year):
    """기업의 특정 사업연도 요약재무제표 조회"""

    data = api_get(
        f"{FIN_URL}/getSummFinaStat_V2",
        api_key,
        {
            "crno": str(crno),
            "bizYear": str(year),
            "numOfRows": 100,
            "pageNo": 1
        }
    )

    rows = parse_items(data)

    if not rows:
        return None

    # 연결재무제표 우선
    consolidated = [
        x for x in rows
        if "Consolidated" in str(x.get("fnclDcd", ""))
    ]

    separate = [
        x for x in rows
        if "Separate" in str(x.get("fnclDcd", ""))
    ]

    selected = (
        consolidated[0] if consolidated
        else separate[0] if separate
        else rows[0]
    )

    sales = number(selected.get("enpSaleAmt"))
    profit = number(selected.get("enpBzopPft"))

    if sales is None or profit is None:
        return None

    return {
        "매출액": sales,
        "영업이익": profit,
        "재무제표": selected.get("fnclDcdNm", "")
    }


def scan_stocks(stocks, years, progress_bar, status):
    results = []
    total = len(stocks)
    errors = 0

    for index, (_, stock) in enumerate(stocks.iterrows()):
        crno = stock["crno"]
        financials = {}

        try:
            for year in years:
                financials[year] = get_financial(
                    FIN_KEY, crno, year
                )
                time.sleep(0.05)

            # 3개 연도 모두 재무정보가 있어야 함
            if any(financials[y] is None for y in years):
                continue

            sales = [
                financials[y]["매출액"] for y in years
            ]
            profits = [
                financials[y]["영업이익"] for y in years
            ]

            # 매출 3년 연속 증가
            if not (sales[0] < sales[1] < sales[2]):
                continue

            # 영업이익 3년 연속 흑자
            if not all(x > 0 for x in profits):
                continue

            growth1 = (sales[1] / sales[0] - 1) * 100
            growth2 = (sales[2] / sales[1] - 1) * 100
            total_growth = (sales[2] / sales[0] - 1) * 100

            results.append({
                "종목명": stock["itmsNm"],
                "종목코드": stock["srtnCd"],
                "시장": stock["mrktCtg"],
                f"{years[0]} 매출(억원)": sales[0] / 1e8,
                f"{years[1]} 매출(억원)": sales[1] / 1e8,
                f"{years[2]} 매출(억원)": sales[2] / 1e8,
                f"{years[0]} 영업이익(억원)": profits[0] / 1e8,
                f"{years[1]} 영업이익(억원)": profits[1] / 1e8,
                f"{years[2]} 영업이익(억원)": profits[2] / 1e8,
                "전년대비 매출증가율(%)": growth2,
                "3년 누적 매출증가율(%)": total_growth,
                "재무제표 기준": financials[years[2]]["재무제표"]
            })

        except Exception:
            errors += 1

        progress_bar.progress(
            (index + 1) / total
        )
        status.text(
            f"검색 중: {index + 1:,}/{total:,}개 "
            f"· 조건 충족 {len(results):,}개 · 오류 {errors:,}개"
        )

    return pd.DataFrame(results), errors


# API 키 확인
if not FIN_KEY or not KRX_KEY:
    st.error(
        "API 인증키가 설정되지 않았습니다. "
        "Streamlit Secrets에 FIN_API_KEY와 KRX_API_KEY를 등록하세요."
    )
    st.stop()


# 검색 설정
with st.sidebar:
    st.header("검색 설정")

    end_year = st.selectbox(
        "마지막 사업연도",
        [2025, 2024, 2023, 2022],
        index=0
    )

    market = st.selectbox(
        "시장 구분",
        ["전체", "KOSPI", "KOSDAQ"]
    )

    growth_min = st.number_input(
        "최소 최근 매출 증가율(%)",
        min_value=0.0,
        value=0.0,
        step=1.0
    )

    test_mode = st.checkbox(
        "테스트 검색 (앞 20개 종목만)",
        value=False
    )

    st.caption(
        "전체 검색은 API 호출 한도와 응답 시간에 따라 "
        "수 분 이상 걸릴 수 있습니다."
    )

years = list(range(end_year - 2, end_year + 1))

st.subheader("검색 조건")
c1, c2, c3 = st.columns(3)
c1.metric("매출액", "3년 연속 증가")
c2.metric("영업이익", "3년 연속 흑자")
c3.metric("대상 연도", f"{years[0]}~{years[-1]}")

if st.button("🔍 국내 주식 전체 검색", type="primary"):
    try:
        with st.spinner("상장 종목 목록을 가져오는 중..."):
            stocks = get_krx_stocks(KRX_KEY)

        # 코스피 / 코스닥 필터
        if market != "전체":
            stocks = stocks[
                stocks["mrktCtg"].astype(str).str.contains(
                    market, case=False, na=False
                )
            ]

        if test_mode:
            stocks = stocks.head(20)

        st.info(f"검색 대상: {len(stocks):,}개 종목")

        progress = st.progress(0)
        status = st.empty()

        result, errors = scan_stocks(
            stocks,
            years,
            progress,
            status
        )

        st.session_state["result"] = result
        st.session_state["errors"] = errors
        st.session_state["years"] = years

        st.success("검색 작업 완료!")

    except Exception as e:
        st.error(f"검색 오류: {e}")


if "result" in st.session_state:
    result = st.session_state["result"].copy()

    if result.empty:
        st.warning("조건에 맞는 종목이 없습니다.")
    else:
        result = result[
            result["전년대비 매출증가율(%)"] >= growth_min
        ]

        result = result.sort_values(
            "3년 누적 매출증가율(%)",
            ascending=False
        )

        st.divider()
        st.subheader("📊 검색 결과")

        a, b, c = st.columns(3)
        a.metric("조건 충족 종목", f"{len(result):,}개")
        b.metric(
            "평균 매출 증가율",
            f"{result['전년대비 매출증가율(%)'].mean():.2f}%"
            if len(result) else "-"
        )
        c.metric(
            "API 조회 오류",
            f"{st.session_state['errors']:,}건"
        )

        st.dataframe(
            result,
            use_container_width=True,
            hide_index=True,
            column_config={
                "전년대비 매출증가율(%)":
                    st.column_config.NumberColumn(format="%.2f%%"),
                "3년 누적 매출증가율(%)":
                    st.column_config.NumberColumn(format="%.2f%%")
            }
        )

        st.subheader("매출 증가율 비교")

        st.bar_chart(
            result.set_index("종목명")[
                "전년대비 매출증가율(%)"
            ].head(20)
        )

        csv = result.to_csv(
            index=False,
            encoding="utf-8-sig"
        )

        st.download_button(
            "📥 CSV 다운로드",
            data=csv,
            file_name="국내주식_3년연속성장.csv",
            mime="text/csv"
        )

st.divider()
st.caption(
    "데이터 출처: 금융위원회 기업재무정보 및 KRX 상장종목정보. "
    "투자 판단을 위한 참고자료이며 매수 추천이 아닙니다."
)

