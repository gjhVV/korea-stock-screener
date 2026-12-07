
import os
import re
import json
import time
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

MAX_WORKERS = 10
PAGE_SIZE = 1000
REQUEST_INTERVAL = 0.05
MAX_RETRIES = 2

RESULT_DIR = Path("results")
RESULT_DIR.mkdir(exist_ok=True)

KST = timezone(timedelta(hours=9))

thread_local = threading.local()
rate_lock = threading.Lock()
checkpoint_lock = threading.Lock()

last_request_time = 0.0


# =====================================================
# 2. 로그 및 파일 저장
# =====================================================

class FatalAPIError(Exception):
    pass


def log(message):
    now = datetime.now(KST).strftime("%H:%M:%S")
    print(f"{now} {message}", flush=True)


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
        r"serviceKey=[^&\s]+",
        "serviceKey=***",
        message
    )

    return message[:1500]


# =====================================================
# 3. HTTP 세션 및 요청 제한
# =====================================================

def get_session():

    if not hasattr(thread_local, "session"):

        session = requests.Session()

        session.headers.update({
            "User-Agent": "KoreaStockScreener/5.0",
            "Accept": "application/json"
        })

        thread_local.session = session

    return thread_local.session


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
# 4. API 응답 분석
# =====================================================

def parse_response(data):

    if not isinstance(data, dict):
        raise RuntimeError("API 응답 형식 오류")

    service_error = data.get(
        "OpenAPI_ServiceResponse"
    )

    if isinstance(service_error, dict):

        header = service_error.get(
            "cmmMsgHeader", {}
        )

        raise FatalAPIError(
            str(header.get("errMsg", "API 오류"))
            + " "
            + str(header.get("returnAuthMsg", ""))
        )

    response = data.get("response", data)

    if not isinstance(response, dict):
        raise RuntimeError("response 데이터 오류")

    header = response.get("header", {})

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

    body = response.get("body", {})

    if not isinstance(body, dict):
        return [], 0

    items = body.get("items", {})

    if not isinstance(items, dict):
        return [], int(
            body.get("totalCount", 0) or 0
        )

    rows = items.get("item", [])

    if isinstance(rows, dict):
        rows = [rows]

    if not isinstance(rows, list):
        rows = []

    total = int(
        body.get("totalCount", 0) or 0
    )

    return rows, total


# =====================================================
# 5. API 요청
# =====================================================

def request_api(url, key, params=None, api_name="API"):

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
                timeout=(10, 40)
            )

            if response.status_code in (401, 403):

                body = response.text[:1000]
                body = body.replace(key, "***")

                raise FatalAPIError(
                    f"{api_name} HTTP "
                    f"{response.status_code}: {body}"
                )

            if response.status_code == 429:

                raise FatalAPIError(
                    f"{api_name} HTTP 429: "
                    "API 호출 한도 초과"
                )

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

            delay = 2 ** attempt

            log(
                f"{api_name} 재시도 "
                f"{attempt + 1}/{MAX_RETRIES}: "
                f"{error}"
            )

            time.sleep(delay)

    raise RuntimeError(
        clean_error(last_error, key)
    )


# =====================================================
# 6. KRX 종목 조회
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
            raise RuntimeError("KRX 페이지 초과")

    return all_rows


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

            log(f"KRX 조회 실패: {error}")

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
        col for col in required
        if col not in df.columns
    ]

    if missing:
        raise RuntimeError(
            "KRX 필드 누락: " + ", ".join(missing)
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
        df["mrktCtg"].isin(["KOSPI", "KOSDAQ"])
    ]

    df = df[
        df["crno"].str.fullmatch(r"\d{13}", na=False)
    ]

    df = df.drop_duplicates(
        subset=["srtnCd"]
    )

    return df.reset_index(drop=True)


# =====================================================
# 7. 기업 재무정보 조회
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

        next_rows, _ = parse_response(next_data)

        if not next_rows:
            break

        rows.extend(next_rows)

        page += 1

        if page > 20:
            break

    return rows


# =====================================================
# 8. 재무 데이터 처리
# =====================================================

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


def get_basis(row):

    code = str(
        row.get("fnclDcd", "")
    ).strip()

    name = str(
        row.get("fnclDcdNm", "")
    ).strip()

    if "연결" in name or "Consolidated" in code:
        return "연결"

    if "별도" in name or "Separate" in code:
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
# 9. 중간 저장
# =====================================================

def save_checkpoint(path, run_key, stock, financials):

    record = {
        "run_key": run_key,
        "code": str(stock["srtnCd"]),
        "stock": stock,
        "financials": financials
    }

    with checkpoint_lock:

        with open(path, "a", encoding="utf-8") as f:

            f.write(
                json.dumps(
                    record,
                    ensure_ascii=False
                ) + "\n"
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

                if record.get("run_key") != run_key:
                    continue

                code = str(record["code"])

                cached[code] = record

            except Exception:
                continue

    return cached


# =====================================================
# 10. API 사전 점검
# =====================================================

def preflight(stocks, years):

    stock = stocks.iloc[0].to_dict()

    log(
        f"API 사전 점검: {stock['itmsNm']}"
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
            f"{year}년 응답 정상: {len(rows)}건"
        )

    return stock, financials


# =====================================================
# 11. 기업별 병렬 조회
# =====================================================

def collect_company(stock, years):

    financials = {}
    errors = []

    for year in years:

        try:

            rows = get_company_financial(
                stock["crno"],
                year
            )

            financials[str(year)] = (
                extract_financial(rows)
            )

        except FatalAPIError:
            raise

        except Exception as error:

            financials[str(year)] = {}

            errors.append({
                "종목명": stock["itmsNm"],
                "종목코드": stock["srtnCd"],
                "연도": year,
                "오류": clean_error(error, FIN_KEY)
            })

    return stock, financials, errors


# =====================================================
# 12. 매출 증가 및 영업이익 흑자 분석
# =====================================================

def analyze_company(stock, financials, years):

    for year in years:

        if not financials.get(str(year)):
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
# 13. 결과 저장
# =====================================================

def save_results(results, errors, years, market, total):

    df = pd.DataFrame(results)

    if not df.empty:

        df = df.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

    atomic_csv("latest.csv", df)

    error_df = pd.DataFrame(
        errors,
        columns=["종목명", "종목코드", "연도", "오류"]
    )

    atomic_csv("errors.csv", error_df)

    atomic_json(
        "latest.json",
        results
    )

    atomic_json(
        "run_info.json",
        {
            "status": "running",
            "updated_at": datetime.now(KST).isoformat(),
            "years": years,
            "market": market,
            "total_stocks": total,
            "matched_stocks": len(df),
            "error_count": len(errors),
            "workers": MAX_WORKERS
        }
    )


# =====================================================
# 14. 메인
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
        choices=["ALL", "KOSPI", "KOSDAQ"],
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

    run_key = f"{args.market}_{args.end_year}"

    checkpoint_path = (
        RESULT_DIR / f"checkpoint_{run_key}.jsonl"
    )

    log("================================")
    log("국내 주식 백그라운드 검색 시작")
    log(f"검색연도: {years}")
    log(f"시장: {args.market}")
    log(f"동시 조회: {MAX_WORKERS}")
    log(f"요청 간격: {REQUEST_INTERVAL}")
    log(f"이어 검색: {args.resume}")
    log("================================")

    if not FIN_KEY or not KRX_KEY:

        raise RuntimeError(
            "GitHub Secrets 인증키를 확인하세요."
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

    if total == 0:
        raise RuntimeError("검색 대상 없음")

    # 2. 체크포인트
    if not args.resume and checkpoint_path.exists():

        checkpoint_path.unlink()

    cached = load_checkpoint(
        checkpoint_path,
        run_key
    )

    log(
        f"기존 완료 데이터: {len(cached):,}개"
    )

    # 3. 사전 점검
    if not cached:

        stock, financials = preflight(
            stocks,
            years
        )

        save_checkpoint(
            checkpoint_path,
            run_key,
            stock,
            financials
        )

        cached[str(stock["srtnCd"])] = {
            "stock": stock,
            "financials": financials
        }

    # 4. 기존 데이터로 결과 복구
    results = []
    errors = []

    completed = 0

    for _, row in stocks.iterrows():

        stock = row.to_dict()
        code = str(stock["srtnCd"])

        record = cached.get(code)

        if record is None:
            continue

        result = analyze_company(
            stock,
            record["financials"],
            years
        )

        if result:
            results.append(result)

        completed += 1

    matched = len(results)

    pending = [
        row.to_dict()
        for _, row in stocks.iterrows()
        if str(row["srtnCd"]) not in cached
    ]

    log(
        f"기존 결과 복구: {completed:,}개"
    )

    log(
        f"신규 검색 대상: {len(pending):,}개"
    )

    estimated_calls = len(pending) * len(years)

    log(
        f"예상 신규 재무정보 호출: {estimated_calls:,}회"
    )

    # 5. 병렬 검색
    executor = ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    )

    futures = {
        executor.submit(
            collect_company,
            stock,
            years
        ): stock
        for stock in pending
    }

    try:

        for future in as_completed(futures):

            stock = futures[future]

            try:

                stock, financials, company_errors = (
                    future.result()
                )

                if company_errors:

                    errors.extend(company_errors)

                else:

                    # 오류가 없는 기업만 완료 처리
                    save_checkpoint(
                        checkpoint_path,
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
                        results.append(result)

                completed += 1

            except FatalAPIError:
                raise

            except Exception as error:

                errors.append({
                    "종목명": stock["itmsNm"],
                    "종목코드": stock["srtnCd"],
                    "오류": clean_error(error, FIN_KEY)
                })

                completed += 1

            if (
                completed % 50 == 0
                or completed == total
            ):

                matched = len(results)

                save_results(
                    results,
                    errors,
                    years,
                    args.market,
                    total
                )

                log(
                    f"검색 진행: {completed:,}/{total:,} "
                    f"· 조건 충족: {matched:,} "
                    f"· 오류: {len(errors):,}"
                )

    except Exception:

        for future in futures:
            future.cancel()

        raise

    finally:

        executor.shutdown(
            wait=True,
            cancel_futures=True
        )

    # 6. 최종 저장
    save_results(
        results,
        errors,
        years,
        args.market,
        total
    )

    atomic_json(
        "run_info.json",
        {
            "status": "success",
            "completed_at": datetime.now(KST).isoformat(),
            "years": years,
            "market": args.market,
            "total_stocks": total,
            "matched_stocks": len(results),
            "error_count": len(errors),
            "workers": MAX_WORKERS
        }
    )

    # 7. 오류 종목 재조회 목록
    retry_df = pd.DataFrame(errors)

    if not retry_df.empty:

        if "종목코드" in retry_df.columns:

            retry_df = retry_df.drop_duplicates(
                subset=["종목코드"]
            )

    atomic_csv(
        "retry_list.csv",
        retry_df
    )

    log("================================")
    log("검색 완료")
    log(f"검색 대상: {total:,}개")
    log(f"조건 충족: {len(results):,}개")
    log(f"오류: {len(errors):,}개")
    log("================================")


if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        message = clean_error(error, FIN_KEY)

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
