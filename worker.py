
import os
import re
import io
import json
import time
import random
import zipfile
import threading
import argparse
import xml.etree.ElementTree as ET

from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd


# =========================================================
# 1. 기본 설정
# =========================================================

VERSION = "9.0"

FIN_URL = (
    "https://apis.data.go.kr/1160100/service/"
    "GetFinaStatInfoService_V2/getSummFinaStat_V2"
)

KRX_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetKrxListedInfoService_V2/getItemInfo_V2"
)

DART_BASE_URL = "https://opendart.fss.or.kr/api"

FIN_KEY = os.getenv("FIN_API_KEY", "").strip()
KRX_KEY = os.getenv("KRX_API_KEY", "").strip()
DART_KEY = os.getenv("DART_API_KEY", "").strip()

MAX_WORKERS = 3
PAGE_SIZE = 1000

REQUEST_INTERVAL = 1.0

MAX_RETRIES = 8
RETRY_BASE_DELAY = 5
RETRY_MAX_DELAY = 180

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60

SAVE_INTERVAL = 10

RESULT_DIR = Path("results")
RESULT_DIR.mkdir(parents=True, exist_ok=True)

DART_CACHE_DIR = RESULT_DIR / "dart_cache"
DART_CACHE_DIR.mkdir(parents=True, exist_ok=True)

KST = timezone(timedelta(hours=9))

thread_local = threading.local()

rate_lock = threading.Lock()
checkpoint_lock = threading.Lock()

last_request_time = 0.0
cooldown_until = 0.0


# =========================================================
# 2. 예외
# =========================================================

class FatalAPIError(Exception):
    pass


class RateLimitError(Exception):
    pass


class NoFinancialData(Exception):
    pass


# =========================================================
# 3. 로그
# =========================================================

def log(message):

    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")

    print(
        f"[{now}] {message}",
        flush=True
    )


# =========================================================
# 4. 안전한 JSON 저장
# =========================================================

def atomic_json(filename, data):

    path = Path(filename)

    if not path.is_absolute():
        path = RESULT_DIR / path

    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp = path.with_name(
        path.name + ".tmp"
    )

    try:

        with open(
            temp,
            "w",
            encoding="utf-8"
        ) as f:

            json.dump(
                data,
                f,
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
                default=str
            )

            f.flush()
            os.fsync(f.fileno())

        os.replace(temp, path)

    except Exception:

        if temp.exists():

            try:
                temp.unlink()
            except OSError:
                pass

        raise


# =========================================================
# 5. 안전한 CSV 저장
# =========================================================

def atomic_csv(filename, df):

    path = Path(filename)

    if not path.is_absolute():
        path = RESULT_DIR / path

    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp = path.with_name(
        path.stem + ".tmp.csv"
    )

    try:

        df.to_csv(
            temp,
            index=False,
            encoding="utf-8-sig"
        )

        os.replace(temp, path)

    except Exception:

        if temp.exists():

            try:
                temp.unlink()
            except OSError:
                pass

        raise


# =========================================================
# 6. 오류 메시지 보안 처리
# =========================================================

def clean_error(error, key=None):

    message = str(error)

    for secret in (
        FIN_KEY,
        KRX_KEY,
        DART_KEY,
        key or ""
    ):

        if secret:
            message = message.replace(
                secret,
                "***"
            )

    message = re.sub(
        r"serviceKey=[^&\s]+",
        "serviceKey=***",
        message
    )

    message = re.sub(
        r"crtfc_key=[^&\s]+",
        "crtfc_key=***",
        message
    )

    return message[:1500]


# =========================================================
# 7. HTTP 세션
# =========================================================

def get_session():

    if not hasattr(thread_local, "session"):

        session = requests.Session()

        session.headers.update({
            "User-Agent": "KoreaStockScreener/9.0",
            "Accept": "application/json"
        })

        thread_local.session = session

    return thread_local.session


# =========================================================
# 8. 전역 API 호출 제한
# =========================================================

def wait_for_rate_limit():

    global last_request_time

    with rate_lock:

        now = time.monotonic()

        if cooldown_until > now:

            time.sleep(
                cooldown_until - now
            )

        now = time.monotonic()

        wait = REQUEST_INTERVAL - (
            now - last_request_time
        )

        if wait > 0:
            time.sleep(wait)

        last_request_time = time.monotonic()


def activate_cooldown(seconds):

    global cooldown_until

    with rate_lock:

        cooldown_until = max(
            cooldown_until,
            time.monotonic() + seconds
        )


# =========================================================
# 9. API 응답 분석
# =========================================================

def parse_response(data):

    if not isinstance(data, dict):

        raise RuntimeError(
            "API 응답 형식 오류"
        )

    service_error = data.get(
        "OpenAPI_ServiceResponse"
    )

    if isinstance(service_error, dict):

        header = service_error.get(
            "cmmMsgHeader",
            {}
        )

        code = str(
            header.get(
                "returnReasonCode",
                ""
            )
        )

        message = (
            str(header.get("errMsg", ""))
            + " "
            + str(header.get("returnAuthMsg", ""))
        )

        raise FatalAPIError(
            f"API 인증 또는 서비스 오류 {code}: {message}"
        )

    response = data.get(
        "response",
        data
    )

    if not isinstance(response, dict):

        raise RuntimeError(
            "response 데이터 오류"
        )

    header = response.get(
        "header",
        {}
    )

    if isinstance(header, dict):

        code = str(
            header.get("resultCode", "00")
        )

        message = str(
            header.get("resultMsg", "")
        )

        if code not in ("00", "0"):

            raise RuntimeError(
                f"API 오류 {code}: {message}"
            )

    body = response.get(
        "body",
        {}
    )

    if not isinstance(body, dict):
        return [], 0

    items = body.get(
        "items",
        {}
    )

    if not isinstance(items, dict):

        return [], int(
            body.get("totalCount", 0) or 0
        )

    rows = items.get(
        "item",
        []
    )

    if isinstance(rows, dict):
        rows = [rows]

    if not isinstance(rows, list):
        rows = []

    total = int(
        body.get("totalCount", 0) or 0
    )

    return rows, total


# =========================================================
# 10. 공통 API 요청
# =========================================================

def request_api(
    url,
    key,
    params=None,
    api_name="API"
):

    if not key:

        raise FatalAPIError(
            f"{api_name}: 인증키가 없습니다."
        )

    query = {
        **(params or {}),
        "serviceKey": key,
        "resultType": "json"
    }

    session = get_session()

    last_error = None

    for attempt in range(MAX_RETRIES + 1):

        try:

            wait_for_rate_limit()

            response = session.get(
                url,
                params=query,
                timeout=(
                    CONNECT_TIMEOUT,
                    READ_TIMEOUT
                )
            )

            if response.status_code in (401, 403):

                raise FatalAPIError(
                    f"{api_name} HTTP "
                    f"{response.status_code}"
                )

            if response.status_code == 429:

                raise RateLimitError(
                    f"{api_name} HTTP 429"
                )

            if response.status_code >= 500:

                raise RuntimeError(
                    f"{api_name} 서버 오류 "
                    f"{response.status_code}"
                )

            if response.status_code >= 400:

                raise FatalAPIError(
                    f"{api_name} HTTP "
                    f"{response.status_code}"
                )

            data = response.json()

            parse_response(data)

            return data

        except FatalAPIError:
            raise

        except Exception as error:

            last_error = error

            if attempt >= MAX_RETRIES:
                break

            if isinstance(error, RateLimitError):

                delay = min(
                    RETRY_BASE_DELAY * (2 ** attempt),
                    RETRY_MAX_DELAY
                )

                activate_cooldown(delay)

            else:

                delay = min(
                    2 ** attempt,
                    30
                )

            delay += random.uniform(0, 3)

            log(
                f"{api_name} 재시도 "
                f"{attempt + 1}/{MAX_RETRIES} "
                f"· {delay:.1f}초 대기"
            )

            time.sleep(delay)

    raise RuntimeError(
        clean_error(last_error, key)
    )


# =========================================================
# 11. KRX 상장종목 페이지 조회
# =========================================================

def fetch_krx_pages(bas_dt):

    all_rows = []

    page = 1

    while True:

        params = {
            "basDt": bas_dt,
            "pageNo": page,
            "numOfRows": PAGE_SIZE
        }

        data = request_api(
            KRX_URL,
            KRX_KEY,
            params,
            "KRX"
        )

        rows, total = parse_response(data)

        if not rows:
            break

        all_rows.extend(rows)

        log(
            f"KRX 페이지 {page}: "
            f"{len(all_rows):,}/{total:,}"
        )

        if total and len(all_rows) >= total:
            break

        if len(rows) < PAGE_SIZE:
            break

        page += 1

        if page > 100:

            raise RuntimeError(
                "KRX 페이지 초과"
            )

    return all_rows


# =========================================================
# 12. KRX 상장종목 조회
# =========================================================

def get_krx_stocks():

    from datetime import date, timedelta

    log("KRX 상장종목 조회 시작")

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
                    f"{len(rows):,}건"
                )

                break

        except FatalAPIError:
            raise

        except Exception as error:

            log(
                "KRX 조회 실패: "
                + clean_error(error, KRX_KEY)
            )

    if not rows:

        raise RuntimeError(
            "KRX 종목 조회 실패"
        )

    df = pd.DataFrame(rows)

    required = [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno"
    ]

    missing = [
        col for col in required
        if col not in df.columns
    ]

    if missing:

        raise RuntimeError(
            "KRX 필드 누락: "
            + ", ".join(missing)
        )

    df = df.dropna(
        subset=required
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

    df = df[
        df["mrktCtg"].isin([
            "KOSPI",
            "KOSDAQ"
        ])
    ]

    df = df[
        df["crno"].str.fullmatch(
            r"\d{13}",
            na=False
        )
    ]

    df = df.drop_duplicates(
        subset=["srtnCd"],
        keep="last"
    )

    return df.reset_index(drop=True)


# =========================================================
# 13. 금융위원회 재무정보 페이지 조회
# =========================================================

def get_company_financial(crno, year):

    params = {
        "crno": str(crno),
        "bizYear": str(year),
        "pageNo": 1,
        "numOfRows": PAGE_SIZE
    }

    data = request_api(
        FIN_URL,
        FIN_KEY,
        params,
        "FIN"
    )

    rows, total = parse_response(data)

    page = 2

    while len(rows) < total:

        next_params = {
            **params,
            "pageNo": page
        }

        next_data = request_api(
            FIN_URL,
            FIN_KEY,
            next_params,
            "FIN"
        )

        next_rows, _ = parse_response(
            next_data
        )

        if not next_rows:
            break

        rows.extend(next_rows)

        page += 1

        if page > 100:

            raise RuntimeError(
                "재무정보 페이지 초과"
            )

    return rows


# =========================================================
# 14. 숫자 변환
# =========================================================

def get_number(value):

    if value is None:
        return None

    try:

        value = (
            str(value)
            .replace(",", "")
            .strip()
        )

        if value.lower() in (
            "",
            "-",
            "none",
            "nan",
            "null"
        ):
            return None

        number = float(value)

        if not pd.notna(number):
            return None

        if number in (float("inf"), float("-inf")):
            return None

        return number

    except (ValueError, TypeError):

        return None


# =========================================================
# 15. 재무제표 기준 확인
# =========================================================

def get_basis(row):

    code = str(
        row.get("fnclDcd", "")
    ).strip().upper()

    name = str(
        row.get("fnclDcdNm", "")
    ).strip()

    if "연결" in name:
        return "연결"

    if "별도" in name:
        return "별도"

    if "CONSOLIDATED" in code:
        return "연결"

    if "SEPARATE" in code:
        return "별도"

    return None


# =========================================================
# 16. 연간 재무정보 추출
# =========================================================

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

        # 같은 기준의 데이터가 중복되면 임의 덮어쓰기 금지
        candidate = {
            "sales": sales,
            "profit": profit
        }

        if basis not in result:

            result[basis] = candidate

    return result


# =========================================================
# 17. 체크포인트
# =========================================================

def checkpoint_file(run_key):

    return (
        RESULT_DIR
        / f"checkpoint_{run_key}.jsonl"
    )


def save_checkpoint(
    path,
    run_key,
    stock,
    financials
):

    record = {
        "run_key": run_key,
        "code": str(stock["srtnCd"]),
        "stock": stock,
        "financials": financials,
        "updated_at": datetime.now(KST).isoformat()
    }

    with checkpoint_lock:

        with open(
            path,
            "a",
            encoding="utf-8"
        ) as f:

            f.write(
                json.dumps(
                    record,
                    ensure_ascii=False,
                    allow_nan=False,
                    default=str
                ) + "\n"
            )

            f.flush()
            os.fsync(f.fileno())


def load_checkpoint(path, run_key):

    cached = {}

    if not path.exists():
        return cached

    with open(
        path,
        "r",
        encoding="utf-8"
    ) as f:

        for line in f:

            try:

                record = json.loads(line)

                if record.get("run_key") != run_key:
                    continue

                code = str(
                    record["code"]
                )

                cached[code] = record

            except Exception:
                continue

    return cached


# =========================================================
# 18. 기업별 연간 재무정보 수집
# =========================================================

def collect_company(
    stock,
    years,
    existing=None
):

    existing = existing or {}

    financials = dict(
        existing.get("financials", {})
    )

    errors = []

    no_data = []

    for year in years:

        year_key = str(year)

        if year_key in financials:
            continue

        try:

            rows = get_company_financial(
                stock["crno"],
                year
            )

            extracted = extract_financial(rows)

            financials[year_key] = extracted

            if not extracted:

                no_data.append({
                    "종목명": stock["itmsNm"],
                    "종목코드": str(stock["srtnCd"]),
                    "연도": year,
                    "사유": "재무정보 없음 또는 필수 계정 누락"
                })

        except FatalAPIError:
            raise

        except Exception as error:

            errors.append({
                "종목명": stock["itmsNm"],
                "종목코드": str(stock["srtnCd"]),
                "연도": year,
                "오류": clean_error(error, FIN_KEY)
            })

            if "429" in str(error):
                break

    return (
        stock,
        financials,
        errors,
        no_data
    )


# =========================================================
# 19. 동일 재무제표 기준 분석
# =========================================================

def analyze_company(
    stock,
    financials,
    years
):

    try:

        for year in years:

            year_data = financials.get(
                str(year)
            )

            if not isinstance(year_data, dict):
                return None

        # 3개 연도 모두 연결이면 연결 사용
        if all(
            "연결" in financials[str(y)]
            for y in years
        ):

            basis = "연결"

        # 연결이 불가능한 경우에만 별도 사용
        elif all(
            "별도" in financials[str(y)]
            for y in years
        ):

            basis = "별도"

        else:

            return None

        rows = [
            financials[str(y)][basis]
            for y in years
        ]

        sales = [
            get_number(row.get("sales"))
            for row in rows
        ]

        profits = [
            get_number(row.get("profit"))
            for row in rows
        ]

        if any(v is None for v in sales):
            return None

        if any(v is None for v in profits):
            return None

        if any(v <= 0 for v in sales):
            return None

        # 3개년 연속 매출 증가
        if not (
            sales[0] < sales[1] < sales[2]
        ):
            return None

        # 3개년 영업이익 흑자
        if not all(
            value > 0 for value in profits
        ):
            return None

        result = {
            "종목명": stock["itmsNm"],
            "종목코드": str(stock["srtnCd"]),
            "시장": stock["mrktCtg"],
            "재무제표": basis
        }

        for index, year in enumerate(years):

            result[f"{year} 매출(억원)"] = round(
                sales[index] / 1e8,
                2
            )

            result[f"{year} 영업이익(억원)"] = round(
                profits[index] / 1e8,
                2
            )

            result[f"{year} 영업이익률(%)"] = round(
                profits[index] / sales[index] * 100,
                2
            )

        result["최근 매출 증가율(%)"] = round(
            (sales[2] / sales[1] - 1) * 100,
            2
        )

        result["3년 누적 매출 증가율(%)"] = round(
            (sales[2] / sales[0] - 1) * 100,
            2
        )

        result["최근 영업이익 증가율(%)"] = round(
            (profits[2] / profits[1] - 1) * 100,
            2
        ) if profits[1] != 0 else None

        return result

    except (
        ZeroDivisionError,
        KeyError,
        TypeError,
        ValueError
    ):

        return None


# =========================================================
# 20. DART 기업코드 조회
# =========================================================

def get_dart_corp_codes():

    if not DART_KEY:
        return {}

    cache_path = (
        RESULT_DIR / "corp_code.json"
    )

    if cache_path.exists():

        try:

            with open(
                cache_path,
                "r",
                encoding="utf-8"
            ) as f:

                cache = json.load(f)

            if cache.get("status") == "success":

                log("DART 기업코드 캐시 사용")

                return cache.get("codes", {})

        except Exception:
            pass

    log("DART 기업코드 다운로드 시작")

    url = (
        f"{DART_BASE_URL}/corpCode.xml"
    )

    session = get_session()

    last_error = None

    for attempt in range(MAX_RETRIES + 1):

        try:

            wait_for_rate_limit()

            response = session.get(
                url,
                params={
                    "crtfc_key": DART_KEY
                },
                timeout=(
                    CONNECT_TIMEOUT,
                    READ_TIMEOUT
                )
            )

            if response.status_code == 429:
                raise RateLimitError("DART HTTP 429")

            response.raise_for_status()

            with zipfile.ZipFile(
                io.BytesIO(response.content)
            ) as archive:

                xml_data = archive.read(
                    "CORPCODE.xml"
                )

            root = ET.fromstring(xml_data)

            codes = {}

            for item in root.findall("list"):

                stock_code = (
                    item.findtext("stock_code") or ""
                ).strip()

                corp_code = (
                    item.findtext("corp_code") or ""
                ).strip()

                if (
                    re.fullmatch(r"\d{6}", stock_code)
                    and re.fullmatch(r"\d{8}", corp_code)
                ):

                    codes[stock_code] = corp_code

            if not codes:

                raise RuntimeError(
                    "DART 기업코드 데이터가 비어 있습니다."
                )

            atomic_json(
                "corp_code.json",
                {
                    "status": "success",
                    "codes": codes,
                    "updated_at": datetime.now(KST).isoformat()
                }
            )

            log(
                f"DART 기업코드 확보: {len(codes):,}개"
            )

            return codes

        except Exception as error:

            last_error = error

            if attempt >= MAX_RETRIES:
                break

            delay = min(
                2 ** attempt,
                60
            ) + random.uniform(0, 3)

            time.sleep(delay)

    raise RuntimeError(
        clean_error(last_error, DART_KEY)
    )


# =========================================================
# 21. DART 분기 재무제표 API
# =========================================================

def get_dart_report(
    corp_code,
    year,
    reprt_code,
    fs_div
):

    params = {
        "crtfc_key": DART_KEY,
        "corp_code": corp_code,
        "bsns_year": str(year),
        "reprt_code": reprt_code,
        "fs_div": fs_div
    }

    url = (
        f"{DART_BASE_URL}/fnlttSinglAcntAll.json"
    )

    session = get_session()

    last_error = None

    for attempt in range(MAX_RETRIES + 1):

        try:

            wait_for_rate_limit()

            response = session.get(
                url,
                params=params,
                timeout=(
                    CONNECT_TIMEOUT,
                    READ_TIMEOUT
                )
            )

            if response.status_code == 429:
                raise RateLimitError("DART HTTP 429")

            if response.status_code in (401, 403):
                raise FatalAPIError("DART 인증 오류")

            response.raise_for_status()

            data = response.json()

            status = str(
                data.get("status", "")
            )

            if status == "000":
                return data.get("list", [])

            if status in ("013",):
                return []

            if status in ("020", "021", "100", "101", "800"):

                raise FatalAPIError(
                    f"DART API 오류 {status}: "
                    f"{data.get('message', '')}"
                )

            raise RuntimeError(
                f"DART API 오류 {status}: "
                f"{data.get('message', '')}"
            )

        except FatalAPIError:
            raise

        except Exception as error:

            last_error = error

            if attempt >= MAX_RETRIES:
                break

            if isinstance(error, RateLimitError):

                delay = min(
                    RETRY_BASE_DELAY * (2 ** attempt),
                    RETRY_MAX_DELAY
                )

                activate_cooldown(delay)

            else:

                delay = min(
                    2 ** attempt,
                    30
                )

            delay += random.uniform(0, 3)

            log(
                f"DART 재시도 "
                f"{attempt + 1}/{MAX_RETRIES}"
            )

            time.sleep(delay)

    raise RuntimeError(
        clean_error(last_error, DART_KEY)
    )


# =========================================================
# 22. DART 매출 및 영업이익 계정 추출
# =========================================================

def extract_dart_metrics(rows):

    sales_ids = {
        "ifrs-full_Revenue",
        "ifrs_Revenue",
        "Revenue"
    }

    profit_ids = {
        "ifrs-full_ProfitLossFromOperatingActivities",
        "dart_OperatingIncomeLoss",
        "OperatingIncomeLoss"
    }

    sales_names = {
        "매출액",
        "수익(매출액)",
        "영업수익"
    }

    profit_names = {
        "영업이익",
        "영업이익(손실)"
    }

    sales_candidates = []
    profit_candidates = []

    for row in rows:

        account_id = str(
            row.get("account_id", "")
        ).strip()

        account_nm = str(
            row.get("account_nm", "")
        ).strip()

        amount = get_number(
            row.get("thstrm_amount")
        )

        if amount is None:
            continue

        # 매출액 후보
        if (
            account_id in sales_ids
            or account_nm in sales_names
        ):

            sales_candidates.append(amount)

        # 영업이익 후보
        if (
            account_id in profit_ids
            or account_nm in profit_names
        ):

            profit_candidates.append(amount)

    # 계정 후보가 중복되면 임의 합산하지 않음
    if (
        len(sales_candidates) != 1
        or len(profit_candidates) != 1
    ):

        return None

    return {
        "sales": sales_candidates[0],
        "profit": profit_candidates[0]
    }


# =========================================================
# 23. DART 기업별 분기 데이터
# =========================================================

def collect_quarterly_company(
    stock,
    corp_codes,
    years
):

    code = str(stock["srtnCd"])

    corp_code = corp_codes.get(code)

    if not corp_code:

        return {
            "종목명": stock["itmsNm"],
            "종목코드": code,
            "시장": stock["mrktCtg"],
            "상태": "기업코드 없음",
            "재무제표": None
        }

    cache_path = (
        DART_CACHE_DIR / f"{code}.json"
    )

    if cache_path.exists():

        try:

            with open(
                cache_path,
                "r",
                encoding="utf-8"
            ) as f:

                cached = json.load(f)

            if (
                cached.get("status") == "success"
                and cached.get("years") == years
            ):

                return cached["result"]

        except Exception:
            pass

    errors = []

    # 11013 = 3분기보고서
    reprt_code = "11013"

    basis_result = {}

    for basis in ("CFS", "OFS"):

        year_metrics = {}

        valid = True

        for year in years:

            try:

                rows = get_dart_report(
                    corp_code,
                    year,
                    reprt_code,
                    basis
                )

                metrics = extract_dart_metrics(
                    rows
                )

                if metrics is None:

                    valid = False
                    break

                year_metrics[str(year)] = metrics

            except FatalAPIError:
                raise

            except Exception as error:

                errors.append(
                    clean_error(error, DART_KEY)
                )

                valid = False
                break

        if valid:

            basis_result = {
                "basis": (
                    "연결" if basis == "CFS"
                    else "별도"
                ),
                "metrics": year_metrics
            }

            break

    if basis_result:

        result = {
            "종목명": stock["itmsNm"],
            "종목코드": code,
            "시장": stock["mrktCtg"],
            "상태": "수집 완료",
            "재무제표": basis_result["basis"],
            "연도별": basis_result["metrics"],
            "오류": errors
        }

    else:

        result = {
            "종목명": stock["itmsNm"],
            "종목코드": code,
            "시장": stock["mrktCtg"],
            "상태": (
                "API 오류"
                if errors
                else "재무정보 없음 또는 계정 확인 필요"
            ),
            "재무제표": None,
            "연도별": {},
            "오류": errors
        }

    atomic_json(
        f"dart_cache/{code}.json",
        {
            "status": (
                "success"
                if basis_result
                else "no_data"
            ),
            "years": years,
            "result": result,
            "updated_at": datetime.now(KST).isoformat()
        }
    )

    return result


# =========================================================
# 24. 분기 결과 분석
# =========================================================

def analyze_quarterly_result(result, years):

    if result.get("상태") != "수집 완료":
        return None

    financials = result.get(
        "연도별",
        {}
    )

    try:

        old = financials[str(years[0])]
        new = financials[str(years[1])]

        old_sales = get_number(old["sales"])
        new_sales = get_number(new["sales"])

        old_profit = get_number(old["profit"])
        new_profit = get_number(new["profit"])

        if any(
            v is None
            for v in (
                old_sales,
                new_sales,
                old_profit,
                new_profit
            )
        ):
            return None

        if old_sales <= 0 or new_sales <= 0:
            return None

        row = {
            "종목명": result["종목명"],
            "종목코드": result["종목코드"],
            "시장": result["시장"],
            "재무제표": result["재무제표"],
            "비교기간": f"{years[0]}년 3분기 누적 vs {years[1]}년 3분기 누적",
            f"{years[0]}년 3분기 누적 매출(억원)": round(
                old_sales / 1e8, 2
            ),
            f"{years[1]}년 3분기 누적 매출(억원)": round(
                new_sales / 1e8, 2
            ),
            f"{years[0]}년 3분기 누적 영업이익(억원)": round(
                old_profit / 1e8, 2
            ),
            f"{years[1]}년 3분기 누적 영업이익(억원)": round(
                new_profit / 1e8, 2
            ),
            "3분기 누적 매출 증가율(%)": round(
                (new_sales / old_sales - 1) * 100, 2
            ),
            "3분기 누적 영업이익률(%)": round(
                new_profit / new_sales * 100, 2
            )
        }

        row["3분기 누적 영업이익 증가율(%)"] = (
            round(
                (new_profit / old_profit - 1) * 100,
                2
            )
            if old_profit != 0
            else None
        )

        return row

    except (
        KeyError,
        TypeError,
        ValueError,
        ZeroDivisionError
    ):

        return None


# =========================================================
# 25. 연간 결과 저장
# =========================================================

def save_results(
    results,
    errors,
    no_data,
    years,
    market,
    total,
    completed,
    status="running"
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

    atomic_csv(
        "latest.csv",
        df
    )

    atomic_json(
        "latest.json",
        df.to_dict(orient="records")
    )

    atomic_csv(
        "errors.csv",
        pd.DataFrame(errors)
    )

    atomic_csv(
        "no_data.csv",
        pd.DataFrame(no_data)
    )

    atomic_json(
        "run_info.json",
        {
            "version": VERSION,
            "status": status,
            "updated_at": datetime.now(KST).isoformat(),
            "years": years,
            "market": market,
            "total_stocks": total,
            "completed_stocks": completed,
            "matched_stocks": len(df),
            "error_count": len(errors),
            "no_data_count": len(no_data),
            "workers": MAX_WORKERS,
            "request_interval": REQUEST_INTERVAL
        }
    )


# =========================================================
# 26. 연간 검색
# =========================================================

def run_annual(args):

    years = [
        args.end_year - 2,
        args.end_year - 1,
        args.end_year
    ]

    run_key = (
        f"{args.market}_{args.end_year}"
    )

    ckpt = checkpoint_file(run_key)

    log("================================")
    log(f"국내 주식 스크리너 v{VERSION}")
    log(f"연간 검색: {years}")
    log(f"시장: {args.market}")
    log(f"동시 조회: {MAX_WORKERS}")
    log("================================")

    stocks = get_krx_stocks()

    if args.market != "ALL":

        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    stocks = stocks.reset_index(drop=True)

    total = len(stocks)

    if total == 0:

        raise RuntimeError(
            "검색 대상 종목이 없습니다."
        )

    log(f"검색 대상: {total:,}개")

    if not args.resume and ckpt.exists():

        ckpt.unlink()

        log("기존 체크포인트 초기화")

    cached = load_checkpoint(
        ckpt,
        run_key
    )

    results_by_code = {}
    errors_by_code = {}
    no_data_by_code = {}

    pending = []

    for _, row in stocks.iterrows():

        stock = row.to_dict()

        code = str(stock["srtnCd"])

        record = cached.get(code)

        if record is None:

            pending.append(
                (stock, None)
            )

            continue

        financials = record.get(
            "financials",
            {}
        )

        result = analyze_company(
            stock,
            financials,
            years
        )

        if result:
            results_by_code[code] = result

        missing = [
            str(year)
            for year in years
            if str(year) not in financials
        ]

        if missing:

            pending.append(
                (stock, record)
            )

        else:

            for year in years:

                if not financials.get(str(year)):

                    no_data_by_code[code] = [{
                        "종목명": stock["itmsNm"],
                        "종목코드": code,
                        "연도": year,
                        "사유": "재무정보 없음 또는 필수 계정 누락"
                    }]

    completed = total - len(pending)

    log(f"기존 수집 완료: {completed:,}개")
    log(f"신규 검색 대상: {len(pending):,}개")

    estimated_calls = sum(
        sum(
            1
            for year in years
            if (
                record is None
                or str(year) not in record.get(
                    "financials", {}
                )
            )
        )
        for _, record in pending
    )

    log(
        f"예상 재무정보 API 호출: {estimated_calls:,}회"
    )

    progress = 0

    futures = {}

    executor = ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    )

    try:

        for stock, record in pending:

            future = executor.submit(
                collect_company,
                stock,
                years,
                record
            )

            futures[future] = stock

        for future in as_completed(futures):

            stock = futures[future]

            code = str(stock["srtnCd"])

            try:

                (
                    stock,
                    financials,
                    company_errors,
                    company_no_data
                ) = future.result()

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

                    results_by_code[code] = result

                else:

                    results_by_code.pop(
                        code,
                        None
                    )

                if company_errors:

                    errors_by_code[code] = company_errors

                else:

                    errors_by_code.pop(
                        code,
                        None
                    )

                if company_no_data:

                    no_data_by_code[code] = company_no_data

                else:

                    no_data_by_code.pop(
                        code,
                        None
                    )

            except FatalAPIError:
                raise

            except Exception as error:

                errors_by_code[code] = [{
                    "종목명": stock["itmsNm"],
                    "종목코드": code,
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

                all_no_data = [
                    item
                    for values in no_data_by_code.values()
                    for item in values
                ]

                save_results(
                    list(results_by_code.values()),
                    all_errors,
                    all_no_data,
                    years,
                    args.market,
                    total,
                    completed + progress
                )

                log(
                    f"진행: {completed + progress:,}/{total:,}"
                    f" · 충족: {len(results_by_code):,}"
                    f" · 오류: {len(all_errors):,}"
                )

    except Exception:

        for future in futures:
            future.cancel()

        all_errors = [
            item
            for values in errors_by_code.values()
            for item in values
        ]

        all_no_data = [
            item
            for values in no_data_by_code.values()
            for item in values
        ]

        save_results(
            list(results_by_code.values()),
            all_errors,
            all_no_data,
            years,
            args.market,
            total,
            completed + progress,
            "interrupted"
        )

        raise

    finally:

        executor.shutdown(
            wait=True,
            cancel_futures=True
        )

    all_errors = [
        item
        for values in errors_by_code.values()
        for item in values
    ]

    all_no_data = [
        item
        for values in no_data_by_code.values()
        for item in values
    ]

    status = (
        "success"
        if not all_errors
        else "partial"
    )

    save_results(
        list(results_by_code.values()),
        all_errors,
        all_no_data,
        years,
        args.market,
        total,
        total,
        status
    )

    atomic_csv(
        "retry_list.csv",
        pd.DataFrame(all_errors)
    )

    log("================================")
    log("연간 검색 완료")
    log(f"대상: {total:,}")
    log(f"충족: {len(results_by_code):,}")
    log(f"오류: {len(all_errors):,}")
    log(f"재무정보 없음: {len(all_no_data):,}")
    log(f"상태: {status}")
    log("================================")


# =========================================================
# 27. 분기 검색
# =========================================================

def run_quarterly(args):

    if not DART_KEY:

        raise FatalAPIError(
            "분기 검색에는 DART_API_KEY가 필요합니다."
        )

    years = args.quarterly_years

    if len(years) != 2:

        raise ValueError(
            "분기 비교연도는 2개가 필요합니다."
        )

    log("================================")
    log("DART 3분기 누적 검색")
    log(f"비교연도: {years}")
    log("보고서: 3분기보고서")
    log("================================")

    stocks = get_krx_stocks()

    if args.market != "ALL":

        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    stocks = stocks.reset_index(drop=True)

    corp_codes = get_dart_corp_codes()

    total = len(stocks)

    results = []
    errors = []
    no_data = []

    progress = 0

    futures = {}

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        for _, row in stocks.iterrows():

            stock = row.to_dict()

            future = executor.submit(
                collect_quarterly_company,
                stock,
                corp_codes,
                years
            )

            futures[future] = stock

        for future in as_completed(futures):

            stock = futures[future]

            try:

                result = future.result()

                analyzed = analyze_quarterly_result(
                    result,
                    years
                )

                if analyzed:

                    results.append(analyzed)

                elif result.get("상태") == "API 오류":

                    errors.append({
                        "종목명": stock["itmsNm"],
                        "종목코드": stock["srtnCd"],
                        "오류": str(result.get("오류", "API 오류"))
                    })

                else:

                    no_data.append({
                        "종목명": stock["itmsNm"],
                        "종목코드": stock["srtnCd"],
                        "사유": result.get("상태")
                    })

            except FatalAPIError:
                raise

            except Exception as error:

                errors.append({
                    "종목명": stock["itmsNm"],
                    "종목코드": stock["srtnCd"],
                    "오류": clean_error(error, DART_KEY)
                })

            progress += 1

            if (
                progress % SAVE_INTERVAL == 0
                or progress == total
            ):

                df = pd.DataFrame(results)

                if not df.empty:

                    df = df.sort_values(
                        "3분기 누적 매출 증가율(%)",
                        ascending=False
                    )

                atomic_csv(
                    "quarterly.csv",
                    df
                )

                atomic_csv(
                    "quarterly_errors.csv",
                    pd.DataFrame(errors)
                )

                atomic_csv(
                    "quarterly_no_data.csv",
                    pd.DataFrame(no_data)
                )

                log(
                    f"분기 진행: {progress:,}/{total:,}"
                    f" · 분석 가능: {len(results):,}"
                    f" · 오류: {len(errors):,}"
                )

    df = pd.DataFrame(results)

    if not df.empty:

        df = df.sort_values(
            "3분기 누적 매출 증가율(%)",
            ascending=False
        )

    atomic_csv(
        "quarterly.csv",
        df
    )

    atomic_csv(
        "quarterly_top.csv",
        df.head(50)
    )

    atomic_csv(
        "quarterly_errors.csv",
        pd.DataFrame(errors)
    )

    atomic_csv(
        "quarterly_no_data.csv",
        pd.DataFrame(no_data)
    )

    status = (
        "success"
        if not errors
        else "partial"
    )

    atomic_json(
        "quarterly_run_info.json",
        {
            "version": VERSION,
            "status": status,
            "updated_at": datetime.now(KST).isoformat(),
            "years": years,
            "quarter": 3,
            "report_code": "11013",
            "market": args.market,
            "total_stocks": total,
            "completed_stocks": progress,
            "matched_stocks": len(df),
            "error_count": len(errors),
            "no_data_count": len(no_data)
        }
    )

    log("================================")
    log("분기 검색 완료")
    log(f"검색 대상: {total:,}")
    log(f"분석 가능: {len(df):,}")
    log(f"오류: {len(errors):,}")
    log(f"재무정보 없음: {len(no_data):,}")
    log("================================")


# =========================================================
# 28. 메인
# =========================================================

def main():

    parser = argparse.ArgumentParser(
        description="국내 주식 재무 스크리너"
    )

    parser.add_argument(
        "--end-year",
        type=int,
        default=2025
    )

    parser.add_argument(
        "--market",
        choices=[
            "ALL",
            "KOSPI",
            "KOSDAQ"
        ],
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

    args.quarterly_years = [
        int(value.strip())
        for value in args.quarterly_years.split(",")
        if value.strip()
    ]

    if not FIN_KEY or not KRX_KEY:

        raise FatalAPIError(
            "FIN_API_KEY 또는 KRX_API_KEY가 없습니다."
        )

    if args.quarterly:

        run_quarterly(args)

    else:

        run_annual(args)


# =========================================================
# 29. 실행
# =========================================================

if __name__ == "__main__":

    try:

        main()

    except Exception as error:

        message = clean_error(error)

        log(
            "검색 실패: " + message
        )

        atomic_json(
            "failure.json",
            {
                "version": VERSION,
                "status": "failed",
                "completed_at": datetime.now(KST).isoformat(),
                "error": message
            }
        )

        raise
