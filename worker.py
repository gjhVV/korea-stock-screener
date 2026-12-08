
import os
import re
import json
import time
import random
import argparse
import threading
import zipfile
import io
import xml.etree.ElementTree as ET

from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd


# ============================================================
# 1. 설정
# ============================================================

FIN_URL = (
    "https://apis.data.go.kr/1160100/service/"
    "GetFinaStatInfoService_V2/getSummFinaStat_V2"
)

KRX_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetKrxListedInfoService_V2/getItemInfo_V2"
)

DART_URL = "https://opendart.fss.or.kr/api"

FIN_KEY = os.getenv("FIN_API_KEY", "").strip()
KRX_KEY = os.getenv("KRX_API_KEY", "").strip()
DART_KEY = os.getenv("DART_API_KEY", "").strip()

MAX_WORKERS = 3
PAGE_SIZE = 1000

REQUEST_INTERVAL = 1.0
MAX_RETRIES = 6

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60

SAVE_INTERVAL = 10

RESULT_DIR = Path("results")
RESULT_DIR.mkdir(exist_ok=True)

CACHE_DIR = RESULT_DIR / "dart_cache"
CACHE_DIR.mkdir(exist_ok=True)

KST = timezone(timedelta(hours=9))

thread_local = threading.local()

rate_lock = threading.Lock()
checkpoint_lock = threading.Lock()

next_request_time = 0.0
cooldown_until = 0.0


# ============================================================
# 2. 예외
# ============================================================

class FatalAPIError(Exception):
    pass


class RateLimitError(Exception):
    pass


class NoDataError(Exception):
    pass


# ============================================================
# 3. 로그
# ============================================================

def log(message):
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {message}", flush=True)


# ============================================================
# 4. 공통 파일 저장
# ============================================================

def atomic_json(filename, data):
    path = RESULT_DIR / filename
    temp = path.with_name(path.name + ".tmp")

    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    os.replace(temp, path)


def atomic_csv(filename, df):
    path = RESULT_DIR / filename
    temp = path.with_name(path.stem + ".tmp.csv")

    df.to_csv(
        temp,
        index=False,
        encoding="utf-8-sig"
    )

    os.replace(temp, path)


def clean_error(error, key=None):
    message = str(error)

    if key:
        message = message.replace(key, "***")

    message = re.sub(
        r"(serviceKey|crtfc_key)=[^&\s]+",
        r"\1=***",
        message
    )

    return message[:1500]


def read_json(path, default=None):
    if not path.exists():
        return default

    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# ============================================================
# 5. HTTP 세션
# ============================================================

def get_session():
    if not hasattr(thread_local, "session"):
        session = requests.Session()

        session.headers.update({
            "User-Agent": "KoreaStockScreener/9.0",
            "Accept": "application/json"
        })

        thread_local.session = session

    return thread_local.session


# ============================================================
# 6. 전역 요청 속도 제한
# ============================================================

def wait_for_rate_limit():
    global next_request_time

    with rate_lock:
        now = time.monotonic()

        slot = max(
            now,
            next_request_time,
            cooldown_until
        )

        next_request_time = slot + REQUEST_INTERVAL

    delay = slot - time.monotonic()

    if delay > 0:
        time.sleep(delay)


def activate_cooldown(seconds):
    global cooldown_until

    with rate_lock:
        cooldown_until = max(
            cooldown_until,
            time.monotonic() + seconds
        )


# ============================================================
# 7. 공통 HTTP 요청
# ============================================================

def http_get(url, params, api_name, key):
    if not key:
        raise FatalAPIError(
            f"{api_name}: 인증키가 없습니다."
        )

    session = get_session()
    last_error = None

    for attempt in range(MAX_RETRIES + 1):
        try:
            wait_for_rate_limit()

            response = session.get(
                url,
                params=params,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)
            )

            if response.status_code in (401, 403):
                raise FatalAPIError(
                    f"{api_name}: 인증 또는 접근 권한 오류 "
                    f"HTTP {response.status_code}"
                )

            if response.status_code == 429:
                raise RateLimitError(
                    f"{api_name}: HTTP 429"
                )

            if response.status_code >= 500:
                raise RuntimeError(
                    f"{api_name}: 서버 오류 "
                    f"HTTP {response.status_code}"
                )

            if response.status_code >= 400:
                raise FatalAPIError(
                    f"{api_name}: HTTP "
                    f"{response.status_code}"
                )

            return response

        except FatalAPIError:
            raise

        except Exception as error:
            last_error = error

            if attempt >= MAX_RETRIES:
                break

            if isinstance(error, RateLimitError):
                delay = min(
                    10 * (2 ** attempt),
                    300
                )
                activate_cooldown(delay)
            else:
                delay = min(
                    2 ** attempt,
                    30
                )

            delay += random.uniform(0, 2)

            log(
                f"{api_name} 재시도 "
                f"{attempt + 1}/{MAX_RETRIES} "
                f"· {delay:.1f}초 대기"
            )

            time.sleep(delay)

    raise RuntimeError(
        clean_error(last_error, key)
    )


# ============================================================
# 8. 금융위원회 API 응답 분석
# ============================================================

def parse_fin_response(data):
    if not isinstance(data, dict):
        raise RuntimeError("FIN 응답 형식 오류")

    service_error = data.get(
        "OpenAPI_ServiceResponse"
    )

    if isinstance(service_error, dict):
        header = service_error.get(
            "cmmMsgHeader", {}
        )

        raise FatalAPIError(
            "FIN 서비스 오류: "
            + str(header)
        )

    response = data.get("response", data)

    if not isinstance(response, dict):
        raise RuntimeError("FIN response 오류")

    header = response.get("header", {})

    code = str(
        header.get("resultCode", "00")
    )

    if code not in ("00", "0"):
        raise RuntimeError(
            f"FIN 오류 {code}: "
            f"{header.get('resultMsg', '')}"
        )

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

    total = int(
        body.get("totalCount", 0) or 0
    )

    return rows, total


# ============================================================
# 9. KRX 종목 조회
# ============================================================

def fetch_krx_pages(bas_dt):
    all_rows = []
    page = 1

    while True:
        params = {
            "basDt": bas_dt,
            "pageNo": page,
            "numOfRows": PAGE_SIZE,
            "serviceKey": KRX_KEY,
            "resultType": "json"
        }

        response = http_get(
            KRX_URL,
            params,
            "KRX",
            KRX_KEY
        )

        rows, total = parse_fin_response(
            response.json()
        )

        if not rows:
            break

        all_rows.extend(rows)

        log(
            f"KRX {bas_dt} 페이지 {page}: "
            f"{len(all_rows):,}/{total:,}"
        )

        if total and len(all_rows) >= total:
            break

        if len(rows) < PAGE_SIZE:
            break

        page += 1

        if page > 100:
            raise RuntimeError("KRX 페이지 초과")

    return all_rows


def get_krx_stocks():
    from datetime import date, timedelta

    log("KRX 종목 조회 시작")

    rows = []

    for offset in range(15):
        bas_dt = (
            date.today() - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:
            rows = fetch_krx_pages(bas_dt)

            if rows:
                log(
                    f"KRX 기준일 {bas_dt}: "
                    f"{len(rows):,}개"
                )
                break

        except FatalAPIError:
            raise

        except Exception as error:
            log(
                "KRX 날짜 조회 실패: "
                + clean_error(error, KRX_KEY)
            )

    if not rows:
        raise RuntimeError("KRX 종목 조회 실패")

    df = pd.DataFrame(rows)

    required = [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno"
    ]

    missing = [
        c for c in required
        if c not in df.columns
    ]

    if missing:
        raise RuntimeError(
            "KRX 필드 누락: " + str(missing)
        )

    df = df.dropna(subset=required).copy()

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

    df = df[
        df["mrktCtg"].isin(["KOSPI", "KOSDAQ"])
    ]

    df = df[
        df["crno"].str.fullmatch(r"\d{13}", na=False)
    ]

    df = df.drop_duplicates(
        subset=["srtnCd"],
        keep="last"
    )

    return df.reset_index(drop=True)


# ============================================================
# 10. 금융위원회 연간 재무정보
# ============================================================

def get_company_financial(crno, year):
    all_rows = []
    page = 1

    while True:
        params = {
            "crno": str(crno),
            "bizYear": str(year),
            "pageNo": page,
            "numOfRows": PAGE_SIZE,
            "serviceKey": FIN_KEY,
            "resultType": "json"
        }

        response = http_get(
            FIN_URL,
            params,
            "FIN",
            FIN_KEY
        )

        rows, total = parse_fin_response(
            response.json()
        )

        if not rows:
            break

        all_rows.extend(rows)

        if total and len(all_rows) >= total:
            break

        if len(rows) < PAGE_SIZE:
            break

        page += 1

        if page > 20:
            raise RuntimeError("FIN 페이지 초과")

    return all_rows


# ============================================================
# 11. 숫자 및 연간 재무 데이터
# ============================================================

def get_number(value):
    if value is None:
        return None

    try:
        value = str(value).replace(",", "").strip()

        if value.lower() in (
            "", "-", "none", "nan", "null"
        ):
            return None

        number = float(value)

        if not pd.notna(number):
            return None

        return number

    except (ValueError, TypeError):
        return None


def get_basis(row):
    code = str(row.get("fnclDcd", "")).strip()
    name = str(row.get("fnclDcdNm", "")).strip()

    if "연결" in name or code in ("CFS", "CONSOLIDATED"):
        return "연결"

    if "별도" in name or code in ("OFS", "SEPARATE"):
        return "별도"

    return None


def extract_financial(rows):
    result = {}

    for row in rows:
        basis = get_basis(row)

        if basis is None:
            continue

        sales = get_number(
            row.get("enpSaleAmt")
        )

        profit = get_number(
            row.get("enpBzopPft")
        )

        if sales is None or profit is None:
            continue

        candidate = {
            "sales": sales,
            "profit": profit
        }

        # 동일 기준 중복 데이터는 덮어쓰지 않음
        if basis in result and result[basis] != candidate:
            result[basis] = None
        else:
            result[basis] = candidate

    return result


# ============================================================
# 12. DART 기업코드 다운로드 및 연결
# ============================================================

DART_CORP_URL = f"{DART_URL}/corpCode.xml"


def get_dart_corp_codes(force=False):
    cache_file = RESULT_DIR / "corp_code.csv"

    if cache_file.exists() and not force:
        df = pd.read_csv(
            cache_file,
            dtype=str,
            keep_default_na=False
        )

        if not df.empty:
            return df

    log("DART 기업 고유번호 다운로드")

    response = http_get(
        DART_CORP_URL,
        {"crtfc_key": DART_KEY},
        "DART_CORP",
        DART_KEY
    )

    try:
        with zipfile.ZipFile(
            io.BytesIO(response.content)
        ) as archive:

            xml_name = next(
                name for name in archive.namelist()
                if name.lower().endswith(".xml")
            )

            xml_data = archive.read(xml_name)

    except Exception as error:
        raise RuntimeError(
            "DART 기업코드 ZIP 해제 실패: "
            + str(error)
        )

    root = ET.fromstring(xml_data)

    records = []

    for item in root.findall("list"):
        records.append({
            "corp_code": (item.findtext("corp_code") or "").strip(),
            "corp_name": (item.findtext("corp_name") or "").strip(),
            "stock_code": (item.findtext("stock_code") or "").strip().zfill(6),
            "modify_date": (item.findtext("modify_date") or "").strip()
        })

    df = pd.DataFrame(records)

    if df.empty:
        raise RuntimeError("DART 기업코드 데이터가 비어 있습니다.")

    atomic_csv("corp_code.csv", df)

    return df


def attach_dart_codes(stocks):
    corp_df = get_dart_corp_codes()

    corp_df = corp_df[
        corp_df["stock_code"].str.fullmatch(
            r"\d{6}",
            na=False
        )
    ]

    corp_df = corp_df.drop_duplicates(
        subset=["stock_code"],
        keep="last"
    )

    result = stocks.merge(
        corp_df[["stock_code", "corp_code"]],
        left_on="srtnCd",
        right_on="stock_code",
        how="left"
    )

    result["corp_code"] = (
        result["corp_code"]
        .fillna("")
        .astype(str)
    )

    return result.drop(
        columns=["stock_code"],
        errors="ignore"
    )


# ============================================================
# 13. DART 재무제표 조회
# ============================================================

DART_REPORTS = {
    "Q1": "11013",
    "H1": "11012",
    "Q3": "11014"
}


def dart_request(corp_code, year, report_code, fs_div):
    params = {
        "crtfc_key": DART_KEY,
        "corp_code": str(corp_code),
        "bsns_year": str(year),
        "reprt_code": str(report_code),
        "fs_div": fs_div
    }

    response = http_get(
        f"{DART_URL}/fnlttSinglAcntAll.json",
        params,
        "DART",
        DART_KEY
    )

    try:
        data = response.json()
    except Exception:
        raise RuntimeError("DART JSON 응답 오류")

    status = str(data.get("status", ""))

    if status == "000":
        rows = data.get("list", [])
        return rows if isinstance(rows, list) else []

    if status == "013":
        raise NoDataError("공시 재무정보 없음")

    if status == "020":
        raise RateLimitError("DART API 사용량 제한")

    if status in ("010", "011", "012", "901"):
        raise FatalAPIError(
            f"DART 인증 오류 {status}: "
            f"{data.get('message', '')}"
        )

    if status == "800":
        raise RuntimeError("DART 서비스 점검")

    raise RuntimeError(
        f"DART 오류 {status}: "
        f"{data.get('message', '')}"
    )


# ============================================================
# 14. DART 계정과목 식별
# ============================================================

REVENUE_IDS = {
    "ifrs-full_Revenue",
    "ifrs_Revenue",
    "dart_Revenue"
}

OPERATING_PROFIT_IDS = {
    "ifrs-full_ProfitLossFromOperatingActivities",
    "ifrs_OperatingIncomeLoss",
    "dart_OperatingIncomeLoss"
}


def identify_account(rows, kind):
    ids = (
        REVENUE_IDS
        if kind == "sales"
        else OPERATING_PROFIT_IDS
    )

    exact_names = (
        {"매출액", "영업수익", "수익(매출액)", "매출"}
        if kind == "sales"
        else {"영업이익", "영업이익(손실)"}
    )

    candidates = []

    for row in rows:
        account_id = str(
            row.get("account_id", "")
        ).strip()

        account_nm = str(
            row.get("account_nm", "")
        ).strip()

        sj_div = str(
            row.get("sj_div", "")
        ).strip()

        if sj_div not in ("IS", "CIS"):
            continue

        if account_id in ids:
            candidates.append((0, row))
        elif account_nm in exact_names:
            candidates.append((1, row))

    if not candidates:
        return None

    candidates.sort(
        key=lambda x: x[0]
    )

    best_priority = candidates[0][0]

    best = [
        row for priority, row in candidates
        if priority == best_priority
    ]

    # 서로 다른 금액이 복수 존재하면 임의 선택하지 않음
    values = {
        str(row.get("thstrm_amount", "")).strip()
        for row in best
    }

    if len(values) > 1:
        return None

    return best[0]


def extract_dart_metrics(rows):
    sales_row = identify_account(rows, "sales")
    profit_row = identify_account(rows, "profit")

    if sales_row is None or profit_row is None:
        return None

    sales = get_number(
        sales_row.get("thstrm_amount")
    )

    profit = get_number(
        profit_row.get("thstrm_amount")
    )

    sales_cumulative = get_number(
        sales_row.get("thstrm_add_amount")
    )

    profit_cumulative = get_number(
        profit_row.get("thstrm_add_amount")
    )

    if sales is None or profit is None:
        return None

    return {
        "sales": sales,
        "profit": profit,
        "sales_cumulative": sales_cumulative,
        "profit_cumulative": profit_cumulative,
        "currency": str(
            sales_row.get("currency", "")
        ),
        "sales_account": str(
            sales_row.get("account_id", "")
        ),
        "profit_account": str(
            profit_row.get("account_id", "")
        )
    }


# ============================================================
# 15. DART 보고서 캐시
# ============================================================

def dart_cache_path(corp_code, year, report_code, basis):
    return CACHE_DIR / (
        f"{corp_code}_{year}_{report_code}_{basis}.json"
    )


def get_dart_report(
    corp_code,
    year,
    report_code,
    basis,
    refresh=False
):
    path = dart_cache_path(
        corp_code,
        year,
        report_code,
        basis
    )

    if path.exists() and not refresh:
        cached = read_json(path)

        if isinstance(cached, dict):
            if cached.get("status") == "success":
                return cached.get("metrics")

            if cached.get("status") == "no_data":
                raise NoDataError("공시 재무정보 없음")

            if cached.get("status") == "invalid":
                return None

    try:
        rows = dart_request(
            corp_code,
            year,
            report_code,
            basis
        )

        metrics = extract_dart_metrics(rows)

        if metrics is None:
            atomic_json(
                path.name,
                {"status": "invalid"}
            )
            return None

        atomic_json(
            path.name,
            {
                "status": "success",
                "metrics": metrics,
                "updated_at": datetime.now(KST).isoformat()
            }
        )

        return metrics

    except NoDataError:
        atomic_json(
            path.name,
            {"status": "no_data"}
        )
        raise


# ============================================================
# 16. DART 기업별 분기 수집
# ============================================================

def collect_dart_company(stock, years):
    corp_code = str(
        stock.get("corp_code", "")
    ).strip()

    if not corp_code:
        return {
            "종목코드": stock["srtnCd"],
            "종목명": stock["itmsNm"],
            "상태": "DART 기업코드 없음"
        }, []

    reports = []

    for year in years:
        for period, report_code in DART_REPORTS.items():
            reports.append(
                (year, period, report_code)
            )

    # 연결 기준 전체 기간 수집
    def collect_basis(basis):
        data = {}

        for year, period, report_code in reports:
            metrics = get_dart_report(
                corp_code,
                year,
                report_code,
                basis
            )

            if metrics is None:
                return None

            data[(year, period)] = metrics

        return data

    errors = []

    try:
        data = collect_basis("CFS")
        basis = "연결"

    except NoDataError:
        data = None
        basis = None

    except FatalAPIError:
        raise

    except Exception as error:
        data = None
        basis = None
        errors.append(clean_error(error, DART_KEY))

    # 연결 전체 기간이 완전하지 않으면 별도 기준으로 재수집
    if data is None:
        try:
            data = collect_basis("OFS")
            basis = "별도"

        except NoDataError:
            data = None

        except FatalAPIError:
            raise

        except Exception as error:
            data = None
            errors.append(clean_error(error, DART_KEY))

    if data is None:
        return {
            "종목코드": stock["srtnCd"],
            "종목명": stock["itmsNm"],
            "상태": "재무정보 불완전",
            "오류": " | ".join(errors)
        }, []

    output = []

    for year in years:
        for period in ("Q1", "H1", "Q3"):
            metrics = data[(year, period)]

            if period == "Q1":
                quarter = 1
            elif period == "H1":
                quarter = 2
            else:
                quarter = 3

            output.append({
                "종목코드": stock["srtnCd"],
                "종목명": stock["itmsNm"],
                "시장": stock["mrktCtg"],
                "연도": year,
                "분기": quarter,
                "재무제표": basis,
                "매출(원)": metrics["sales"],
                "영업이익(원)": metrics["profit"],
                "누적매출(원)": metrics["sales_cumulative"],
                "누적영업이익(원)": metrics["profit_cumulative"],
                "통화": metrics["currency"],
                "매출계정": metrics["sales_account"],
                "영업이익계정": metrics["profit_account"],
                "공시상태": "수집완료"
            })

    return {
        "종목코드": stock["srtnCd"],
        "종목명": stock["itmsNm"],
        "상태": "수집완료",
        "재무제표": basis
    }, output


# ============================================================
# 17. 분기 데이터 분석 및 전년 동기 비교
# ============================================================

def analyze_quarterly(rows):
    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)

    if df.empty:
        return df

    df["매출(억원)"] = df["매출(원)"] / 1e8
    df["영업이익(억원)"] = df["영업이익(원)"] / 1e8

    df["누적매출(억원)"] = df["누적매출(원)"] / 1e8
    df["누적영업이익(억원)"] = df["누적영업이익(원)"] / 1e8

    lookup = {}

    for _, row in df.iterrows():
        key = (
            str(row["종목코드"]),
            int(row["연도"]),
            int(row["분기"])
        )

        lookup[key] = row

    yoy_sales = []
    yoy_profit = []

    for _, row in df.iterrows():
        previous_key = (
            str(row["종목코드"]),
            int(row["연도"]) - 1,
            int(row["분기"])
        )

        previous = lookup.get(previous_key)

        if previous is None:
            yoy_sales.append(None)
            yoy_profit.append(None)
            continue

        previous_sales = get_number(
            previous["매출(원)"]
        )

        previous_profit = get_number(
            previous["영업이익(원)"]
        )

        current_sales = get_number(
            row["매출(원)"]
        )

        current_profit = get_number(
            row["영업이익(원)"]
        )

        yoy_sales.append(
            round(
                (current_sales / previous_sales - 1) * 100,
                2
            ) if previous_sales and previous_sales > 0 else None
        )

        yoy_profit.append(
            round(
                (current_profit / previous_profit - 1) * 100,
                2
            ) if previous_profit and previous_profit > 0 else None
        )

    df["매출 전년동기 증가율(%)"] = yoy_sales
    df["영업이익 전년동기 증가율(%)"] = yoy_profit

    # 9개월 누적 비교
    cumulative_lookup = {}

    for _, row in df.iterrows():
        if int(row["분기"]) == 3:
            cumulative_lookup[
                (str(row["종목코드"]), int(row["연도"]))
            ] = row

    cumulative_growth = []

    for _, row in df.iterrows():
        if int(row["분기"]) != 3:
            cumulative_growth.append(None)
            continue

        previous = cumulative_lookup.get(
            (
                str(row["종목코드"]),
                int(row["연도"]) - 1
            )
        )

        if previous is None:
            cumulative_growth.append(None)
            continue

        old = get_number(
            previous["누적매출(원)"]
        )

        new = get_number(
            row["누적매출(원)"]
        )

        cumulative_growth.append(
            round((new / old - 1) * 100, 2)
            if old and old > 0 and new is not None
            else None
        )

    df["9개월 누적 매출 증가율(%)"] = cumulative_growth

    return df


# ============================================================
# 18. 연간 기업별 수집
# ============================================================

def collect_company(stock, years, existing=None):
    existing = existing or {}

    financials = dict(
        existing.get("financials", {})
    )

    errors = []

    for year in years:
        key = str(year)

        if key in financials:
            continue

        try:
            rows = get_company_financial(
                stock["crno"],
                year
            )

            financials[key] = {
                "status": "success" if rows else "no_data",
                "data": extract_financial(rows)
            }

        except FatalAPIError:
            raise

        except Exception as error:
            errors.append({
                "종목명": stock["itmsNm"],
                "종목코드": str(stock["srtnCd"]),
                "연도": year,
                "상태": "API 오류",
                "오류": clean_error(error, FIN_KEY)
            })

    return stock, financials, errors


# ============================================================
# 19. 연간 종목 분석
# ============================================================

def analyze_company(stock, financials, years):
    for year in years:
        item = financials.get(str(year))

        if not isinstance(item, dict):
            return None

        if item.get("status") != "success":
            return None

    # 3개년 모두 연결이면 연결 사용
    # 아니면 3개년 모두 별도인 경우만 별도 사용
    for basis in ("연결", "별도"):
        if all(
            isinstance(
                financials[str(y)]["data"].get(basis),
                dict
            )
            for y in years
        ):
            selected_basis = basis
            break
    else:
        return None

    rows = [
        financials[str(y)]["data"][selected_basis]
        for y in years
    ]

    sales = [get_number(x.get("sales")) for x in rows]
    profits = [get_number(x.get("profit")) for x in rows]

    if any(x is None for x in sales + profits):
        return None

    if any(x <= 0 for x in sales):
        return None

    if not sales[0] < sales[1] < sales[2]:
        return None

    if not all(x > 0 for x in profits):
        return None

    result = {
        "종목명": stock["itmsNm"],
        "종목코드": str(stock["srtnCd"]),
        "시장": stock["mrktCtg"],
        "재무제표": selected_basis
    }

    for index, year in enumerate(years):
        result[f"{year} 매출(억원)"] = round(
            sales[index] / 1e8, 2
        )

        result[f"{year} 영업이익(억원)"] = round(
            profits[index] / 1e8, 2
        )

    result["최근 매출 증가율(%)"] = round(
        (sales[2] / sales[1] - 1) * 100,
        2
    )

    result["3년 누적 매출 증가율(%)"] = round(
        (sales[2] / sales[0] - 1) * 100,
        2
    )

    return result


# ============================================================
# 20. 연간 체크포인트
# ============================================================

def checkpoint_file(run_key):
    return RESULT_DIR / f"checkpoint_{run_key}.jsonl"


def save_checkpoint(path, run_key, stock, financials):
    record = {
        "run_key": run_key,
        "code": str(stock["srtnCd"]),
        "financials": financials,
        "updated_at": datetime.now(KST).isoformat()
    }

    with checkpoint_lock:
        with open(path, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(record, ensure_ascii=False) + "\n"
            )
            f.flush()


def load_checkpoint(path, run_key):
    cached = {}

    if not path.exists():
        return cached

    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            try:
                record = json.loads(line)

                if record.get("run_key") == run_key:
                    cached[str(record["code"])] = record

            except Exception:
                continue

    return cached


# ============================================================
# 21. 연간 결과 저장
# ============================================================

def save_annual_results(
    results,
    errors,
    years,
    market,
    total,
    completed,
    status
):
    df = pd.DataFrame(results)

    if not df.empty:
        df = df.drop_duplicates(
            subset=["종목코드"],
            keep="last"
        )

        df = df.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

    atomic_csv("latest.csv", df)

    atomic_json(
        "latest.json",
        df.to_dict(orient="records")
    )

    error_df = pd.DataFrame(errors)

    atomic_csv("errors.csv", error_df)

    atomic_json(
        "annual_run_info.json",
        {
            "status": status,
            "updated_at": datetime.now(KST).isoformat(),
            "years": years,
            "market": market,
            "total_stocks": total,
            "completed_stocks": completed,
            "matched_stocks": len(df),
            "error_count": len(error_df),
            "workers": MAX_WORKERS,
            "request_interval": REQUEST_INTERVAL
        }
    )


# ============================================================
# 22. 연간 검색 실행
# ============================================================

def run_annual(end_year, market, resume):
    years = [
        end_year - 2,
        end_year - 1,
        end_year
    ]

    run_key = f"{market}_{end_year}"
    ckpt = checkpoint_file(run_key)

    stocks = get_krx_stocks()

    if market != "ALL":
        stocks = stocks[
            stocks["mrktCtg"] == market
        ]

    stocks = stocks.reset_index(drop=True)

    total = len(stocks)

    if total == 0:
        raise RuntimeError("검색 대상 종목 없음")

    if not resume and ckpt.exists():
        ckpt.unlink()

    cached = load_checkpoint(
        ckpt,
        run_key
    )

    results = {}
    errors_by_code = {}

    pending = []

    for _, row in stocks.iterrows():
        stock = row.to_dict()
        code = str(stock["srtnCd"])

        record = cached.get(code)

        if record is None:
            pending.append((stock, None))
            continue

        financials = record.get("financials", {})

        for year in years:
            if str(year) not in financials:
                break
        else:
            result = analyze_company(
                stock,
                financials,
                years
            )

            if result:
                results[code] = result

            continue

        pending.append((stock, record))

    completed = total - len(pending)

    log(f"연간 검색 대상: {total:,}")
    log(f"기존 완료: {completed:,}")
    log(f"신규 검색: {len(pending):,}")

    progress = 0

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {
            executor.submit(
                collect_company,
                stock,
                years,
                record
            ): stock
            for stock, record in pending
        }

        for future in as_completed(futures):
            stock = futures[future]
            code = str(stock["srtnCd"])

            try:
                stock, financials, company_errors = future.result()

                save_checkpoint(
                    ckpt,
                    run_key,
                    stock,
                    financials
                )

                result = analyze_company(
                    stock,
                    financials,
                    years
                )

                if result:
                    results[code] = result
                else:
                    results.pop(code, None)

                if company_errors:
                    errors_by_code[code] = company_errors
                else:
                    errors_by_code.pop(code, None)

            except FatalAPIError:
                raise

            except Exception as error:
                errors_by_code[code] = [{
                    "종목명": stock["itmsNm"],
                    "종목코드": code,
                    "상태": "API 오류",
                    "오류": clean_error(error, FIN_KEY)
                }]

            progress += 1

            if (
                progress % SAVE_INTERVAL == 0
                or progress == len(pending)
            ):
                all_errors = [
                    item
                    for values in errors_by_code.values()
                    for item in values
                ]

                save_annual_results(
                    list(results.values()),
                    all_errors,
                    years,
                    market,
                    total,
                    completed + progress,
                    "running"
                )

                log(
                    f"연간 진행 "
                    f"{completed + progress:,}/{total:,} "
                    f"· 충족 {len(results):,}"
                )

    all_errors = [
        item
        for values in errors_by_code.values()
        for item in values
    ]

    status = "success" if not all_errors else "partial"

    save_annual_results(
        list(results.values()),
        all_errors,
        years,
        market,
        total,
        total,
        status
    )

    log(
        f"연간 검색 완료 · "
        f"조건 충족 {len(results):,} · "
        f"오류 {len(all_errors):,}"
    )


# ============================================================
# 23. 분기 검색 실행
# ============================================================

def run_quarterly(years, market):
    if not DART_KEY:
        raise FatalAPIError(
            "분기 검색에는 DART_API_KEY가 필요합니다."
        )

    stocks = get_krx_stocks()

    if market != "ALL":
        stocks = stocks[
            stocks["mrktCtg"] == market
        ]

    stocks = attach_dart_codes(stocks)

    total = len(stocks)

    matched = []
    detail_rows = []
    errors = []

    log(
        f"DART 분기 검색 시작 · "
        f"대상 {total:,}개 · 연도 {years}"
    )

    # DART 요청량을 고려해 기업 단위 순차 처리
    for index, (_, row) in enumerate(
        stocks.iterrows(),
        start=1
    ):
        stock = row.to_dict()

        try:
            status, rows = collect_dart_company(
                stock,
                years
            )

            if rows:
                detail_rows.extend(rows)

            if status["상태"] != "수집완료":
                errors.append(status)

        except FatalAPIError:
            raise

        except Exception as error:
            errors.append({
                "종목코드": stock["srtnCd"],
                "종목명": stock["itmsNm"],
                "상태": "API 오류",
                "오류": clean_error(error, DART_KEY)
            })

        if index % SAVE_INTERVAL == 0 or index == total:
            detail_df = analyze_quarterly(detail_rows)

            atomic_csv(
                "quarterly.csv",
                detail_df
            )

            atomic_csv(
                "quarterly_errors.csv",
                pd.DataFrame(errors)
            )

            atomic_json(
                "quarterly_run_info.json",
                {
                    "status": "running",
                    "years": years,
                    "market": market,
                    "total_stocks": total,
                    "completed_stocks": index,
                    "data_rows": len(detail_rows),
                    "error_count": len(errors),
                    "updated_at": datetime.now(KST).isoformat()
                }
            )

            log(
                f"DART 진행 {index:,}/{total:,} "
                f"· 데이터 {len(detail_rows):,}행 "
                f"· 오류 {len(errors):,}"
            )

    detail_df = analyze_quarterly(detail_rows)

    # 2026년 9개월 누적 성장 종목 목록
    if not detail_df.empty:
        q3 = detail_df[
            (detail_df["연도"] == max(years))
            & (detail_df["분기"] == 3)
        ].copy()

        q3 = q3.sort_values(
            "9개월 누적 매출 증가율(%)",
            ascending=False,
            na_position="last"
        )

        atomic_csv(
            "quarterly_top.csv",
            q3
        )

    atomic_csv(
        "quarterly.csv",
        detail_df
    )

    atomic_csv(
        "quarterly_errors.csv",
        pd.DataFrame(errors)
    )

    atomic_json(
        "quarterly_run_info.json",
        {
            "status": "success" if not errors else "partial",
            "years": years,
            "market": market,
            "total_stocks": total,
            "completed_stocks": total,
            "data_rows": len(detail_df),
            "error_count": len(errors),
            "updated_at": datetime.now(KST).isoformat()
        }
    )

    log(
        f"DART 분기 검색 완료 · "
        f"수집 {len(detail_df):,}행 · "
        f"오류 {len(errors):,}건"
    )


# ============================================================
# 24. 메인
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="국내 주식 재무 스크리너 9.0"
    )

    parser.add_argument(
        "--end-year",
        type=int,
        default=2025
    )

    parser.add_argument(
        "--market",
        choices=["ALL", "KOSPI", "KOSDAQ"],
        default="ALL"
    )

    parser.add_argument(
        "--resume",
        action="store_true"
    )

    parser.add_argument(
        "--quarterly",
        action="store_true"
    )

    parser.add_argument(
        "--quarterly-years",
        type=str,
        default="2025,2026"
    )

    args = parser.parse_args()

    log("====================================")
    log("KOREA STOCK SCREENER 9.0")
    log(f"시장: {args.market}")
    log(f"연간 종료연도: {args.end_year}")
    log(f"동시 조회: {MAX_WORKERS}")
    log(f"요청 간격: {REQUEST_INTERVAL}")
    log(f"분기 검색: {args.quarterly}")
    log("====================================")

    if not FIN_KEY or not KRX_KEY:
        raise FatalAPIError(
            "FIN_API_KEY 또는 KRX_API_KEY가 없습니다."
        )

    run_annual(
        args.end_year,
        args.market,
        args.resume
    )

    if args.quarterly:
        years = [
            int(x.strip())
            for x in args.quarterly_years.split(",")
            if x.strip()
        ]

        if len(years) != 2 or years[0] >= years[1]:
            raise ValueError(
                "--quarterly-years는 "
                "예: 2025,2026 형식이어야 합니다."
            )

        run_quarterly(
            years,
            args.market
        )

    log("모든 검색 작업 종료")


# ============================================================
# 25. 실행
# ============================================================

if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        message = clean_error(
            error,
            FIN_KEY
        )

        message = clean_error(
            message,
            KRX_KEY
        )

        message = clean_error(
            message,
            DART_KEY
        )

        log("검색 실패: " + message)

        atomic_json(
            "failure.json",
            {
                "status": "failed",
                "completed_at": datetime.now(KST).isoformat(),
                "error": message
            }
        )

        raise
