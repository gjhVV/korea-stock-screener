
import os
import json
import time
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd


# =====================================================
# 설정
# =====================================================

FIN_URL = (
    "https://apis.data.go.kr/1160100/service/"
    "GetFinaStatInfoService_V2/getSummFinaStat_V2"
)

KRX_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetKrxListedInfoService_V2/getItemInfo_V2"
)

FIN_KEY = os.environ.get("FIN_API_KEY", "").strip()
KRX_KEY = os.environ.get("KRX_API_KEY", "").strip()

MAX_WORKERS = 6
REQUEST_INTERVAL = 0.08
PAGE_SIZE = 100

RESULT_DIR = Path("results")
RESULT_DIR.mkdir(exist_ok=True)

local_tz = timezone(timedelta(hours=9))

thread_local = threading.local()
rate_lock = threading.Lock()
last_request_time = 0.0


# =====================================================
# 로그
# =====================================================

def log(message):
    now = datetime.now(local_tz).strftime("%H:%M:%S")
    print(f"{now} {message}", flush=True)


def save_json(filename, data):
    with open(
        RESULT_DIR / filename,
        "w",
        encoding="utf-8"
    ) as f:
        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2
        )


# =====================================================
# API 세션 및 호출 속도 제한
# =====================================================

def get_session():

    if not hasattr(thread_local, "session"):

        session = requests.Session()

        session.headers.update({
            "User-Agent": "KoreaStockScreener/2.0",
            "Accept": "application/json"
        })

        thread_local.session = session

    return thread_local.session


def wait_for_rate_limit():

    global last_request_time

    with rate_lock:

        now = time.monotonic()

        wait = (
            REQUEST_INTERVAL
            - (now - last_request_time)
        )

        if wait > 0:
            time.sleep(wait)

        last_request_time = time.monotonic()


# =====================================================
# API 응답 처리
# =====================================================

def parse_items(data):

    response = data.get("response", data)

    header = response.get("header", {})

    if isinstance(header, dict):

        code = str(
            header.get("resultCode", "00")
        )

        if code not in ("00", "0"):

            raise RuntimeError(
                f"API 오류 {code}: "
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

    total = int(body.get("totalCount", 0) or 0)

    return rows, total


# =====================================================
# API 요청
# =====================================================

def request_api(url, key, params=None):

    if not key:
        raise RuntimeError("API 인증키가 없습니다.")

    # Decoding 인증키를 그대로 사용합니다.
    # requests가 URL 인코딩을 자동 처리합니다.
    query = {
        **(params or {}),
        "serviceKey": key,
        "resultType": "json"
    }

    session = get_session()

    last_error = None

    for attempt in range(3):

        try:

            wait_for_rate_limit()

            response = session.get(
                url,
                params=query,
                timeout=(10, 40)
            )

            if response.status_code == 403:

                body = response.text[:1000]

                # 인증키 노출 방지
                body = body.replace(key, "***")

                raise RuntimeError(
                    "HTTP 403 접근 거부. "
                    "인증키 승인상태, 키 종류, API 권한을 "
                    "확인하세요. 서버 응답: "
                    + body
                )

            if response.status_code == 401:

                raise RuntimeError(
                    "HTTP 401 인증 실패"
                )

            if response.status_code == 429:

                raise RuntimeError(
                    "HTTP 429 API 호출 한도 초과"
                )

            if response.status_code >= 500:

                raise RuntimeError(
                    f"HTTP {response.status_code} 서버 오류"
                )

            if response.status_code >= 400:

                raise RuntimeError(
                    f"HTTP {response.status_code} 요청 오류: "
                    f"{response.text[:500]}"
                )

            try:
                data = response.json()

            except ValueError:

                raise RuntimeError(
                    "JSON 변환 실패: "
                    + response.text[:500]
                )

            # API 자체 오류코드 확인
            parse_items(data)

            return data

        except Exception as error:

            last_error = error

            error_text = str(error)

            # 인증 및 권한 오류는 재시도하지 않습니다.
            if (
                "403" in error_text
                or "401" in error_text
                or "429" in error_text
            ):
                break

            if attempt < 2:

                delay = 2 ** attempt

                log(
                    f"API 재시도 "
                    f"{attempt + 1}/2: "
                    f"{error}"
                )

                time.sleep(delay)

    raise RuntimeError(str(last_error))


# =====================================================
# KRX 종목 조회
# =====================================================

def fetch_krx_pages(bas_dt=None):

    page = 1
    all_rows = []

    while True:

        params = {
            "pageNo": page,
            "numOfRows": 1000
        }

        if bas_dt:
            params["basDt"] = bas_dt

        data = request_api(
            KRX_URL,
            KRX_KEY,
            params
        )

        rows, total = parse_items(data)

        if not rows:
            break

        all_rows.extend(rows)

        log(
            f"KRX 페이지 {page}: "
            f"{len(all_rows):,}/{total:,}"
        )

        if total and len(all_rows) >= total:
            break

        if len(rows) < 1000:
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

    # 최근 기준일 조회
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

        except Exception as error:

            log(
                f"KRX {bas_dt} 조회 실패: {error}"
            )

    if not rows:
        raise RuntimeError(
            "KRX 종목정보 조회 실패"
        )

    df = pd.DataFrame(rows)

    required = [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno"
    ]

    missing = [
        x for x in required
        if x not in df.columns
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
        df["crno"].str.fullmatch(r"\d{13}", na=False)
    ]

    df = df.drop_duplicates(
        subset=["srtnCd"]
    )

    return df.reset_index(drop=True)


# =====================================================
# 재무정보 조회
# =====================================================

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
        params
    )

    rows, total = parse_items(data)

    if not rows:
        return []

    # 기업별 재무정보가 여러 페이지인 경우
    page = 2

    while len(rows) < total:

        next_params = {
            **params,
            "pageNo": page
        }

        next_data = request_api(
            FIN_URL,
            FIN_KEY,
            next_params
        )

        next_rows, _ = parse_items(next_data)

        if not next_rows:
            break

        rows.extend(next_rows)
        page += 1

        if page > 10:
            break

    return rows


def get_number(value):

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
# 재무제표 기준 구분
# =====================================================

def get_basis(row):

    code = str(
        row.get("fnclDcd", "")
    )

    name = str(
        row.get("fnclDcdNm", "")
    )

    if (
        "Consolidated" in code
        or "연결" in name
    ):
        return "연결"

    if (
        "Separate" in code
        or "별도" in name
    ):
        return "별도"

    return None


# =====================================================
# 기업별 3개년 재무정보 수집
# =====================================================

def collect_company(stock, years):

    crno = str(stock["crno"])

    financials = {}
    errors = []

    for year in years:

        try:

            rows = get_company_financial(
                crno,
                year
            )

            financials[year] = rows

        except Exception as error:

            financials[year] = []

            errors.append({
                "종목명": stock["itmsNm"],
                "종목코드": stock["srtnCd"],
                "법인등록번호": crno,
                "연도": year,
                "오류": str(error)
            })

    return stock, financials, errors


# =====================================================
# 기업별 조건 분석
# =====================================================

def analyze_company(stock, financials, years):

    year_data = {}

    for year in years:

        rows = financials.get(year, [])

        if not rows:
            return None

        choices = {}

        for row in rows:

            basis = get_basis(row)

            sales = get_number(
                row.get("enpSaleAmt")
            )

            profit = get_number(
                row.get("enpBzopPft")
            )

            if (
                basis is None
                or sales is None
                or profit is None
            ):
                continue

            choices[basis] = {
                "sales": sales,
                "profit": profit
            }

        year_data[year] = choices

    # 세 연도 모두 존재하는 동일한 기준 선택
    if all(
        "연결" in year_data[y]
        for y in years
    ):
        basis = "연결"

    elif all(
        "별도" in year_data[y]
        for y in years
    ):
        basis = "별도"

    else:
        return None

    selected = [
        year_data[y][basis]
        for y in years
    ]

    sales = [
        x["sales"] for x in selected
    ]

    profits = [
        x["profit"] for x in selected
    ]

    # 매출액 3년 연속 증가
    if not (
        sales[0] < sales[1] < sales[2]
    ):
        return None

    # 영업이익 3년 연속 흑자
    if not all(
        x > 0 for x in profits
    ):
        return None

    result = {
        "종목명": stock["itmsNm"],
        "종목코드": stock["srtnCd"],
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

    result["최근 매출 증가율(%)"] = round(
        (sales[2] / sales[1] - 1) * 100,
        2
    )

    result["3년 누적 매출 증가율(%)"] = round(
        (sales[2] / sales[0] - 1) * 100,
        2
    )

    return result


# =====================================================
# 검색 실행
# =====================================================

def main():

    import argparse

    parser = argparse.ArgumentParser()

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

    args = parser.parse_args()

    years = [
        args.end_year - 2,
        args.end_year - 1,
        args.end_year
    ]

    log("================================")
    log("국내 주식 백그라운드 검색 시작")
    log(f"검색연도: {years}")
    log(f"시장: {args.market}")
    log(f"동시 조회 기업 수: {MAX_WORKERS}")
    log("================================")

    if not FIN_KEY or not KRX_KEY:
        raise RuntimeError(
            "FIN_API_KEY 또는 KRX_API_KEY가 없습니다."
        )

    # 1. 종목 조회
    stocks = get_krx_stocks()

    if args.market != "ALL":

        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    stocks = stocks.reset_index(drop=True)

    total = len(stocks)

    log(f"검색 대상 종목: {total:,}개")

    # 예상 호출량
    estimated_calls = total * len(years)

    log(
        f"예상 재무정보 API 호출: "
        f"{estimated_calls:,}회"
    )

    if estimated_calls > 10000:

        raise RuntimeError(
            "예상 호출량이 10,000회를 초과합니다. "
            "시장별로 나누어 검색하세요."
        )

    # 2. 기업별 재무정보 수집
    results = []
    errors = []

    completed = 0
    matched = 0

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {
            executor.submit(
                collect_company,
                row,
                years
            ): row
            for _, row in stocks.iterrows()
        }

        for future in as_completed(futures):

            stock = futures[future]

            try:

                stock, financials, company_errors = (
                    future.result()
                )

                errors.extend(company_errors)

                result = analyze_company(
                    stock,
                    financials,
                    years
                )

                if result:
                    results.append(result)
                    matched += 1

            except Exception as error:

                errors.append({
                    "종목명": stock["itmsNm"],
                    "종목코드": stock["srtnCd"],
                    "법인등록번호": stock["crno"],
                    "연도": "",
                    "오류": str(error)
                })

            completed += 1

            if completed % 25 == 0 or completed == total:

                log(
                    f"검색 진행: {completed:,}/{total:,} "
                    f"· 조건 충족: {matched:,} "
                    f"· 오류: {len(errors):,}"
                )

    # 3. 결과 저장
    result_df = pd.DataFrame(results)

    if not result_df.empty:

        result_df = result_df.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

    result_df.to_csv(
        RESULT_DIR / "latest.csv",
        index=False,
        encoding="utf-8-sig"
    )

    error_df = pd.DataFrame(errors)

    error_df.to_csv(
        RESULT_DIR / "errors.csv",
        index=False,
        encoding="utf-8-sig"
    )

    # 4. 실행 정보 저장
    completed_at = datetime.now(
        local_tz
    ).isoformat()

    info = {
        "status": "success",
        "completed_at": completed_at,
        "years": years,
        "market": args.market,
        "total_stocks": total,
        "matched_stocks": len(result_df),
        "error_count": len(errors),
        "estimated_financial_calls": estimated_calls
    }

    save_json(
        "run_info.json",
        info
    )

    log("================================")
    log("검색 완료")
    log(f"검색 대상: {total:,}개")
    log(f"조건 충족: {len(result_df):,}개")
    log(f"오류: {len(errors):,}개")
    log("결과 저장 완료")
    log("================================")


if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        log(f"검색 실패: {error}")

        save_json(
            "failure.json",
            {
                "status": "failed",
                "error": str(error),
                "completed_at": datetime.now(
                    local_tz
                ).isoformat()
            }
        )

        raise
