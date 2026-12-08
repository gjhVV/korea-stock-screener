
from __future__ import annotations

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

VERSION = "10.0"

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

MAX_WORKERS = max(
    1,
    min(int(os.getenv("MAX_WORKERS", "3")), 5)
)

PAGE_SIZE = 1000

REQUEST_INTERVAL = 1.0

MAX_RETRIES = 6
RETRY_BASE_DELAY = 3
RETRY_MAX_DELAY = 120

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60

SAVE_INTERVAL = 10

CACHE_VERSION = 2

RESULT_DIR = Path("results")
RESULT_DIR.mkdir(parents=True, exist_ok=True)

DART_CACHE_DIR = RESULT_DIR / "dart_cache"
DART_CACHE_DIR.mkdir(parents=True, exist_ok=True)

CHECKPOINT_DIR = RESULT_DIR / "checkpoints"
CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)

KST = timezone(timedelta(hours=9))

thread_local = threading.local()

rate_lock = threading.Lock()
checkpoint_lock = threading.Lock()

last_request_time = 0.0
cooldown_until = 0.0


# =========================================================
# 2. DART 보고서 코드
# =========================================================

REPORT_CODES = {
    "Q1": "11013",
    "Q2": "11012",
    "Q3": "11014",
    "FY": "11011",
}

REPORT_NAMES = {
    "Q1": "1분기",
    "Q2": "반기",
    "Q3": "3분기",
    "FY": "연간",
}


# =========================================================
# 3. 예외
# =========================================================

class FatalAPIError(Exception):
    """인증 실패 및 복구 불가능한 API 오류."""


class RateLimitError(Exception):
    """API 호출 제한 오류."""


class NoFinancialData(Exception):
    """재무정보 없음."""


# =========================================================
# 4. 로그
# =========================================================

def now_kst():
    return datetime.now(KST)


def log(message):

    print(
        f"[{now_kst():%Y-%m-%d %H:%M:%S}] {message}",
        flush=True
    )


# =========================================================
# 5. 안전한 숫자 변환
# =========================================================

def get_number(value):

    if value is None:
        return None

    try:

        value = (
            str(value)
            .replace(",", "")
            .replace("%", "")
            .strip()
        )

        if value.lower() in (
            "",
            "-",
            "none",
            "nan",
            "null",
            "n/a"
        ):
            return None

        number = float(value)

        if not pd.notna(number):
            return None

        if number in (
            float("inf"),
            float("-inf")
        ):
            return None

        return number

    except (ValueError, TypeError):

        return None


# =========================================================
# 6. 원자적 JSON 저장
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
        ) as file:

            json.dump(
                data,
                file,
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
                default=str
            )

            file.flush()
            os.fsync(file.fileno())

        os.replace(temp, path)

    except Exception:

        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass

        raise


# =========================================================
# 7. 원자적 CSV 저장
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

        with open(temp, "rb") as file:
            os.fsync(file.fileno())

        os.replace(temp, path)

    except Exception:

        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass

        raise


# =========================================================
# 8. 오류 메시지 보안 처리
# =========================================================

def clean_error(error, key=None):

    message = str(error)

    secrets = (
        FIN_KEY,
        KRX_KEY,
        DART_KEY,
        key or ""
    )

    for secret in secrets:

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
# 9. HTTP 세션
# =========================================================

def get_session():

    if not hasattr(thread_local, "session"):

        session = requests.Session()

        session.headers.update({
            "User-Agent": (
                f"KoreaStockScreener/{VERSION}"
            ),
            "Accept": "application/json"
        })

        thread_local.session = session

    return thread_local.session


# =========================================================
# 10. 전역 API 호출 제한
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
# 11. API 응답 분석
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

        message = str(
            header.get("errMsg", "")
        )

        raise FatalAPIError(
            f"공공데이터 API 오류 {code}: {message}"
        )

    response = data.get(
        "response",
        data
    )

    if not isinstance(response, dict):

        raise RuntimeError(
            "API response 형식 오류"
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
# 12. 공통 API 요청
# =========================================================

def request_api(
    url,
    key,
    params=None,
    api_name="API"
):

    if not key:

        raise FatalAPIError(
            f"{api_name}: API 인증키가 없습니다."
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
                    f"{api_name} 인증 오류 "
                    f"HTTP {response.status_code}"
                )

            if response.status_code == 429:

                raise RateLimitError(
                    f"{api_name} HTTP 429"
                )

            if response.status_code >= 500:

                raise RuntimeError(
                    f"{api_name} 서버 오류 "
                    f"HTTP {response.status_code}"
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

            delay += random.uniform(0, 2)

            log(
                f"{api_name} 재시도 "
                f"{attempt + 1}/{MAX_RETRIES}"
                f" · {delay:.1f}초 대기"
            )

            time.sleep(delay)

    raise RuntimeError(
        clean_error(last_error, key)
    )


# =========================================================
# 13. KRX 페이지 조회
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
                "KRX 페이지 조회 제한 초과"
            )

    return all_rows


# =========================================================
# 14. KRX 상장종목 조회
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
                    f"{len(rows):,}개"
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
            "KRX 상장종목 조회 실패"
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

    df["itmsNm"] = (
        df["itmsNm"]
        .astype(str)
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

    df = df[
        df["srtnCd"].str.fullmatch(
            r"\d{6}",
            na=False
        )
    ]

    df = df.drop_duplicates(
        subset=["srtnCd"],
        keep="last"
    )

    return df.reset_index(drop=True)


# =========================================================
# 15. 금융위원회 연간 재무정보 조회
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
                "연간 재무정보 페이지 초과"
            )

    return rows


# =========================================================
# 16. 재무제표 기준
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
# 17. 연간 재무정보 추출
# =========================================================

def extract_financial(rows):

    candidates = {
        "연결": [],
        "별도": []
    }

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

        candidates[basis].append({
            "sales": sales,
            "profit": profit
        })

    result = {}

    for basis, values in candidates.items():

        # 중복 레코드가 있으면 임의 선택하지 않음
        unique = {
            (
                item["sales"],
                item["profit"]
            )
            for item in values
        }

        if len(unique) == 1:

            sales, profit = next(iter(unique))

            result[basis] = {
                "sales": sales,
                "profit": profit
            }

    return result


# =========================================================
# 18. 연간 체크포인트
# =========================================================

def checkpoint_file(run_key):

    return (
        CHECKPOINT_DIR
        / f"annual_{run_key}.jsonl"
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
        "updated_at": now_kst().isoformat()
    }

    with checkpoint_lock:

        with open(
            path,
            "a",
            encoding="utf-8"
        ) as file:

            file.write(
                json.dumps(
                    record,
                    ensure_ascii=False,
                    allow_nan=False,
                    default=str
                ) + "\n"
            )

            file.flush()
            os.fsync(file.fileno())


def load_checkpoint(path, run_key):

    cached = {}

    if not path.exists():
        return cached

    with open(
        path,
        "r",
        encoding="utf-8"
    ) as file:

        for line in file:

            try:

                record = json.loads(line)

                if record.get("run_key") != run_key:
                    continue

                code = str(record["code"])

                cached[code] = record

            except Exception:
                continue

    return cached


# =========================================================
# 19. 기업별 연간 데이터 수집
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
                    "종목코드": stock["srtnCd"],
                    "연도": year,
                    "사유": "재무정보 없음 또는 계정 누락"
                })

        except FatalAPIError:
            raise

        except Exception as error:

            errors.append({
                "종목명": stock["itmsNm"],
                "종목코드": stock["srtnCd"],
                "연도": year,
                "오류": clean_error(error, FIN_KEY)
            })

            # 오류가 발생한 연도는 미수집 상태로 남겨
            # 다음 실행 때 다시 시도할 수 있게 함
            break

    return (
        stock,
        financials,
        errors,
        no_data
    )


# =========================================================
# 20. 연간 데이터 분석
# =========================================================

def analyze_company(
    stock,
    financials,
    years
):

    for year in years:

        if not isinstance(
            financials.get(str(year)),
            dict
        ):
            return None

    if all(
        "연결" in financials[str(year)]
        for year in years
    ):

        basis = "연결"

    elif all(
        "별도" in financials[str(year)]
        for year in years
    ):

        basis = "별도"

    else:

        return None

    rows = [
        financials[str(year)][basis]
        for year in years
    ]

    sales = [
        get_number(row.get("sales"))
        for row in rows
    ]

    profits = [
        get_number(row.get("profit"))
        for row in rows
    ]

    if any(
        value is None
        for value in sales + profits
    ):
        return None

    if any(value <= 0 for value in sales):
        return None

    if not (
        sales[0] < sales[1] < sales[2]
    ):
        return None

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

    result["최근 영업이익 증가율(%)"] = (
        round(
            (profits[2] / profits[1] - 1) * 100,
            2
        )
        if profits[1] != 0
        else None
    )

    return result


# =========================================================
# 21. DART 기업코드 조회
# =========================================================

def get_dart_corp_codes(force_refresh=False):

    if not DART_KEY:

        raise FatalAPIError(
            "DART_API_KEY가 없습니다."
        )

    cache_path = (
        RESULT_DIR / "corp_code.json"
    )

    if cache_path.exists() and not force_refresh:

        try:

            with open(
                cache_path,
                "r",
                encoding="utf-8"
            ) as file:

                cache = json.load(file)

            updated = datetime.fromisoformat(
                cache["updated_at"]
            )

            age = (
                now_kst() - updated
            ).days

            if (
                cache.get("status") == "success"
                and age < 30
            ):

                log("DART 기업코드 캐시 사용")

                return cache["codes"]

        except Exception:
            pass

    log("DART 기업코드 다운로드")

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

                raise RateLimitError(
                    "DART HTTP 429"
                )

            if response.status_code in (401, 403):

                raise FatalAPIError(
                    "DART 인증 오류"
                )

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
                    "updated_at": now_kst().isoformat()
                }
            )

            log(
                f"DART 기업코드 확보: {len(codes):,}개"
            )

            return codes

        except FatalAPIError:
            raise

        except Exception as error:

            last_error = error

            if attempt >= MAX_RETRIES:
                break

            if isinstance(error, RateLimitError):

                delay = min(
                    RETRY_BASE_DELAY * 2 ** attempt,
                    RETRY_MAX_DELAY
                )

                activate_cooldown(delay)

            else:

                delay = min(
                    2 ** attempt,
                    30
                )

            time.sleep(
                delay + random.uniform(0, 2)
            )

    raise RuntimeError(
        clean_error(last_error, DART_KEY)
    )


# =========================================================
# 22. DART 재무제표 API
# =========================================================

def get_dart_report(
    corp_code,
    year,
    reprt_code,
    fs_div
):

    params = {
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
                params={
                    **params,
                    "crtfc_key": DART_KEY
                },
                timeout=(
                    CONNECT_TIMEOUT,
                    READ_TIMEOUT
                )
            )

            if response.status_code == 429:

                raise RateLimitError(
                    "DART HTTP 429"
                )

            if response.status_code in (401, 403):

                raise FatalAPIError(
                    "DART 인증 오류"
                )

            if response.status_code >= 500:

                raise RuntimeError(
                    f"DART 서버 오류 {response.status_code}"
                )

            response.raise_for_status()

            data = response.json()

            status = str(
                data.get("status", "")
            )

            if status == "000":

                rows = data.get("list", [])

                return (
                    rows
                    if isinstance(rows, list)
                    else []
                )

            if status == "013":
                return []

            if status in (
                "020",
                "021",
                "100",
                "101",
                "800"
            ):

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
                    RETRY_BASE_DELAY * 2 ** attempt,
                    RETRY_MAX_DELAY
                )

                activate_cooldown(delay)

            else:

                delay = min(
                    2 ** attempt,
                    30
                )

            log(
                f"DART 재시도 "
                f"{attempt + 1}/{MAX_RETRIES}"
            )

            time.sleep(
                delay + random.uniform(0, 2)
            )

    raise RuntimeError(
        clean_error(last_error, DART_KEY)
    )


# =========================================================
# 23. DART 매출·영업이익 계정 추출
# =========================================================

SALES_IDS = {
    "ifrs-full_Revenue",
    "ifrs_Revenue",
    "Revenue"
}

PROFIT_IDS = {
    "ifrs-full_ProfitLossFromOperatingActivities",
    "dart_OperatingIncomeLoss",
    "OperatingIncomeLoss"
}

SALES_NAMES = {
    "매출액",
    "수익(매출액)",
    "영업수익"
}

PROFIT_NAMES = {
    "영업이익",
    "영업이익(손실)"
}


def extract_dart_metrics(rows):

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

        if (
            account_id in SALES_IDS
            or account_nm in SALES_NAMES
        ):

            sales_candidates.append(amount)

        if (
            account_id in PROFIT_IDS
            or account_nm in PROFIT_NAMES
        ):

            profit_candidates.append(amount)

    # 계정이 중복되거나 불명확하면 임의 선택하지 않음
    if (
        len(set(sales_candidates)) != 1
        or len(set(profit_candidates)) != 1
    ):
        return None

    return {
        "sales": sales_candidates[0],
        "profit": profit_candidates[0]
    }


# =========================================================
# 24. 분기별 누적 재무정보 수집
# =========================================================

def get_dart_period_metrics(
    corp_code,
    year,
    fs_div
):

    result = {}

    for period, report_code in REPORT_CODES.items():

        rows = get_dart_report(
            corp_code,
            year,
            report_code,
            fs_div
        )

        metrics = extract_dart_metrics(rows)

        if metrics is not None:

            result[period] = metrics

    return result


# =========================================================
# 25. 누적 실적을 개별 분기로 환산
# =========================================================

def cumulative_to_quarters(cumulative):

    result = {}

    q1 = cumulative.get("Q1")
    q2 = cumulative.get("Q2")
    q3 = cumulative.get("Q3")
    fy = cumulative.get("FY")

    if q1:

        result["Q1"] = {
            "sales": q1["sales"],
            "profit": q1["profit"]
        }

    if q1 and q2:

        result["Q2"] = {
            "sales": q2["sales"] - q1["sales"],
            "profit": q2["profit"] - q1["profit"]
        }

    if q2 and q3:

        result["Q3"] = {
            "sales": q3["sales"] - q2["sales"],
            "profit": q3["profit"] - q2["profit"]
        }

    if q3 and fy:

        result["Q4"] = {
            "sales": fy["sales"] - q3["sales"],
            "profit": fy["profit"] - q3["profit"]
        }

    return result


# =========================================================
# 26. 분기 캐시
# =========================================================

def quarterly_cache_path(code):

    return (
        DART_CACHE_DIR
        / f"{code}.json"
    )


def load_quarterly_cache(code, years):

    path = quarterly_cache_path(code)

    if not path.exists():
        return None

    try:

        with open(
            path,
            "r",
            encoding="utf-8"
        ) as file:

            cache = json.load(file)

        if (
            cache.get("cache_version") != CACHE_VERSION
            or cache.get("years") != years
            or cache.get("status") != "success"
        ):
            return None

        return cache.get("result")

    except Exception:
        return None


def save_quarterly_cache(code, years, result):

    atomic_json(
        quarterly_cache_path(code),
        {
            "cache_version": CACHE_VERSION,
            "status": "success",
            "years": years,
            "result": result,
            "updated_at": now_kst().isoformat()
        }
    )


# =========================================================
# 27. 기업별 분기 재무정보 수집
# =========================================================

def collect_quarterly_company(
    stock,
    corp_codes,
    years,
    force_refresh=False
):

    code = str(stock["srtnCd"])

    corp_code = corp_codes.get(code)

    base = {
        "종목명": stock["itmsNm"],
        "종목코드": code,
        "시장": stock["mrktCtg"]
    }

    if not corp_code:

        return {
            **base,
            "상태": "기업코드 없음",
            "재무제표": None,
            "연도별": {},
            "오류": []
        }

    if not force_refresh:

        cached = load_quarterly_cache(
            code,
            years
        )

        if cached is not None:
            return cached

    errors = []
    selected = None

    # 연결재무제표를 우선 수집
    for fs_div, basis_name in (
        ("CFS", "연결"),
        ("OFS", "별도")
    ):

        year_data = {}
        valid = True

        for year in years:

            try:

                cumulative = get_dart_period_metrics(
                    corp_code,
                    year,
                    fs_div
                )

                year_data[str(year)] = {
                    "누적": cumulative,
                    "분기": cumulative_to_quarters(
                        cumulative
                    )
                }

            except FatalAPIError:
                raise

            except Exception as error:

                errors.append(
                    f"{year}년 {basis_name}: "
                    + clean_error(error, DART_KEY)
                )

                valid = False
                break

        if valid:

            # 적어도 하나의 재무기간 데이터가 있어야 함
            has_data = any(
                item["누적"]
                for item in year_data.values()
            )

            if has_data:

                selected = {
                    "재무제표": basis_name,
                    "연도별": year_data
                }

                break

    if selected:

        result = {
            **base,
            "상태": "수집 완료",
            "재무제표": selected["재무제표"],
            "연도별": selected["연도별"],
            "오류": errors
        }

        save_quarterly_cache(
            code,
            years,
            result
        )

        return result

    return {
        **base,
        "상태": (
            "API 오류"
            if errors
            else "재무정보 없음 또는 계정 확인 필요"
        ),
        "재무제표": None,
        "연도별": {},
        "오류": errors
    }


# =========================================================
# 28. 분기별 성장률 계산
# =========================================================

def calculate_growth(old, new):

    if old is None or new is None:
        return None

    if old == 0:
        return None

    return round(
        (new / old - 1) * 100,
        2
    )


def analyze_quarterly_result(
    result,
    years
):

    if result.get("상태") != "수집 완료":
        return []

    year_data = result.get(
        "연도별",
        {}
    )

    old_year = year_data.get(str(years[0]), {})
    new_year = year_data.get(str(years[1]), {})

    old_quarters = old_year.get("분기", {})
    new_quarters = new_year.get("분기", {})

    output = []

    for quarter in ("Q1", "Q2", "Q3", "Q4"):

        old = old_quarters.get(quarter)
        new = new_quarters.get(quarter)

        if not old or not new:
            continue

        old_sales = get_number(
            old.get("sales")
        )

        new_sales = get_number(
            new.get("sales")
        )

        old_profit = get_number(
            old.get("profit")
        )

        new_profit = get_number(
            new.get("profit")
        )

        if any(
            value is None
            for value in (
                old_sales,
                new_sales,
                old_profit,
                new_profit
            )
        ):
            continue

        if old_sales <= 0 or new_sales <= 0:
            continue

        quarter_name = {
            "Q1": "1분기",
            "Q2": "2분기",
            "Q3": "3분기",
            "Q4": "4분기"
        }[quarter]

        row = {
            "종목명": result["종목명"],
            "종목코드": result["종목코드"],
            "시장": result["시장"],
            "재무제표": result["재무제표"],
            "분기": quarter_name,
            "비교기간": (
                f"{years[0]}년 {quarter_name} "
                f"vs {years[1]}년 {quarter_name}"
            ),
            f"{years[0]}년 매출(억원)": round(
                old_sales / 1e8, 2
            ),
            f"{years[1]}년 매출(억원)": round(
                new_sales / 1e8, 2
            ),
            f"{years[0]}년 영업이익(억원)": round(
                old_profit / 1e8, 2
            ),
            f"{years[1]}년 영업이익(억원)": round(
                new_profit / 1e8, 2
            ),
            "매출 증가율(%)": calculate_growth(
                old_sales,
                new_sales
            ),
            "영업이익 증가율(%)": calculate_growth(
                old_profit,
                new_profit
            ),
            f"{years[0]}년 영업이익률(%)": round(
                old_profit / old_sales * 100,
                2
            ),
            f"{years[1]}년 영업이익률(%)": round(
                new_profit / new_sales * 100,
                2
            )
        }

        output.append(row)

    return output


# =========================================================
# 29. 분기 누적 비교 분석
# =========================================================

def analyze_cumulative_result(
    result,
    years
):

    if result.get("상태") != "수집 완료":
        return []

    year_data = result.get(
        "연도별",
        {}
    )

    old_data = year_data.get(str(years[0]), {})
    new_data = year_data.get(str(years[1]), {})

    old_cumulative = old_data.get("누적", {})
    new_cumulative = new_data.get("누적", {})

    output = []

    periods = (
        ("Q1", "1분기", "Q1"),
        ("Q2", "반기", "Q2"),
        ("Q3", "3분기", "Q3")
    )

    for period, label, _ in periods:

        old = old_cumulative.get(period)
        new = new_cumulative.get(period)

        if not old or not new:
            continue

        old_sales = old["sales"]
        new_sales = new["sales"]

        old_profit = old["profit"]
        new_profit = new["profit"]

        if old_sales <= 0 or new_sales <= 0:
            continue

        output.append({
            "종목명": result["종목명"],
            "종목코드": result["종목코드"],
            "시장": result["시장"],
            "재무제표": result["재무제표"],
            "기간": label,
            f"{years[0]}년 누적 매출(억원)": round(
                old_sales / 1e8, 2
            ),
            f"{years[1]}년 누적 매출(억원)": round(
                new_sales / 1e8, 2
            ),
            "누적 매출 증가율(%)": calculate_growth(
                old_sales,
                new_sales
            ),
            "누적 영업이익 증가율(%)": calculate_growth(
                old_profit,
                new_profit
            ),
            "영업이익률(%)": round(
                new_profit / new_sales * 100,
                2
            )
        })

    return output


# =========================================================
# 30. 연간 결과 저장
# =========================================================

def save_annual_results(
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

    atomic_csv("latest.csv", df)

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
            "completed_at": now_kst().isoformat(),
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
# 31. 연간 검색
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

    log("=" * 55)
    log(f"국내 주식 스크리너 v{VERSION}")
    log(f"연간 비교: {years}")
    log(f"시장: {args.market}")
    log("=" * 55)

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

    if not args.resume and ckpt.exists():

        ckpt.unlink()

        log("기존 연간 체크포인트 초기화")

    cached = load_checkpoint(
        ckpt,
        run_key
    )

    results = {}
    errors = {}
    no_data = {}
    pending = []

    for _, row in stocks.iterrows():

        stock = row.to_dict()
        code = str(stock["srtnCd"])

        record = cached.get(code)

        if record is None:

            pending.append((stock, None))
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
            results[code] = result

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

                    no_data[code] = [{
                        "종목명": stock["itmsNm"],
                        "종목코드": code,
                        "연도": year,
                        "사유": "재무정보 없음"
                    }]

    completed = total - len(pending)

    log(f"전체 대상: {total:,}")
    log(f"기존 완료: {completed:,}")
    log(f"신규 대상: {len(pending):,}")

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
                    results[code] = result
                else:
                    results.pop(code, None)

                if company_errors:
                    errors[code] = company_errors
                else:
                    errors.pop(code, None)

                if company_no_data:
                    no_data[code] = company_no_data
                else:
                    no_data.pop(code, None)

            except FatalAPIError:
                raise

            except Exception as error:

                errors[code] = [{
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
                    for values in errors.values()
                    for item in values
                ]

                all_no_data = [
                    item
                    for values in no_data.values()
                    for item in values
                ]

                save_annual_results(
                    list(results.values()),
                    all_errors,
                    all_no_data,
                    years,
                    args.market,
                    total,
                    completed + progress
                )

                log(
                    f"연간 진행 {completed + progress:,}/{total:,}"
                    f" · 충족 {len(results):,}"
                    f" · 오류 {len(all_errors):,}"
                )

    except Exception:

        for future in futures:
            future.cancel()

        save_annual_results(
            list(results.values()),
            [
                item
                for values in errors.values()
                for item in values
            ],
            [
                item
                for values in no_data.values()
                for item in values
            ],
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
        for values in errors.values()
        for item in values
    ]

    all_no_data = [
        item
        for values in no_data.values()
        for item in values
    ]

    status = (
        "success"
        if not all_errors
        else "partial"
    )

    save_annual_results(
        list(results.values()),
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

    log("=" * 55)
    log("연간 검색 완료")
    log(f"검색 대상: {total:,}")
    log(f"조건 충족: {len(results):,}")
    log(f"오류: {len(all_errors):,}")
    log(f"상태: {status}")
    log("=" * 55)


# =========================================================
# 32. 분기 검색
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

    if years[0] >= years[1]:

        raise ValueError(
            "비교연도는 과거 연도부터 입력해야 합니다."
        )

    run_key = (
        f"{args.market}_{years[0]}_{years[1]}"
    )

    ckpt = CHECKPOINT_DIR / (
        f"quarterly_{run_key}.jsonl"
    )

    log("=" * 55)
    log("DART 분기 통합 검색")
    log(f"비교연도: {years}")
    log("대상: 1분기, 반기, 3분기, 연간")
    log("개별 분기 환산: Q1~Q4")
    log("=" * 55)

    stocks = get_krx_stocks()

    if args.market != "ALL":

        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    stocks = stocks.reset_index(drop=True)

    total = len(stocks)

    if not args.resume and ckpt.exists():

        ckpt.unlink()

    corp_codes = get_dart_corp_codes(
        force_refresh=args.refresh_corp_codes
    )

    cached = load_checkpoint(
        ckpt,
        run_key
    )

    results = {}
    pending = []

    for _, row in stocks.iterrows():

        stock = row.to_dict()
        code = str(stock["srtnCd"])

        record = cached.get(code)

        if record is not None:

            results[code] = record.get(
                "result",
                {}
            )

        else:

            pending.append(stock)

    # 캐시 파일에 있는 성공 결과도 활용
    if args.use_cache:

        remaining = []

        for stock in pending:

            code = str(stock["srtnCd"])

            cached_result = load_quarterly_cache(
                code,
                years
            )

            if cached_result:

                results[code] = cached_result

                save_quarterly_checkpoint(
                    ckpt,
                    run_key,
                    code,
                    cached_result
                )

            else:

                remaining.append(stock)

        pending = remaining

    completed = total - len(pending)

    log(f"검색 대상: {total:,}")
    log(f"기존 완료: {completed:,}")
    log(f"신규 수집: {len(pending):,}")

    errors = {}
    no_data = {}

    progress = 0
    futures = {}

    executor = ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    )

    try:

        for stock in pending:

            future = executor.submit(
                collect_quarterly_company,
                stock,
                corp_codes,
                years,
                args.force_refresh
            )

            futures[future] = stock

        for future in as_completed(futures):

            stock = futures[future]
            code = str(stock["srtnCd"])

            try:

                result = future.result()

                results[code] = result

                save_quarterly_checkpoint(
                    ckpt,
                    run_key,
                    code,
                    result
                )

                if result.get("상태") == "API 오류":

                    errors[code] = [{
                        "종목명": stock["itmsNm"],
                        "종목코드": code,
                        "오류": " | ".join(
                            result.get("오류", [])
                        )
                    }]

                elif result.get("상태") != "수집 완료":

                    no_data[code] = [{
                        "종목명": stock["itmsNm"],
                        "종목코드": code,
                        "사유": result.get("상태")
                    }]

            except FatalAPIError:
                raise

            except Exception as error:

                errors[code] = [{
                    "종목명": stock["itmsNm"],
                    "종목코드": code,
                    "오류": clean_error(error, DART_KEY)
                }]

            progress += 1

            if (
                progress % SAVE_INTERVAL == 0
                or progress == len(pending)
            ):

                save_quarterly_outputs(
                    list(results.values()),
                    list(errors.values()),
                    list(no_data.values()),
                    years,
                    args.market,
                    total,
                    completed + progress,
                    "running"
                )

                log(
                    f"분기 진행 {completed + progress:,}/{total:,}"
                    f" · 수집 완료 "
                    f"{sum(r.get('상태') == '수집 완료' for r in results.values()):,}"
                    f" · 오류 {len(errors):,}"
                )

    except Exception:

        for future in futures:
            future.cancel()

        save_quarterly_outputs(
            list(results.values()),
            list(errors.values()),
            list(no_data.values()),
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

    all_results = list(results.values())

    all_errors = [
        item
        for values in errors.values()
        for item in values
    ]

    all_no_data = [
        item
        for values in no_data.values()
        for item in values
    ]

    status = (
        "success"
        if not all_errors
        else "partial"
    )

    save_quarterly_outputs(
        all_results,
        all_errors,
        all_no_data,
        years,
        args.market,
        total,
        total,
        status
    )

    log("=" * 55)
    log("분기 검색 완료")
    log(f"검색 대상: {total:,}")
    log(f"기업 수집 결과: {len(all_results):,}")
    log(f"오류: {len(all_errors):,}")
    log(f"상태: {status}")
    log("=" * 55)


# =========================================================
# 33. 분기 체크포인트 저장
# =========================================================

def save_quarterly_checkpoint(
    path,
    run_key,
    code,
    result
):

    record = {
        "run_key": run_key,
        "code": str(code),
        "result": result,
        "updated_at": now_kst().isoformat()
    }

    with checkpoint_lock:

        with open(
            path,
            "a",
            encoding="utf-8"
        ) as file:

            file.write(
                json.dumps(
                    record,
                    ensure_ascii=False,
                    allow_nan=False,
                    default=str
                ) + "\n"
            )

            file.flush()
            os.fsync(file.fileno())


def load_quarterly_checkpoint(path, run_key):

    cached = {}

    if not path.exists():
        return cached

    with open(
        path,
        "r",
        encoding="utf-8"
    ) as file:

        for line in file:

            try:

                record = json.loads(line)

                if record.get("run_key") != run_key:
                    continue

                code = str(record["code"])

                cached[code] = record

            except Exception:
                continue

    return cached


# =========================================================
# 34. 분기 결과 저장
# =========================================================

def save_quarterly_outputs(
    results,
    errors,
    no_data,
    years,
    market,
    total,
    completed,
    status
):

    detail_rows = []
    cumulative_rows = []

    company_rows = []

    for result in results:

        if result.get("상태") != "수집 완료":
            continue

        company_rows.append(result)

        detail_rows.extend(
            analyze_quarterly_result(
                result,
                years
            )
        )

        cumulative_rows.extend(
            analyze_cumulative_result(
                result,
                years
            )
        )

    detail_df = pd.DataFrame(detail_rows)
    cumulative_df = pd.DataFrame(cumulative_rows)

    if not detail_df.empty:

        detail_df = detail_df.sort_values(
            ["분기", "매출 증가율(%)"],
            ascending=[True, False]
        )

    if not cumulative_df.empty:

        cumulative_df = cumulative_df.sort_values(
            ["기간", "누적 매출 증가율(%)"],
            ascending=[True, False]
        )

    atomic_csv(
        "quarterly.csv",
        detail_df
    )

    atomic_csv(
        "quarterly_detail.csv",
        detail_df
    )

    atomic_csv(
        "quarterly_cumulative.csv",
        cumulative_df
    )

    atomic_csv(
        "quarterly_top.csv",
        detail_df.sort_values(
            "매출 증가율(%)",
            ascending=False
        ).head(50)
        if not detail_df.empty
        else detail_df
    )

    atomic_csv(
        "quarterly_errors.csv",
        pd.DataFrame(errors)
    )

    atomic_csv(
        "quarterly_no_data.csv",
        pd.DataFrame(no_data)
    )

    atomic_json(
        "quarterly.json",
        detail_df.to_dict(orient="records")
    )

    atomic_json(
        "quarterly_company.json",
        company_rows
    )

    atomic_json(
        "quarterly_run_info.json",
        {
            "version": VERSION,
            "status": status,
            "completed_at": now_kst().isoformat(),
            "years": years,
            "quarter": "Q1-Q4",
            "report_codes": REPORT_CODES,
            "market": market,
            "total_stocks": total,
            "completed_stocks": completed,
            "matched_stocks": len(detail_df),
            "company_count": len(company_rows),
            "quarterly_row_count": len(detail_df),
            "cumulative_row_count": len(cumulative_df),
            "error_count": len(errors),
            "no_data_count": len(no_data),
            "workers": MAX_WORKERS
        }
    )


# =========================================================
# 35. 연간·분기 통합 데이터 생성
# =========================================================

def build_integrated_dataset():

    annual_path = RESULT_DIR / "latest.csv"

    quarterly_path = (
        RESULT_DIR / "quarterly_detail.csv"
    )

    frames = []

    if annual_path.exists():

        annual = pd.read_csv(
            annual_path,
            encoding="utf-8-sig"
        )

        if not annual.empty:

            annual.insert(
                0,
                "데이터 유형",
                "연간"
            )

            annual.insert(
                1,
                "기간 구분",
                "연간"
            )

            frames.append(annual)

    if quarterly_path.exists():

        quarterly = pd.read_csv(
            quarterly_path,
            encoding="utf-8-sig"
        )

        if not quarterly.empty:

            quarterly.insert(
                0,
                "데이터 유형",
                "분기"
            )

            quarterly.insert(
                1,
                "기간 구분",
                quarterly["분기"]
            )

            frames.append(quarterly)

    if frames:

        integrated = pd.concat(
            frames,
            ignore_index=True,
            sort=False
        )

    else:

        integrated = pd.DataFrame()

    atomic_csv(
        "annual_quarterly.csv",
        integrated
    )

    atomic_json(
        "annual_quarterly.json",
        integrated.to_dict(orient="records")
    )

    return integrated


# =========================================================
# 36. 전체 통합 실행 정보
# =========================================================

def save_integrated_run_info():

    annual_info = {}
    quarterly_info = {}

    for filename, target in (
        ("run_info.json", annual_info),
        ("quarterly_run_info.json", quarterly_info)
    ):

        path = RESULT_DIR / filename

        if path.exists():

            try:

                with open(
                    path,
                    "r",
                    encoding="utf-8"
                ) as file:

                    target.update(
                        json.load(file)
                    )

            except Exception:
                pass

    atomic_json(
        "integrated_run_info.json",
        {
            "version": VERSION,
            "updated_at": now_kst().isoformat(),
            "annual": annual_info,
            "quarterly": quarterly_info
        }
    )


# =========================================================
# 37. 메인
# =========================================================

def main():

    parser = argparse.ArgumentParser(
        description="국내 주식 연간·분기 통합 재무 스크리너"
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
        "--all",
        action="store_true",
        help="연간 및 분기 검색을 순차 실행"
    )

    parser.add_argument(
        "--quarterly-years",
        type=str,
        default="2024,2025"
    )

    parser.add_argument(
        "--force-refresh",
        action="store_true"
    )

    parser.add_argument(
        "--refresh-corp-codes",
        action="store_true"
    )

    parser.add_argument(
        "--no-cache",
        action="store_true"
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

    if args.quarterly or args.all:

        if not DART_KEY:

            raise FatalAPIError(
                "분기 검색에는 DART_API_KEY가 필요합니다."
            )

    if args.all:

        run_annual(args)

        run_quarterly(args)

    elif args.quarterly:

        run_quarterly(args)

    else:

        run_annual(args)

    build_integrated_dataset()

    save_integrated_run_info()

    log("통합 데이터 생성 완료")


# =========================================================
# 38. 실행
# =========================================================

if __name__ == "__main__":

    try:

        main()

    except KeyboardInterrupt:

        log("사용자에 의해 작업이 중단되었습니다.")

        raise

    except Exception as error:

        message = clean_error(error)

        log(
            "검색 실패: " + message
        )

        try:

            atomic_json(
                "failure.json",
                {
                    "version": VERSION,
                    "status": "failed",
                    "completed_at": now_kst().isoformat(),
                    "error": message
                }
            )

        except Exception as save_error:

            log(
                "실패 정보 저장 오류: "
                + clean_error(save_error)
            )

        raise
