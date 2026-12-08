
import os
import io
import zipfile
import threading
import time
import random
import requests
import pandas as pd

from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed


# =====================================================
# OpenDART 설정
# =====================================================

DART_KEY = os.getenv("OPEN_DART_API_KEY", "").strip()

DART_BASE = "https://opendart.fss.or.kr/api"

CORP_CODE_URL = f"{DART_BASE}/corpCode.xml"
FINANCIAL_URL = f"{DART_BASE}/fnlttSinglAcntAll.json"

DART_INTERVAL = 1.0
DART_WORKERS = 3
DART_RETRIES = 5

KST = timezone(timedelta(hours=9))

_local = threading.local()
_rate_lock = threading.Lock()
_last_request = 0.0


# =====================================================
# HTTP 세션
# =====================================================

def get_dart_session():

    if not hasattr(_local, "session"):

        session = requests.Session()

        session.headers.update({
            "User-Agent": "KoreaStockScreener/9.0",
            "Accept": "application/json"
        })

        _local.session = session

    return _local.session


def wait_dart():

    global _last_request

    with _rate_lock:

        now = time.monotonic()

        wait = DART_INTERVAL - (
            now - _last_request
        )

        if wait > 0:
            time.sleep(wait)

        _last_request = time.monotonic()


# =====================================================
# API 요청
# =====================================================

def dart_request(url, params=None, binary=False):

    if not DART_KEY:
        raise RuntimeError("OPEN_DART_API_KEY 미등록")

    query = {
        **(params or {}),
        "crtfc_key": DART_KEY
    }

    session = get_dart_session()

    last_error = None

    for attempt in range(DART_RETRIES + 1):

        try:

            wait_dart()

            response = session.get(
                url,
                params=query,
                timeout=(15, 60)
            )

            if response.status_code in (401, 403):
                raise RuntimeError("DART 인증 또는 접근 오류")

            if response.status_code == 429:
                raise RuntimeError("DART 요청 제한 HTTP 429")

            if response.status_code >= 500:
                raise RuntimeError(
                    f"DART 서버 오류 {response.status_code}"
                )

            response.raise_for_status()

            if binary:
                return response.content

            data = response.json()

            status = str(data.get("status", ""))

            if status == "000":
                return data

            # 조회 결과 없음
            if status == "013":
                return {
                    "status": "013",
                    "message": "조회된 데이터 없음",
                    "list": []
                }

            # 인증키 오류 등 재시도로 해결되지 않는 오류
            if status in ("010", "011", "012", "020", "800", "900"):
                raise RuntimeError(
                    f"DART 오류 {status}: "
                    f"{data.get('message', '')}"
                )

            raise RuntimeError(
                f"DART 오류 {status}: "
                f"{data.get('message', '')}"
            )

        except Exception as error:

            last_error = error

            if attempt >= DART_RETRIES:
                break

            delay = min(
                2 ** attempt + random.uniform(0, 2),
                60
            )

            time.sleep(delay)

    raise RuntimeError(str(last_error))


# =====================================================
# 기업 고유번호 다운로드 및 매핑
# =====================================================

def load_corp_code():

    cache = Path("results/corp_code.csv")

    if cache.exists():

        age = (
            datetime.now(KST).timestamp()
            - cache.stat().st_mtime
        )

        # 7일 이내 캐시 사용
        if age < 7 * 86400:

            df = pd.read_csv(
                cache,
                dtype=str
            )

            return df

    content = dart_request(
        CORP_CODE_URL,
        binary=True
    )

    with zipfile.ZipFile(io.BytesIO(content)) as z:

        xml_name = next(
            name for name in z.namelist()
            if name.lower().endswith(".xml")
        )

        with z.open(xml_name) as f:

            df = pd.read_xml(
                f,
                xpath=".//list",
                dtype=str
            )

    required = [
        "corp_code",
        "corp_name",
        "stock_code"
    ]

    for col in required:

        if col not in df.columns:
            raise RuntimeError(
                f"DART 고유번호 필드 누락: {col}"
            )

    df["stock_code"] = (
        df["stock_code"]
        .fillna("")
        .astype(str)
        .str.strip()
        .str.zfill(6)
    )

    df["corp_code"] = (
        df["corp_code"]
        .astype(str)
        .str.zfill(8)
    )

    df = df[
        df["stock_code"].str.fullmatch(r"\d{6}")
    ].copy()

    df = df.drop_duplicates(
        subset=["stock_code"],
        keep="first"
    )

    df.to_csv(
        cache,
        index=False,
        encoding="utf-8-sig"
    )

    return df


def create_corp_mapping():

    df = load_corp_code()

    return dict(
        zip(
            df["stock_code"],
            df["corp_code"]
        )
    )


# =====================================================
# 재무계정 추출
# =====================================================

def to_number(value):

    if value is None:
        return None

    value = str(value).strip().replace(",", "")

    if value in ("", "-", "nan", "None"):
        return None

    try:
        return float(value)

    except (ValueError, TypeError):
        return None


def find_account(rows, account_type):

    # XBRL 계정 ID 우선 사용
    account_ids = {

        "sales": [
            "ifrs-full_Revenue",
            "ifrs_Revenue",
            "dart_Revenue"
        ],

        "profit": [
            "dart_OperatingIncomeLoss",
            "ifrs-full_OperatingProfitLoss",
            "ifrs_OperatingProfitLoss"
        ]
    }

    candidates = [
        row for row in rows
        if row.get("sj_div") == "IS"
    ]

    for account_id in account_ids[account_type]:

        matched = [
            row for row in candidates
            if row.get("account_id") == account_id
        ]

        if matched:
            return matched[0]

    # 계정 ID가 없는 경우 명칭을 보조적으로 사용
    names = {

        "sales": [
            "매출액",
            "수익(매출액)",
            "영업수익"
        ],

        "profit": [
            "영업이익",
            "영업이익(손실)"
        ]
    }

    matched = [
        row for row in candidates
        if row.get("account_nm") in names[account_type]
    ]

    if len(matched) == 1:
        return matched[0]

    return None


def extract_accounts(rows, basis):

    selected = [
        row for row in rows
        if row.get("fs_div") == basis
    ]

    sales_row = find_account(
        selected,
        "sales"
    )

    profit_row = find_account(
        selected,
        "profit"
    )

    if not sales_row or not profit_row:
        return None

    sales = to_number(
        sales_row.get("thstrm_amount")
    )

    profit = to_number(
        profit_row.get("thstrm_amount")
    )

    sales_cumulative = to_number(
        sales_row.get("thstrm_add_amount")
    )

    profit_cumulative = to_number(
        profit_row.get("thstrm_add_amount")
    )

    if sales is None or profit is None:
        return None

    if sales_cumulative is None or profit_cumulative is None:
        return None

    currencies = {
        sales_row.get("currency"),
        profit_row.get("currency")
    }

    if len(currencies) != 1:
        return None

    return {
        "sales": sales,
        "profit": profit,
        "sales_cumulative": sales_cumulative,
        "profit_cumulative": profit_cumulative,
        "currency": sales_row.get("currency"),
        "account_sales": sales_row.get("account_nm"),
        "account_profit": profit_row.get("account_nm")
    }


# =====================================================
# 단일 기업 / 단일 보고서
# =====================================================

def fetch_report(corp_code, year, report_code):

    params = {
        "corp_code": str(corp_code),
        "bsns_year": str(year),
        "reprt_code": str(report_code)
    }

    data = dart_request(
        FINANCIAL_URL,
        params
    )

    return data.get("list", [])


# =====================================================
# 연결 우선 / 별도 대체
# =====================================================

def select_basis(all_reports):

    # 모든 보고서에서 공통으로 사용할 수 있는
    # 재무제표 기준을 먼저 찾는다.
    for basis in ("CFS", "OFS"):

        if all(
            isinstance(report.get(basis), dict)
            for report in all_reports
        ):
            return basis

    return None


# =====================================================
# 기업별 분기 데이터 수집
# =====================================================

def collect_quarterly_company(
    stock,
    corp_code,
    year=2026
):

    reports = {
        "Q1": "11013",
        "Q2": "11012",
        "Q3": "11014"
    }

    raw_reports = {}
    errors = []

    for quarter, report_code in reports.items():

        try:

            raw_reports[quarter] = fetch_report(
                corp_code,
                year,
                report_code
            )

        except Exception as error:

            errors.append({
                "종목코드": stock,
                "분기": quarter,
                "오류": str(error)
            })

    # 보고서 3개 모두 확보되어야 전체 분기 분석
    # 가능 여부를 판단한다.
    extracted = {}

    for basis in ("CFS", "OFS"):

        extracted[basis] = {}

        for quarter, rows in raw_reports.items():

            extracted[basis][quarter] = (
                extract_accounts(rows, basis)
                if rows else None
            )

    # 3개 보고서 공통 기준을 우선 선택
    basis = select_basis(extracted)

    if basis is None:

        return {
            "종목코드": stock,
            "기준": None,
            "상태": "분기 데이터 불완전",
            "오류": errors
        }

    q1 = extracted[basis]["Q1"]
    q2 = extracted[basis]["Q2"]
    q3 = extracted[basis]["Q3"]

    result = {
        "종목코드": stock,
        "기준": basis,
        "연도": year,
        "상태": "정상"
    }

    for name, item in (
        ("Q1", q1),
        ("Q2", q2),
        ("Q3", q3)
    ):

        if item is None:
            result["상태"] = "분기 데이터 불완전"
            continue

        result[f"{name}_매출_단독"] = item["sales"]
        result[f"{name}_영업이익_단독"] = item["profit"]

        result[f"{name}_매출_누적"] = item["sales_cumulative"]
        result[f"{name}_영업이익_누적"] = item["profit_cumulative"]

    # Q2 단독 실적은 상반기 누적에서 Q1 누적 차감
    if q1 and q2:

        result["Q2_매출_단독"] = (
            q2["sales_cumulative"]
            - q1["sales_cumulative"]
        )

        result["Q2_영업이익_단독"] = (
            q2["profit_cumulative"]
            - q1["profit_cumulative"]
        )

    # Q3 보고서의 당기 3개월 금액은 3분기 단독
    # 당기 누적금액은 1~9월 누적
    if q3:

        result["Q3_매출_단독"] = q3["sales"]
        result["Q3_영업이익_단독"] = q3["profit"]

        result["9개월_매출_누적"] = q3["sales_cumulative"]
        result["9개월_영업이익_누적"] = q3["profit_cumulative"]

    result["오류"] = errors

    return result


# =====================================================
# 전체 분기 검색
# =====================================================

def collect_quarterly(stocks, corp_mapping, year=2026):

    if not DART_KEY:
        return None

    output = []
    errors = []

    with ThreadPoolExecutor(
        max_workers=DART_WORKERS
    ) as executor:

        futures = {}

        for _, row in stocks.iterrows():

            stock = str(row["srtnCd"])

            corp_code = corp_mapping.get(stock)

            if not corp_code:

                errors.append({
                    "종목코드": stock,
                    "오류": "DART 기업 고유번호 없음"
                })

                continue

            future = executor.submit(
                collect_quarterly_company,
                stock,
                corp_code,
                year
            )

            futures[future] = stock

        for future in as_completed(futures):

            stock = futures[future]

            try:

                record = future.result()

                output.append(record)

                if record.get("상태") != "정상":
                    errors.append({
                        "종목코드": stock,
                        "오류": "분기 데이터 불완전"
                    })

            except Exception as error:

                errors.append({
                    "종목코드": stock,
                    "오류": str(error)
                })

    return pd.DataFrame(output), pd.DataFrame(errors)

