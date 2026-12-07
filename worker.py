
import os
import re
import json
import time
import random
import threading
import argparse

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

# API 안정성 우선
MAX_WORKERS = 3

PAGE_SIZE = 1000

REQUEST_INTERVAL = 0.5

MAX_RETRIES = 6

RETRY_BASE_DELAY = 5
RETRY_MAX_DELAY = 60

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 60

SAVE_INTERVAL = 25

RESULT_DIR = Path("results")
RESULT_DIR.mkdir(exist_ok=True)

KST = timezone(timedelta(hours=9))

thread_local = threading.local()

rate_lock = threading.Lock()
checkpoint_lock = threading.Lock()
progress_lock = threading.Lock()

last_request_time = 0.0


# =====================================================
# 2. 예외
# =====================================================

class FatalAPIError(Exception):
    pass


class RateLimitError(Exception):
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
# 4. 안전한 파일 저장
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
            "User-Agent": "KoreaStockScreener/6.0",
            "Accept": "application/json"
        })

        thread_local.session = session

    return thread_local.session


# =====================================================
# 6. 전역 API 요청 간격 제한
# =====================================================

def wait_for_rate_limit():

    global last_request_time

    with rate_lock:

        now = time.monotonic()

        wait = REQUEST_INTERVAL - (
            now - last_request_time
        )

        if wait > 0:
            time.sleep(wait)

        last_request_time = time.monotonic()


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

        if code in ("30", "31", "32", "99"):

            raise FatalAPIError(
                f"인증 또는 서비스 오류 {code}: {message}"
            )

        raise FatalAPIError(message)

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

            # 인증 오류
            if response.status_code in (401, 403):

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

                raise RateLimitError(
                    f"{api_name} HTTP 429"
                )

            # 서버 오류
            if response.status_code >= 500:

                raise RuntimeError(
                    f"{api_name} 서버 오류 "
                    f"{response.status_code}"
                )

            if response.status_code >= 400:

                raise FatalAPIError(
                    f"{api_name} HTTP "
                    f"{response.status_code}: "
                    f"{response.text[:500]}"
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

            if isinstance(
                error,
                RateLimitError
            ):

                delay = min(
                    RETRY_BASE_DELAY * (
                        2 ** attempt
                    ),
                    RETRY_MAX_DELAY
                )

            else:

                delay = min(
                    2 ** attempt,
                    30
                )

            delay += random.uniform(
                0,
                2
            )

            log(
                f"{api_name} 재시도 "
                f"{attempt + 1}/{MAX_RETRIES} "
                f"· {delay:.1f}초 대기 "
                f"· {error}"
            )

            time.sleep(delay)

    raise RuntimeError(
        clean_error(
            last_error,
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

    rows, total = parse_response(data)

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
            "nan"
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

        result[basis] = {
            "sales": sales,
            "profit": profit
        }

    return result


# =====================================================
# 12. 체크포인트 저장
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
    failed_years=None
):

    record = {
        "run_key": run_key,
        "code": str(stock["srtnCd"]),
        "stock": stock,
        "financials": financials,
        "failed_years": failed_years or [],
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

                cached[code] = record

            except Exception:
                continue

    return cached


# =====================================================
# 13. API 사전 점검
# =====================================================

def preflight(
    stocks,
    years
):

    stock = stocks.iloc[0].to_dict()

    log(
        f"API 사전 점검: "
        f"{stock['itmsNm']}"
    )

    financials = {}

    for year in years:

        rows = get_company_financial(
            stock["crno"],
            year
        )

        financials[str(year)] = (
            extract_financial(rows)
        )

        log(
            f"{year}년 응답 정상: "
            f"{len(rows)}건"
        )

    return stock, financials


# =====================================================
# 14. 기업별 연도별 조회
# =====================================================

def collect_company(
    stock,
    years,
    existing=None
):

    existing = existing or {}

    financials = dict(
        existing.get(
            "financials",
            {}
        )
    )

    failed_years = []

    for year in years:

        year_key = str(year)

        # 이미 완료한 연도는 건너뜀
        if year_key in financials:
            continue

        try:

            rows = get_company_financial(
                stock["crno"],
                year
            )

            financials[year_key] = (
                extract_financial(rows)
            )

        except FatalAPIError:
            raise

        except Exception as error:

            failed_years.append(year)

            log(
                f"개별 조회 오류: "
                f"{stock['itmsNm']} "
                f"{year}년 · "
                f"{clean_error(error, FIN_KEY)}"
            )

    return (
        stock,
        financials,
        failed_years
    )


# =====================================================
# 15. 종목 분석
# =====================================================

def analyze_company(
    stock,
    financials,
    years
):

    for year in years:

        if not financials.get(
            str(year)
        ):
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

    if not (
        sales[0] < sales[1] < sales[2]
    ):
        return None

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
# 16. 결과 저장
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
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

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
            "status": status,
            "updated_at": datetime.now(KST).isoformat(),
            "years": years,
            "market": market,
            "total_stocks": total,
            "completed_stocks": completed,
            "matched_stocks": len(df),
            "error_count": len(errors),
            "workers": MAX_WORKERS,
            "request_interval": REQUEST_INTERVAL
        }
    )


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

    log("================================")
    log("국내 주식 백그라운드 검색 시작")
    log(f"검색연도: {years}")
    log(f"시장: {args.market}")
    log(f"동시 조회: {MAX_WORKERS}")
    log(f"요청 간격: {REQUEST_INTERVAL}")
    log(f"재시도: {MAX_RETRIES}")
    log(f"이어 검색: {args.resume}")
    log("================================")

    if not FIN_KEY or not KRX_KEY:

        raise RuntimeError(
            "GitHub Secrets 인증키를 확인하세요."
        )

    # 1. KRX 종목 조회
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

    # 2. 기존 체크포인트 불러오기
    if not args.resume and ckpt.exists():

        ckpt.unlink()

    cached = load_checkpoint(
        ckpt,
        run_key
    )

    log(
        f"기존 완료 데이터: "
        f"{len(cached):,}개"
    )

    # 3. 최초 API 점검
    if not cached:

        stock, financials = preflight(
            stocks,
            years
        )

        save_checkpoint(
            ckpt,
            run_key,
            stock,
            financials
        )

        cached[str(stock["srtnCd"])] = {
            "run_key": run_key,
            "code": str(stock["srtnCd"]),
            "stock": stock,
            "financials": financials,
            "failed_years": []
        }

    # 4. 기존 결과 복구
    results = []
    errors = []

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
            record.get("financials", {}),
            years
        )

        if result:
            results.append(result)

    # 5. 미완료 기업 조회
    pending = []

    for _, row in stocks.iterrows():

        stock = row.to_dict()

        code = str(
            stock["srtnCd"]
        )

        record = cached.get(code)

        if record is None:

            pending.append((
                stock,
                None
            ))

            continue

        financials = record.get(
            "financials",
            {}
        )

        missing_years = [
            str(year)
            for year in years
            if str(year) not in financials
        ]

        if missing_years:

            pending.append((
                stock,
                record
            ))

    completed = total - len(pending)

    log(
        f"기존 데이터 복구: "
        f"{completed:,}개"
    )

    log(
        f"신규 검색 대상: "
        f"{len(pending):,}개"
    )

    log(
        f"예상 신규 재무정보 호출: "
        f"{sum(
            len([
                y for y in years
                if record is None
                or str(y) not in record.get(
                    'financials', {}
                )
            ])
            for _, record in pending
        ) * 1:,}회"
    )

    # 6. 진행 상황 저장용 데이터
    results_by_code = {
        str(row["종목코드"]): row
        for row in results
    }

    errors_by_code = {}

    progress = 0

    # 7. 병렬 검색
    executor = ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    )

    futures = {}

    try:

        for stock, record in pending:

            future = executor.submit(
                collect_company,
                stock,
                years,
                record
            )

            futures[future] = (
                stock,
                record
            )

        for future in as_completed(futures):

            stock, previous = futures[future]

            try:

                (
                    stock,
                    financials,
                    failed_years
                ) = future.result()

                # 성공한 연도는 개별 저장
                save_checkpoint(
                    ckpt,
                    run_key,
                    stock,
                    financials,
                    failed_years
                )

                code = str(
                    stock["srtnCd"]
                )

                # 결과 분석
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

                # 실패한 연도 기록
                if failed_years:

                    errors_by_code[code] = [
                        {
                            "종목명": stock["itmsNm"],
                            "종목코드": code,
                            "연도": year,
                            "오류": "재조회 필요"
                        }
                        for year in failed_years
                    ]

                else:

                    errors_by_code.pop(
                        code,
                        None
                    )

            except FatalAPIError:
                raise

            except Exception as error:

                code = str(
                    stock["srtnCd"]
                )

                errors_by_code[code] = [{
                    "종목명": stock["itmsNm"],
                    "종목코드": code,
                    "오류": clean_error(
                        error,
                        FIN_KEY
                    )
                }]

            progress += 1

            if (
                progress % SAVE_INTERVAL == 0
                or progress == len(pending)
            ):

                all_results = list(
                    results_by_code.values()
                )

                all_errors = []

                for values in errors_by_code.values():
                    all_errors.extend(values)

                completed_now = (
                    completed + progress
                )

                save_results(
                    all_results,
                    all_errors,
                    years,
                    args.market,
                    total,
                    completed_now
                )

                log(
                    f"검색 진행: "
                    f"{completed_now:,}/{total:,} "
                    f"· 조건 충족: "
                    f"{len(all_results):,} "
                    f"· 오류: "
                    f"{len(all_errors):,}"
                )

    except Exception:

        for future in futures:
            future.cancel()

        # 중단 직전 확보된 결과 저장
        all_results = list(
            results_by_code.values()
        )

        all_errors = []

        for values in errors_by_code.values():
            all_errors.extend(values)

        save_results(
            all_results,
            all_errors,
            years,
            args.market,
            total,
            completed + progress,
            status="interrupted"
        )

        raise

    finally:

        executor.shutdown(
            wait=True,
            cancel_futures=True
        )

    # 8. 최종 저장
    final_results = list(
        results_by_code.values()
    )

    final_errors = []

    for values in errors_by_code.values():
        final_errors.extend(values)

    save_results(
        final_results,
        final_errors,
        years,
        args.market,
        total,
        total,
        status="success" if not final_errors else "partial"
    )

    # 9. 재조회 대상
    retry_df = pd.DataFrame(
        final_errors
    )

    atomic_csv(
        "retry_list.csv",
        retry_df
    )

    # 10. 완료 정보
    atomic_json(
        "run_info.json",
        {
            "status": (
                "success"
                if not final_errors
                else "partial"
            ),
            "completed_at": datetime.now(KST).isoformat(),
            "years": years,
            "market": args.market,
            "total_stocks": total,
            "completed_stocks": total,
            "matched_stocks": len(final_results),
            "error_count": len(final_errors),
            "workers": MAX_WORKERS,
            "request_interval": REQUEST_INTERVAL
        }
    )

    log("================================")
    log("검색 완료")
    log(f"검색 대상: {total:,}개")
    log(f"조건 충족: {len(final_results):,}개")
    log(f"오류: {len(final_errors):,}개")
    log("================================")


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
                "completed_at": datetime.now(KST).isoformat(),
                "error": message
            }
        )

        raise
