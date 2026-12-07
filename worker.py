
import os
import re
import json
import time
import random
import threading
import argparse
import email.utils

from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd


# =====================================================
# 1. 기본 설정
# =====================================================

FIN_URL = (
    "https://apis.data.go.kr/1160100/service/"
    "GetFinaStatInfoService_V2/getSummFinaStat_V2"
)

KRX_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetKrxListedInfoService_V2/getItemInfo_V2"
)

FIN_KEY = os.getenv("FIN_API_KEY", "").strip()
KRX_KEY = os.getenv("KRX_API_KEY", "").strip()

VERSION = "7.0"

# 안정성 우선 설정
MAX_WORKERS = 3

# 전체 API 요청 사이의 최소 간격
REQUEST_INTERVAL = 1.0

# API 오류 재시도
MAX_RETRIES = 8

RETRY_BASE_DELAY = 5
RETRY_MAX_DELAY = 300

# 429 연속 발생 시 추가 대기
RATE_LIMIT_BASE_DELAY = 30
RATE_LIMIT_MAX_DELAY = 600

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60

PAGE_SIZE = 1000
SAVE_INTERVAL = 25

# 결과 디렉터리
RESULT_DIR = Path("results")
RESULT_DIR.mkdir(exist_ok=True)

KST = timezone(timedelta(hours=9))

# 스레드별 HTTP 세션
thread_local = threading.local()

# 전역 요청 제어
rate_lock = threading.Lock()
checkpoint_lock = threading.Lock()

last_request_time = 0.0
blocked_until = 0.0

# 프로그램 진행 상태
stop_event = threading.Event()


# =====================================================
# 2. 예외
# =====================================================

class FatalAPIError(Exception):
    """인증 및 복구 불가능한 API 오류"""
    pass


class RateLimitError(Exception):
    """API 호출 제한 오류"""
    pass


# =====================================================
# 3. 로그
# =====================================================

def log(message):

    now = datetime.now(KST).strftime("%H:%M:%S")

    print(
        f"{now} {message}",
        flush=True
    )


# =====================================================
# 4. 파일 저장
# =====================================================

def atomic_json(filename, data):

    path = RESULT_DIR / filename

    temp = path.with_name(
        path.name + ".tmp"
    )

    with open(
        temp,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2
        )

    os.replace(temp, path)


def atomic_csv(filename, df):

    path = RESULT_DIR / filename

    temp = path.with_name(
        path.stem + ".tmp.csv"
    )

    df.to_csv(
        temp,
        index=False,
        encoding="utf-8-sig"
    )

    os.replace(temp, path)


def clean_error(error, key=None):

    message = str(error)

    if key:
        message = message.replace(
            key,
            "***"
        )

    message = re.sub(
        r"serviceKey=[^&\s]+",
        "serviceKey=***",
        message
    )

    return message[:1500]


# =====================================================
# 5. HTTP 세션
# =====================================================

def get_session():

    if not hasattr(
        thread_local,
        "session"
    ):

        session = requests.Session()

        session.headers.update({
            "User-Agent": f"KoreaStockScreener/{VERSION}",
            "Accept": "application/json"
        })

        thread_local.session = session

    return thread_local.session


# =====================================================
# 6. 전역 API 호출 제한
# =====================================================

def wait_for_rate_limit():

    global last_request_time

    while True:

        with rate_lock:

            now = time.monotonic()

            interval_wait = (
                last_request_time
                + REQUEST_INTERVAL
                - now
            )

            cooldown_wait = (
                blocked_until - now
            )

            wait = max(
                interval_wait,
                cooldown_wait,
                0
            )

            if wait <= 0:

                last_request_time = now

                return

        time.sleep(
            min(wait, 2)
        )


def activate_global_cooldown(delay):

    global blocked_until

    with rate_lock:

        new_until = (
            time.monotonic() + delay
        )

        blocked_until = max(
            blocked_until,
            new_until
        )


def get_retry_after(response):

    value = response.headers.get(
        "Retry-After"
    )

    if not value:
        return None

    try:

        return max(
            0,
            float(value)
        )

    except (ValueError, TypeError):
        pass

    try:

        retry_date = email.utils.parsedate_to_datetime(
            value
        )

        if retry_date.tzinfo is None:

            retry_date = retry_date.replace(
                tzinfo=timezone.utc
            )

        return max(
            0,
            (
                retry_date
                - datetime.now(timezone.utc)
            ).total_seconds()
        )

    except Exception:
        return None


# =====================================================
# 7. API 응답 분석
# =====================================================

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

        combined = (
            code + " " + message
        ).lower()

        if any(
            word in combined
            for word in [
                "quota",
                "limit",
                "429",
                "호출 한도",
                "트래픽 초과",
                "사용량 초과",
                "서비스 이용량"
            ]
        ):

            raise RateLimitError(
                "API 서비스 호출 한도 초과: "
                + message
            )

        if code in (
            "30",
            "31",
            "32",
            "99"
        ):

            raise FatalAPIError(
                f"인증 또는 서비스 오류 {code}: {message}"
            )

        raise FatalAPIError(
            message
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
            header.get(
                "resultCode",
                "00"
            )
        )

        message = str(
            header.get(
                "resultMsg",
                ""
            )
        )

        if code not in (
            "00",
            "0"
        ):

            combined = (
                code + " " + message
            ).lower()

            if any(
                word in combined
                for word in [
                    "429",
                    "limit",
                    "quota",
                    "호출 한도",
                    "트래픽 초과",
                    "사용량 초과"
                ]
            ):

                raise RateLimitError(
                    f"API 호출 제한: {message}"
                )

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
            body.get(
                "totalCount",
                0
            ) or 0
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
        body.get(
            "totalCount",
            0
        ) or 0
    )

    return rows, total


# =====================================================
# 8. 공통 API 요청
# =====================================================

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
    rate_attempt = 0

    for attempt in range(
        MAX_RETRIES + 1
    ):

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

            # 인증 오류
            if response.status_code in (
                401,
                403
            ):

                body = response.text[:1000]

                body = body.replace(
                    key,
                    "***"
                )

                raise FatalAPIError(
                    f"{api_name} HTTP "
                    f"{response.status_code}: {body}"
                )

            # 호출 제한
            if response.status_code == 429:

                rate_attempt += 1

                retry_after = get_retry_after(
                    response
                )

                delay = (
                    RATE_LIMIT_BASE_DELAY
                    * (2 ** (rate_attempt - 1))
                )

                delay = min(
                    delay,
                    RATE_LIMIT_MAX_DELAY
                )

                if retry_after is not None:

                    delay = max(
                        delay,
                        retry_after
                    )

                delay += random.uniform(
                    1,
                    5
                )

                activate_global_cooldown(
                    delay
                )

                last_error = RateLimitError(
                    f"{api_name} HTTP 429"
                )

                log(
                    f"{api_name} 429 발생 · "
                    f"전체 API 요청 {delay:.0f}초 대기"
                )

                if attempt >= MAX_RETRIES:
                    break

                continue

            # 서버 오류
            if response.status_code >= 500:

                raise RuntimeError(
                    f"{api_name} 서버 오류 "
                    f"{response.status_code}"
                )

            # 기타 HTTP 오류
            if response.status_code >= 400:

                raise FatalAPIError(
                    f"{api_name} HTTP "
                    f"{response.status_code}: "
                    f"{response.text[:500]}"
                )

            data = response.json()

            # 서비스 응답 검사
            try:

                parse_response(data)

            except RateLimitError as error:

                rate_attempt += 1

                delay = min(
                    RATE_LIMIT_BASE_DELAY
                    * (2 ** (rate_attempt - 1)),
                    RATE_LIMIT_MAX_DELAY
                )

                delay += random.uniform(
                    1,
                    5
                )

                activate_global_cooldown(
                    delay
                )

                last_error = error

                log(
                    f"{api_name} 서비스 호출 제한 · "
                    f"전체 요청 {delay:.0f}초 대기"
                )

                if attempt >= MAX_RETRIES:
                    break

                continue

            return data

        except FatalAPIError:
            raise

        except RateLimitError as error:

            last_error = error

            rate_attempt += 1

            delay = min(
                RATE_LIMIT_BASE_DELAY
                * (2 ** (rate_attempt - 1)),
                RATE_LIMIT_MAX_DELAY
            )

            activate_global_cooldown(
                delay
            )

            if attempt >= MAX_RETRIES:
                break

        except Exception as error:

            last_error = error

            if attempt >= MAX_RETRIES:
                break

            delay = min(
                2 ** attempt,
                60
            )

            delay += random.uniform(
                0,
                3
            )

            log(
                f"{api_name} 재시도 "
                f"{attempt + 1}/{MAX_RETRIES} "
                f"· {delay:.1f}초 대기 "
                f"· {clean_error(error, key)}"
            )

            time.sleep(delay)

    if isinstance(
        last_error,
        RateLimitError
    ):

        raise RateLimitError(
            f"{api_name}: 429 재시도 한도 초과. "
            "다음 실행에서 이어 검색할 수 있습니다."
        )

    raise RuntimeError(
        clean_error(
            last_error or "알 수 없는 API 오류",
            key
        )
    )


# =====================================================
# 9. KRX 종목 조회
# =====================================================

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

        rows, total = parse_response(
            data
        )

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
                "KRX 페이지 조회 한도 초과"
            )

    return all_rows


def get_krx_stocks():

    from datetime import date, timedelta

    log("KRX 상장종목 조회 시작")

    rows = []

    for offset in range(15):

        bas_dt = (
            date.today()
            - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:

            rows = fetch_krx_pages(
                bas_dt
            )

            if rows:

                log(
                    f"KRX 기준일 {bas_dt}: "
                    f"{len(rows):,}건"
                )

                break

        except FatalAPIError:
            raise

        except RateLimitError:
            raise

        except Exception as error:

            log(
                f"KRX 조회 실패: "
                f"{clean_error(error, KRX_KEY)}"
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
        col
        for col in required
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
        .str.replace(
            r"\.0$",
            "",
            regex=True
        )
        .str.zfill(6)
    )

    df["crno"] = (
        df["crno"]
        .astype(str)
        .str.replace(
            r"\.0$",
            "",
            regex=True
        )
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
        subset=["srtnCd"]
    )

    return df.reset_index(
        drop=True
    )


# =====================================================
# 10. 기업 재무정보 조회
# =====================================================

def get_company_financial(
    crno,
    year
):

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

    rows, total = parse_response(
        data
    )

    if not rows:
        return []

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

        if page > 20:

            log(
                f"{year}년 재무정보 페이지 제한 도달"
            )

            break

    return rows


# =====================================================
# 11. 숫자 및 재무제표 처리
# =====================================================

def get_number(value):

    if value is None:
        return None

    try:

        value = (
            str(value)
            .replace(",", "")
            .strip()
        )

        if value in (
            "",
            "-",
            "None",
            "nan",
            "null"
        ):
            return None

        return float(value)

    except (
        ValueError,
        TypeError
    ):
        return None


def get_basis(row):

    code = str(
        row.get(
            "fnclDcd",
            ""
        )
    ).strip()

    name = str(
        row.get(
            "fnclDcdNm",
            ""
        )
    ).strip()

    if (
        "연결" in name
        or "Consolidated" in code
    ):
        return "연결"

    if (
        "별도" in name
        or "Separate" in code
    ):
        return "별도"

    return None


def extract_financial(rows):

    result = {}

    for row in rows:

        basis = get_basis(row)

        sales = get_number(
            row.get("enpSaleAmt")
        )

        profit = get_number(
            row.get("enpBzopPft")
        )

        if basis is None:
            continue

        if sales is None or profit is None:
            continue

        # 동일 재무제표 유형의 중복 데이터는
        # 첫 번째 유효 데이터를 유지
        if basis not in result:

            result[basis] = {
                "sales": sales,
                "profit": profit
            }

    return result


# =====================================================
# 12. 체크포인트
# =====================================================

def checkpoint_file(run_key):

    return (
        RESULT_DIR
        / f"checkpoint_{run_key}.jsonl"
    )


def save_checkpoint(
    path,
    run_key,
    stock,
    financials,
    failed_years=None,
    errors=None
):

    record = {
        "run_key": run_key,
        "code": str(stock["srtnCd"]),
        "stock": stock,
        "financials": financials,
        "failed_years": failed_years or [],
        "errors": errors or [],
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
                    ensure_ascii=False
                ) + "\n"
            )

            f.flush()
            os.fsync(f.fileno())


def load_checkpoint(
    path,
    run_key
):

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

                if record.get(
                    "run_key"
                ) != run_key:
                    continue

                code = str(
                    record["code"]
                )

                previous = cached.get(
                    code,
                    {}
                )

                merged_financials = dict(
                    previous.get(
                        "financials",
                        {}
                    )
                )

                merged_financials.update(
                    record.get(
                        "financials",
                        {}
                    )
                )

                record["financials"] = (
                    merged_financials
                )

                cached[code] = record

            except Exception:
                continue

    return cached


# =====================================================
# 13. 기업별 재무정보 수집
# =====================================================

def collect_company(
    stock,
    years,
    existing,
    ckpt,
    run_key
):

    existing = existing or {}

    financials = dict(
        existing.get(
            "financials",
            {}
        )
    )

    failed_years = []
    company_errors = []

    for year in years:

        year_key = str(year)

        # 완료한 연도는 다시 호출하지 않음
        if year_key in financials:
            continue

        if stop_event.is_set():
            break

        try:

            rows = get_company_financial(
                stock["crno"],
                year
            )

            # 빈 결과도 정상 응답이면 완료 처리
            financials[year_key] = (
                extract_financial(rows)
            )

            log(
                f"조회 완료: {stock['itmsNm']} "
                f"{year}년 · {len(rows)}건"
            )

        except FatalAPIError:
            raise

        except Exception as error:

            failed_years.append(year)

            company_errors.append({
                "종목명": stock["itmsNm"],
                "종목코드": str(stock["srtnCd"]),
                "연도": year,
                "오류": clean_error(
                    error,
                    FIN_KEY
                )
            })

            log(
                f"조회 실패: {stock['itmsNm']} "
                f"{year}년 · "
                f"{clean_error(error, FIN_KEY)}"
            )

    # 성공한 연도와 실패 상태를 즉시 보존
    save_checkpoint(
        ckpt,
        run_key,
        stock,
        financials,
        failed_years,
        company_errors
    )

    return (
        stock,
        financials,
        failed_years,
        company_errors
    )


# =====================================================
# 14. 종목 분석
# =====================================================

def analyze_company(
    stock,
    financials,
    years
):

    for year in years:

        if str(year) not in financials:
            return None

        if not financials[str(year)]:
            return None

    if all(
        "연결" in financials[str(y)]
        for y in years
    ):

        basis = "연결"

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
        row["sales"]
        for row in rows
    ]

    profits = [
        row["profit"]
        for row in rows
    ]

    # 3년 연속 매출 증가
    if not (
        sales[0] < sales[1] < sales[2]
    ):
        return None

    # 3년 영업이익 흑자
    if not all(
        profit > 0
        for profit in profits
    ):
        return None

    result = {
        "종목명": stock["itmsNm"],
        "종목코드": stock["srtnCd"],
        "시장": stock["mrktCtg"],
        "재무제표": basis
    }

    for index, year in enumerate(years):

        result[
            f"{year} 매출(억원)"
        ] = round(
            sales[index] / 1e8,
            2
        )

        result[
            f"{year} 영업이익(억원)"
        ] = round(
            profits[index] / 1e8,
            2
        )

    result["최근 매출 증가율(%)"] = round(
        (
            sales[2] / sales[1] - 1
        ) * 100,
        2
    )

    result["3년 누적 매출 증가율(%)"] = round(
        (
            sales[2] / sales[0] - 1
        ) * 100,
        2
    )

    return result


# =====================================================
# 15. 결과 저장
# =====================================================

def save_results(
    results,
    errors,
    years,
    market,
    total,
    completed,
    status="running"
):

    df = pd.DataFrame(results)

    if not df.empty:

        df = df.sort_values(
            by="3년 누적 매출 증가율(%)",
            ascending=False
        ).reset_index(drop=True)

    atomic_csv(
        "latest.csv",
        df
    )

    error_df = pd.DataFrame(
        errors,
        columns=[
            "종목명",
            "종목코드",
            "연도",
            "오류"
        ]
    )

    atomic_csv(
        "errors.csv",
        error_df
    )

    atomic_json(
        "latest.json",
        results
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
            "pending_stocks": max(
                0,
                total - completed
            ),
            "matched_stocks": len(df),
            "error_count": len(errors),
            "workers": MAX_WORKERS,
            "request_interval": REQUEST_INTERVAL
        }
    )


# =====================================================
# 16. 오류 데이터 복구
# =====================================================

def build_error_map(cached):

    error_map = {}

    for code, record in cached.items():

        errors = record.get(
            "errors",
            []
        )

        if errors:
            error_map[code] = errors

    return error_map


def flatten_errors(error_map):

    result = []

    for errors in error_map.values():
        result.extend(errors)

    return result


# =====================================================
# 17. 메인
# =====================================================

def main():

    parser = argparse.ArgumentParser()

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

    args = parser.parse_args()

    if args.end_year < 2000 or args.end_year > 2100:

        raise ValueError(
            "검색 연도를 확인하세요."
        )

    years = [
        args.end_year - 2,
        args.end_year - 1,
        args.end_year
    ]

    run_key = (
        f"{args.market}_{args.end_year}"
    )

    ckpt = checkpoint_file(
        run_key
    )

    stop_event.clear()

    log("================================")
    log(f"국내 주식 스크리너 v{VERSION}")
    log(f"검색연도: {years}")
    log(f"시장: {args.market}")
    log(f"동시 조회: {MAX_WORKERS}")
    log(f"요청 간격: {REQUEST_INTERVAL}초")
    log(f"최대 재시도: {MAX_RETRIES}")
    log(f"이어 검색: {args.resume}")
    log("================================")

    if not FIN_KEY or not KRX_KEY:

        raise RuntimeError(
            "GitHub Secrets 인증키를 확인하세요."
        )

    # -------------------------------------------------
    # 1. KRX 종목 조회
    # -------------------------------------------------

    stocks = get_krx_stocks()

    if args.market != "ALL":

        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    stocks = stocks.reset_index(
        drop=True
    )

    total = len(stocks)

    log(
        f"검색 대상 종목: {total:,}개"
    )

    if total == 0:

        raise RuntimeError(
            "검색 대상 종목이 없습니다."
        )

    # -------------------------------------------------
    # 2. 체크포인트 불러오기
    # -------------------------------------------------

    if not args.resume and ckpt.exists():

        ckpt.unlink()

        log(
            "기존 체크포인트 초기화"
        )

    cached = load_checkpoint(
        ckpt,
        run_key
    )

    log(
        f"기존 체크포인트: {len(cached):,}개"
    )

    # -------------------------------------------------
    # 3. 결과 복구
    # -------------------------------------------------

    results_by_code = {}
    errors_by_code = build_error_map(
        cached
    )

    for _, row in stocks.iterrows():

        stock = row.to_dict()

        code = str(
            stock["srtnCd"]
        )

        record = cached.get(code)

        if record is None:
            continue

        result = analyze_company(
            stock,
            record.get(
                "financials",
                {}
            ),
            years
        )

        if result:

            results_by_code[code] = result

    # -------------------------------------------------
    # 4. 미완료 종목 선별
    # -------------------------------------------------

    pending = []

    for _, row in stocks.iterrows():

        stock = row.to_dict()

        code = str(
            stock["srtnCd"]
        )

        record = cached.get(code)

        financials = (
            record.get("financials", {})
            if record
            else {}
        )

        missing_years = [
            year
            for year in years
            if str(year) not in financials
        ]

        if missing_years:

            pending.append((
                stock,
                record
            ))

    completed = total - len(pending)

    estimated_calls = sum(
        len([
            year
            for year in years
            if (
                record is None
                or str(year) not in record.get(
                    "financials",
                    {}
                )
            )
        ])
        for _, record in pending
    )

    log(
        f"기존 완료 종목: {completed:,}개"
    )

    log(
        f"신규 및 미완료 종목: {len(pending):,}개"
    )

    log(
        f"예상 재무정보 호출: {estimated_calls:,}회"
    )

    # -------------------------------------------------
    # 5. 기존 결과 저장
    # -------------------------------------------------

    save_results(
        list(results_by_code.values()),
        flatten_errors(errors_by_code),
        years,
        args.market,
        total,
        completed,
        status="running"
    )

    # -------------------------------------------------
    # 6. 병렬 검색
    # -------------------------------------------------

    progress = 0
    fatal_error = None

    executor = ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    )

    futures = {}

    try:

        # 작업 등록
        for stock, record in pending:

            future = executor.submit(
                collect_company,
                stock,
                years,
                record,
                ckpt,
                run_key
            )

            futures[future] = (
                stock,
                record
            )

        # 작업 결과 처리
        for future in as_completed(futures):

            stock, previous = futures[future]

            code = str(
                stock["srtnCd"]
            )

            try:

                (
                    stock,
                    financials,
                    failed_years,
                    company_errors
                ) = future.result()

                # 성공 데이터 분석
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

                # 오류 상태 갱신
                if company_errors:

                    errors_by_code[code] = (
                        company_errors
                    )

                else:

                    errors_by_code.pop(
                        code,
                        None
                    )

            except FatalAPIError as error:

                fatal_error = error

                log(
                    "치명적 API 오류: "
                    + clean_error(error, FIN_KEY)
                )

                break

            except Exception as error:

                log(
                    f"종목 처리 오류: "
                    f"{stock['itmsNm']} · "
                    f"{clean_error(error, FIN_KEY)}"
                )

            progress += 1

            # 일정 단위로 결과 저장
            if (
                progress % SAVE_INTERVAL == 0
                or progress == len(pending)
            ):

                # 체크포인트를 다시 읽어 최신 상태 반영
                latest_cache = load_checkpoint(
                    ckpt,
                    run_key
                )

                for cache_code, record in latest_cache.items():

                    cache_stock = record.get(
                        "stock",
                        {}
                    )

                    result = analyze_company(
                        cache_stock,
                        record.get(
                            "financials",
                            {}
                        ),
                        years
                    )

                    if result:

                        results_by_code[cache_code] = result

                    else:

                        results_by_code.pop(
                            cache_code,
                            None
                        )

                # 진행 상태 계산
                completed_now = min(
                    total,
                    completed + progress
                )

                all_results = list(
                    results_by_code.values()
                )

                all_errors = flatten_errors(
                    errors_by_code
                )

                save_results(
                    all_results,
                    all_errors,
                    years,
                    args.market,
                    total,
                    completed_now,
                    status="running"
                )

                log(
                    f"검색 진행: "
                    f"{completed_now:,}/{total:,} "
                    f"· 조건 충족: "
                    f"{len(all_results):,} "
                    f"· 오류: "
                    f"{len(all_errors):,}"
                )

    except KeyboardInterrupt:

        stop_event.set()

        log(
            "검색 중단 요청"
        )

        fatal_error = RuntimeError(
            "사용자에 의한 검색 중단"
        )

    except Exception as error:

        fatal_error = error

    finally:

        if fatal_error is not None:

            for future in futures:
                future.cancel()

        # 실행 중인 작업은 체크포인트 저장을 마칠 때까지 대기
        executor.shutdown(
            wait=True,
            cancel_futures=True
        )

    # -------------------------------------------------
    # 7. 최신 체크포인트로 최종 복구
    # -------------------------------------------------

    latest_cache = load_checkpoint(
        ckpt,
        run_key
    )

    results_by_code = {}

    errors_by_code = build_error_map(
        latest_cache
    )

    for _, row in stocks.iterrows():

        stock = row.to_dict()

        code = str(
            stock["srtnCd"]
        )

        record = latest_cache.get(code)

        if record is None:
            continue

        result = analyze_company(
            stock,
            record.get(
                "financials",
                {}
            ),
            years
        )

        if result:

            results_by_code[code] = result

    # -------------------------------------------------
    # 8. 완료 종목 계산
    # -------------------------------------------------

    finished_codes = set()

    for code, record in latest_cache.items():

        financials = record.get(
            "financials",
            {}
        )

        if all(
            str(year) in financials
            for year in years
        ):

            finished_codes.add(code)

    completed_final = sum(
        1
        for _, row in stocks.iterrows()
        if str(row["srtnCd"]) in finished_codes
    )

    final_results = list(
        results_by_code.values()
    )

    final_errors = flatten_errors(
        errors_by_code
    )

    # -------------------------------------------------
    # 9. 상태 결정
    # -------------------------------------------------

    has_pending = (
        completed_final < total
    )

    if fatal_error is not None:

        final_status = "interrupted"

    elif has_pending:

        final_status = "partial"

    elif final_errors:

        final_status = "partial"

    else:

        final_status = "success"

    # -------------------------------------------------
    # 10. 최종 결과 저장
    # -------------------------------------------------

    save_results(
        final_results,
        final_errors,
        years,
        args.market,
        total,
        completed_final,
        status=final_status
    )

    retry_df = pd.DataFrame(
        final_errors,
        columns=[
            "종목명",
            "종목코드",
            "연도",
            "오류"
        ]
    )

    if not retry_df.empty:

        if "종목코드" in retry_df.columns:

            retry_df = retry_df.drop_duplicates(
                subset=[
                    "종목코드",
                    "연도"
                ]
            )

    atomic_csv(
        "retry_list.csv",
        retry_df
    )

    # 실패 기록은 성공적으로 완료된 경우 삭제
    if final_status == "success":

        failure_file = (
            RESULT_DIR / "failure.json"
        )

        if failure_file.exists():
            failure_file.unlink()

    # -------------------------------------------------
    # 11. 최종 정보
    # -------------------------------------------------

    atomic_json(
        "run_info.json",
        {
            "version": VERSION,
            "status": final_status,
            "completed_at": datetime.now(KST).isoformat(),
            "years": years,
            "market": args.market,
            "total_stocks": total,
            "completed_stocks": completed_final,
            "pending_stocks": total - completed_final,
            "matched_stocks": len(final_results),
            "error_count": len(final_errors),
            "workers": MAX_WORKERS,
            "request_interval": REQUEST_INTERVAL,
            "resume_enabled": args.resume
        }
    )

    log("================================")
    log("검색 작업 종료")
    log(f"상태: {final_status}")
    log(f"검색 대상: {total:,}개")
    log(f"완료 종목: {completed_final:,}개")
    log(f"미완료 종목: {total - completed_final:,}개")
    log(f"조건 충족: {len(final_results):,}개")
    log(f"오류: {len(final_errors):,}개")
    log("================================")

    if fatal_error is not None:

        raise fatal_error


# =====================================================
# 18. 실행
# =====================================================

if __name__ == "__main__":

    try:

        main()

    except Exception as error:

        message = clean_error(
            error,
            FIN_KEY
        )

        log(
            "검색 실패: " + message
        )

        atomic_json(
            "failure.json",
            {
                "status": "failed",
                "version": VERSION,
                "completed_at": datetime.now(KST).isoformat(),
                "error": message
            }
        )

        raise
