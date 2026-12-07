
import streamlit as st
import pandas as pd
import requests
import time
import os
import xml.etree.ElementTree as ET

from urllib.parse import unquote
from concurrent.futures import ThreadPoolExecutor, as_completed

# =====================================================
# 기본 설정
# =====================================================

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
st.caption(
    "금융위원회 기업재무정보 + KRX 상장종목정보"
)

# =====================================================
# API 인증키
# =====================================================

def get_secret(name):
    try:
        value = st.secrets.get(name, "")
        if value:
            return str(value).strip()
    except Exception:
        pass

    return os.getenv(name, "").strip()


FIN_KEY = get_secret("FIN_API_KEY")
KRX_KEY = get_secret("KRX_API_KEY")

# URL 인코딩된 키의 이중 인코딩 방지
def normalize_key(key):
    return unquote(key.strip())


# =====================================================
# API 통신
# =====================================================

def xml_to_dict(element):
    children = list(element)

    if not children:
        return element.text or ""

    result = {}

    for child in children:
        value = xml_to_dict(child)

        if child.tag in result:
            if not isinstance(result[child.tag], list):
                result[child.tag] = [result[child.tag]]
            result[child.tag].append(value)
        else:
            result[child.tag] = value

    return result


def api_get(url, key, params):
    request_params = {
        **params,
        "serviceKey": normalize_key(key),
        "resultType": "json"
    }

    response = requests.get(
        url,
        params=request_params,
        timeout=(8, 30)
    )

    response.raise_for_status()

    try:
        data = response.json()
    except ValueError:
        try:
            root = ET.fromstring(response.content)
            data = xml_to_dict(root)
        except Exception:
            raise RuntimeError(
                "API 응답을 JSON/XML로 해석하지 못했습니다."
            )

    header = data.get("response", {}).get("header", {})

    if isinstance(header, dict):
        code = str(header.get("resultCode", "00"))
        message = str(header.get("resultMsg", ""))

        if code not in ("00", "0"):
            raise RuntimeError(
                f"API 오류 {code}: {message}"
            )

    return data


def parse_response(data):
    response = data.get("response", data)

    body = response.get("body", {})

    if not isinstance(body, dict):
        return [], 0

    items = body.get("items", {})

    if not isinstance(items, dict):
        return [], int(body.get("totalCount", 0) or 0)

    rows = items.get("item", [])

    if isinstance(rows, dict):
        rows = [rows]

    if not isinstance(rows, list):
        rows = []

    total = int(body.get("totalCount", 0) or 0)

    return rows, total


# =====================================================
# 여러 페이지를 한꺼번에 가져오기
# =====================================================

def fetch_all_pages(url, key, filters=None):
    filters = filters or {}

    page = 1
    page_size = 1000
    all_rows = []

    while True:
        data = api_get(
            url,
            key,
            {
                **filters,
                "numOfRows": page_size,
                "pageNo": page
            }
        )

        rows, total = parse_response(data)

        if not rows:
            break

        all_rows.extend(rows)

        if total and len(all_rows) >= total:
            break

        if len(rows) < page_size:
            break

        page += 1

        if page > 100:
            raise RuntimeError(
                "최대 페이지 조회 한도를 초과했습니다."
            )

    return all_rows


# =====================================================
# KRX 상장종목 정보
# =====================================================

@st.cache_data(ttl=86400, show_spinner=False)
def get_krx_stocks(api_key):

    endpoint = f"{KRX_URL}/getItemInfo_V2"

    # 최신 기준일 자료 우선 조회
    try:
        rows = fetch_all_pages(
            endpoint,
            api_key
        )
    except Exception:
        rows = []

    # 최신 자료가 없으면 최근 영업일 탐색
    if not rows:
        from datetime import date, timedelta

        for offset in range(14):
            bas_dt = (
                date.today() - timedelta(days=offset)
            ).strftime("%Y%m%d")

            try:
                rows = fetch_all_pages(
                    endpoint,
                    api_key,
                    {"basDt": bas_dt}
                )

                if rows:
                    break

            except Exception:
                continue

    if not rows:
        raise RuntimeError(
            "KRX 종목정보가 없습니다. "
            "인증키, API 승인 및 호출 주소를 확인하세요."
        )

    df = pd.DataFrame(rows)

    required = [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno"
    ]

    missing = [
        field for field in required
        if field not in df.columns
    ]

    if missing:
        raise RuntimeError(
            "KRX 응답 필드 누락: "
            + ", ".join(missing)
        )

    df = df.dropna(
        subset=["srtnCd", "itmsNm", "crno"]
    ).copy()

    df["srtnCd"] = (
        df["srtnCd"]
        .astype(str)
        .str.replace(r"\.0$", "", regex=True)
        .str.zfill(6)
    )

    df["crno"] = (
        df["crno"]
        .astype(str)
        .str.replace(r"\.0$", "", regex=True)
        .str.strip()
    )

    # 코스피와 코스닥만 검색
    df = df[
        df["mrktCtg"].isin(["KOSPI", "KOSDAQ"])
    ]

    df = df.drop_duplicates(
        subset=["srtnCd"]
    )

    return df.reset_index(drop=True)


# =====================================================
# 금융위원회 기업재무정보
# =====================================================

@st.cache_data(ttl=86400, show_spinner=False)
def get_financial_year(api_key, year):

    endpoint = (
        f"{FIN_URL}/getSummFinaStat_V2"
    )

    # 법인별로 호출하지 않고 사업연도 전체 조회
    rows = fetch_all_pages(
        endpoint,
        api_key,
        {"bizYear": str(year)}
    )

    if not rows:
        raise RuntimeError(
            f"{year}년 재무정보가 없습니다. "
            "사업연도 조회 파라미터와 API 응답을 확인하세요."
        )

    df = pd.DataFrame(rows)

    required = [
        "crno",
        "bizYear",
        "fnclDcd",
        "enpSaleAmt",
        "enpBzopPft"
    ]

    missing = [
        field for field in required
        if field not in df.columns
    ]

    if missing:
        raise RuntimeError(
            f"{year}년 재무정보 필드 누락: "
            + ", ".join(missing)
        )

    return df


# =====================================================
# 숫자 변환
# =====================================================

def to_number(value):

    if value is None:
        return None

    try:
        value = str(value).replace(",", "").strip()

        if value in ("", "-", "None", "nan"):
            return None

        return float(value)

    except (ValueError, TypeError):
        return None


# =====================================================
# 연결 / 별도 재무제표 판별
# =====================================================

def statement_type(row):

    code = str(row.get("fnclDcd", "")).lower()
    name = str(row.get("fnclDcdNm", ""))

    if "consolidated" in code or "연결" in name:
        return "연결"

    if "separate" in code or "별도" in name:
        return "별도"

    return "기타"


def prepare_financial_data(financial_frames, years):

    records = []

    for year, df in financial_frames.items():

        for _, row in df.iterrows():

            crno = str(row.get("crno", "")).strip()

            sales = to_number(
                row.get("enpSaleAmt")
            )

            profit = to_number(
                row.get("enpBzopPft")
            )

            if (
                not crno
                or crno == "nan"
                or sales is None
                or profit is None
            ):
                continue

            records.append({
                "crno": crno,
                "year": year,
                "sales": sales,
                "profit": profit,
                "type": statement_type(row),
                "type_name": str(
                    row.get("fnclDcdNm", "")
                )
            })

    return pd.DataFrame(records)


# =====================================================
# 종목별 재무조건 검색
# =====================================================

def scan_stocks(stocks, financial_data, years):

    results = []

    grouped = {}

    for _, row in financial_data.iterrows():

        crno = row["crno"]
        year = int(row["year"])
        kind = row["type"]

        grouped.setdefault(
            crno, {}
        ).setdefault(
            year, {}
        )[kind] = row

    total = len(stocks)

    progress = st.progress(0)
    status = st.empty()

    for index, (_, stock) in enumerate(
        stocks.iterrows()
    ):

        crno = str(stock["crno"])

        company_data = grouped.get(crno, {})

        if any(
            year not in company_data
            for year in years
        ):
            progress.progress(
                (index + 1) / total
            )
            continue

        # 세 연도에 걸쳐 동일한 재무제표 기준 사용
        if all(
            "연결" in company_data[y]
            for y in years
        ):
            basis = "연결"

        elif all(
            "별도" in company_data[y]
            for y in years
        ):
            basis = "별도"

        else:
            progress.progress(
                (index + 1) / total
            )
            continue

        selected = [
            company_data[y][basis]
            for y in years
        ]

        sales = [
            float(x["sales"])
            for x in selected
        ]

        profits = [
            float(x["profit"])
            for x in selected
        ]

        # 매출액 3년 연속 증가
        if not (
            sales[0] < sales[1] < sales[2]
        ):
            progress.progress(
                (index + 1) / total
            )
            continue

        # 영업이익 3년 연속 흑자
        if not all(
            profit > 0 for profit in profits
        ):
            progress.progress(
                (index + 1) / total
            )
            continue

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

            "최근 매출 증가율(%)": round(
                (sales[2] / sales[1] - 1) * 100,
                2
            ),

            "3년 누적 매출 증가율(%)": round(
                (sales[2] / sales[0] - 1) * 100,
                2
            ),

            "최근 영업이익 증가율(%)": (
                round(
                    (profits[2] / profits[1] - 1) * 100,
                    2
                )
                if profits[1] != 0 else None
            ),

            "재무제표": basis
        })

        progress.progress(
            (index + 1) / total
        )

        status.text(
            f"분석 중: {index + 1:,}/{total:,}개 "
            f"· 조건 충족: {len(results):,}개"
        )

    return pd.DataFrame(results)


# =====================================================
# API 연결 테스트
# =====================================================

def test_api():

    messages = []

    try:
        krx = get_krx_stocks(KRX_KEY)

        messages.append(
            f"KRX 연결 성공: {len(krx):,}개 종목"
        )

    except Exception as e:
        messages.append(
            f"KRX 연결 실패: {str(e)}"
        )

    try:
        year = 2025

        fin = get_financial_year(
            FIN_KEY,
            year
        )

        messages.append(
            f"재무정보 연결 성공: "
            f"{year}년 {len(fin):,}개 레코드"
        )

    except Exception as e:
        messages.append(
            f"재무정보 연결 실패: {str(e)}"
        )

    return messages


# =====================================================
# 화면 구성
# =====================================================

if not FIN_KEY or not KRX_KEY:

    st.error(
        "API 인증키가 설정되지 않았습니다."
    )

    st.code(
        'FIN_API_KEY = "금융위원회_인증키"\n'
        'KRX_API_KEY = "KRX_인증키"',
        language="toml"
    )

    st.stop()


with st.sidebar:

    st.header("검색 조건")

    end_year = st.selectbox(
        "마지막 사업연도",
        [2025, 2024, 2023, 2022],
        index=0
    )

    market = st.selectbox(
        "시장",
        ["전체", "KOSPI", "KOSDAQ"]
    )

    min_growth = st.number_input(
        "최소 최근 매출 증가율 (%)",
        min_value=0.0,
        max_value=1000.0,
        value=0.0,
        step=1.0
    )

    st.divider()

    if st.button(
        "🔧 API 연결 테스트",
        use_container_width=True
    ):

        with st.spinner("API 확인 중..."):

            messages = test_api()

        for message in messages:

            if "성공" in message:
                st.success(message)
            else:
                st.error(message)


years = [
    end_year - 2,
    end_year - 1,
    end_year
]

st.subheader("검색 조건")

c1, c2, c3 = st.columns(3)

c1.metric(
    "매출액",
    "3년 연속 증가"
)

c2.metric(
    "영업이익",
    "3년 연속 흑자"
)

c3.metric(
    "검색연도",
    f"{years[0]}~{years[-1]}"
)


# =====================================================
# 검색 실행
# =====================================================

if st.button(
    "🔍 국내 주식 검색 시작",
    type="primary",
    use_container_width=True
):

    try:

        # 1. KRX 종목 목록
        with st.spinner(
            "KRX 상장종목 목록 조회 중..."
        ):

            stocks = get_krx_stocks(
                KRX_KEY
            )

        if market != "전체":

            stocks = stocks[
                stocks["mrktCtg"] == market
            ]

        st.info(
            f"검색 대상 종목: {len(stocks):,}개"
        )

        # 2. 사업연도별 재무정보를 일괄 조회
        financial_frames = {}

        for year in years:

            with st.spinner(
                f"{year}년 재무정보 조회 중..."
            ):

                financial_frames[year] = (
                    get_financial_year(
                        FIN_KEY,
                        year
                    )
                )

        # 3. 재무정보 정리
        financial_data = prepare_financial_data(
            financial_frames,
            years
        )

        if financial_data.empty:

            raise RuntimeError(
                "조회된 재무정보가 없습니다. "
                "API 응답 필드 및 인증 상태를 확인하세요."
            )

        # 4. 조건 검색
        with st.spinner(
            "3년 재무조건 분석 중..."
        ):

            result = scan_stocks(
                stocks,
                financial_data,
                years
            )

        st.session_state["result"] = result
        st.session_state["years"] = years
        st.session_state["stock_count"] = len(stocks)
        st.session_state["financial_count"] = len(
            financial_data
        )

        st.success("검색 완료!")

    except Exception as e:

        st.error(
            f"검색 오류: {str(e)}"
        )

        st.info(
            "왼쪽 사이드바의 API 연결 테스트를 실행해 "
            "어느 API에서 문제가 발생하는지 확인하세요."
        )


# =====================================================
# 검색 결과
# =====================================================

if "result" in st.session_state:

    result = st.session_state["result"].copy()

    years = st.session_state["years"]

    st.divider()

    st.subheader("📊 검색 결과")

    if not result.empty:

        result = result[
            result["최근 매출 증가율(%)"]
            >= min_growth
        ]

        result = result.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

    a, b, c = st.columns(3)

    a.metric(
        "검색 대상",
        f"{st.session_state['stock_count']:,}개"
    )

    b.metric(
        "재무 레코드",
        f"{st.session_state['financial_count']:,}개"
    )

    c.metric(
        "조건 충족",
        f"{len(result):,}개"
    )

    if result.empty:

        st.warning(
            "조건에 맞는 종목이 없거나 "
            "3개년 연속 동일 기준 재무정보가 부족합니다."
        )

    else:

        st.dataframe(
            result,
            use_container_width=True,
            hide_index=True,
            column_config={
                "최근 매출 증가율 (%)":
                    st.column_config.NumberColumn(
                        format="%.2f%%"
                    ),
                "3년 누적 매출 증가율(%)":
                    st.column_config.NumberColumn(
                        format="%.2f%%"
                    )
            }
        )

        st.subheader(
            "매출 증가율 TOP 20"
        )

        chart = result.head(20).set_index(
            "종목명"
        )["최근 매출 증가율(%)"]

        st.bar_chart(chart)

        st.subheader(
            "종목별 재무정보"
        )

        selected = st.selectbox(
            "종목 선택",
            result["종목명"].tolist()
        )

        detail = result[
            result["종목명"] == selected
        ].iloc[0]

        sales_values = [
            detail[f"{year} 매출(억원)"]
            for year in years
        ]

        profit_values = [
            detail[f"{year} 영업이익(억원)"]
            for year in years
        ]

        detail_df = pd.DataFrame({
            "연도": [str(y) for y in years],
            "매출액(억원)": sales_values,
            "영업이익(억원)": profit_values
        })

        st.dataframe(
            detail_df,
            use_container_width=True,
            hide_index=True
        )

        st.download_button(
            "📥 CSV 다운로드",
            data=result.to_csv(
                index=False,
                encoding="utf-8-sig"
            ),
            file_name="국내주식_3년연속성장.csv",
            mime="text/csv"
        )

    st.caption(
        "금융위원회 기업재무정보 및 KRX 상장종목정보 기준. "
        "재무제표의 연결/별도 기준은 동일 기업의 3개 연도에 "
        "일관되게 적용합니다."
    )

