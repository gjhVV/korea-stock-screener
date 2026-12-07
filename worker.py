
import os
import sys
import json
import time
import argparse
from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd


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

PAGE_SIZE = 1000
MAX_WORKERS = 6

RESULT_DIR = Path("results")
RESULT_DIR.mkdir(exist_ok=True)


def log(message):
    print(
        datetime.now().strftime("%H:%M:%S"),
        message,
        flush=True
    )


def normalize(value):
    return str(value).strip().replace(".0", "")


def request_api(url, key, params=None):
    """API 호출, 재시도 및 오류 확인"""

    if not key:
        raise RuntimeError("API 인증키가 없습니다.")

    query = {
        **(params or {}),
        "serviceKey": key,
        "resultType": "json",
        "numOfRows": PAGE_SIZE
    }

    last_error = None

    for attempt in range(4):

        try:
            response = requests.get(
                url,
                params=query,
                timeout=(10, 45)
            )

            if response.status_code == 429:
                raise RuntimeError("HTTP 429: 호출 제한")

            response.raise_for_status()

            try:
                data = response.json()
            except ValueError:
                raise RuntimeError(
                    "JSON 응답이 아닙니다: "
                    + response.text[:300]
                )

            header = data.get(
                "response", {}
            ).get("header", {})

            code = str(
                header.get("resultCode", "00")
            )

            if code not in ("00", "0"):
                raise RuntimeError(
                    f"API {code}: "
                    f"{header.get('resultMsg', '')}"
                )

            return data

        except Exception as error:

            last_error = error

            if attempt == 3:
                break

            wait = min(2 ** attempt, 15)

            log(
                f"API 재시도 {attempt + 1}/3: "
                f"{error}"
            )

            time.sleep(wait)

    raise RuntimeError(str(last_error))


def parse_items(data):
    body = data.get(
        "response", {}
    ).get("body", {})

    items = body.get("items", {})

    if not isinstance(items, dict):
        return [], 0

    rows = items.get("item", [])

    if isinstance(rows, dict):
        rows = [rows]

    if not isinstance(rows, list):
        rows = []

    total = int(body.get("totalCount", 0) or 0)

    return rows, total


def fetch_pages(url, key, filters=None):
    """API 페이지 전체 조회"""

    page = 1
    rows_all = []

    while True:

        params = {
            **(filters or {}),
            "pageNo": page
        }

        data = request_api(
            url,
            key,
            params
        )

        rows, total = parse_items(data)

        if not rows:
            break

        rows_all.extend(rows)

        log(
            f"페이지 {page} 조회: "
            f"{len(rows_all):,}/{total:,}"
        )

        if total and len(rows_all) >= total:
            break

        if len(rows) < PAGE_SIZE:
            break

        page += 1

        if page > 1000:
            raise RuntimeError(
                "페이지 조회 한도 초과"
            )

        # API 호출 제한을 고려한 대기
        time.sleep(0.15)

    return rows_all


def get_krx_stocks():

    from datetime import date, timedelta

    log("KRX 상장종목 조회 시작")

    rows = []

    for offset in range(15):

        bas_dt = (
            date.today() - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:

            rows = fetch_pages(
                KRX_URL,
                KRX_KEY,
                {"basDt": bas_dt}
            )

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
            "KRX 응답 필드 누락: "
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

    df = df.drop_duplicates(
        subset=["srtnCd"]
    )

    return df.reset_index(drop=True)


def get_financial_year(year):
    """사업연도 전체 재무정보 조회"""

    log(f"{year}년 재무정보 조회 시작")

    rows = fetch_pages(
        FIN_URL,
        FIN_KEY,
        {"bizYear": str(year)}
    )

    if not rows:
        raise RuntimeError(
            f"{year}년 재무정보가 없습니다."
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
        col for col in required
        if col not in df.columns
    ]

    if missing:
        raise RuntimeError(
            f"{year}년 필드 누락: "
            + ", ".join(missing)
        )

    log(
        f"{year}년 재무정보 완료: "
        f"{len(df):,}건"
    )

    return df


def get_number(value):

    try:

        value = str(value).replace(",", "").strip()

        if value in ("", "-", "None", "nan"):
            return None

        return float(value)

    except (ValueError, TypeError):
        return None


def get_basis(row):

    code = str(row.get("fnclDcd", ""))
    name = str(row.get("fnclDcdNm", ""))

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


def prepare_financial(frames):

    records = []

    for year, df in frames.items():

        for _, row in df.iterrows():

            crno = normalize(
                row.get("crno", "")
            )

            sales = get_number(
                row.get("enpSaleAmt")
            )

            profit = get_number(
                row.get("enpBzopPft")
            )

            basis = get_basis(row)

            if (
                not crno
                or crno == "nan"
                or sales is None
                or profit is None
                or basis is None
            ):
                continue

            records.append({
                "crno": crno,
                "year": int(year),
                "sales": sales,
                "profit": profit,
                "basis": basis
            })

    return pd.DataFrame(records)


def scan_company(stock, grouped, years):

    crno = normalize(stock["crno"])

    company = grouped.get(crno, {})

    if not all(
        year in company for year in years
    ):
        return None

    if all(
        "연결" in company[year]
        for year in years
    ):
        basis = "연결"

    elif all(
        "별도" in company[year]
        for year in years
    ):
        basis = "별도"

    else:
        return None

    rows = [
        company[year][basis]
        for year in years
    ]

    sales = [
        row["sales"] for row in rows
    ]

    profits = [
        row["profit"] for row in rows
    ]

    if not (
        sales[0] < sales[1] < sales[2]
    ):
        return None

    if not all(
        value > 0 for value in profits
    ):
        return None

    return {
        "종목명": stock["itmsNm"],
        "종목코드": stock["srtnCd"],
        "시장": stock["mrktCtg"],
        "재무제표": basis,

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
        )
    }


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

    args = parser.parse_args()

    years = [
        args.end_year - 2,
        args.end_year - 1,
        args.end_year
    ]

    log("===== 검색 시작 =====")

    log(f"검색연도: {years}")
    log(f"시장: {args.market}")

    if not FIN_KEY or not KRX_KEY:
        raise RuntimeError(
            "GitHub Actions API Secrets가 없습니다."
        )

    # 1. KRX 종목 조회
    stocks = get_krx_stocks()

    if args.market != "ALL":

        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    log(
        f"검색 대상: {len(stocks):,}개"
    )

    # 2. 재무정보 연도별 조회
    frames = {}

    for year in years:
        frames[year] = get_financial_year(year)

    # 3. 재무 데이터 정리
    financial = prepare_financial(frames)

    if financial.empty:
        raise RuntimeError(
            "분석 가능한 재무정보가 없습니다."
        )

    log(
        f"분석 가능한 재무 레코드: "
        f"{len(financial):,}건"
    )

    # 4. 법인등록번호별 그룹화
    grouped = {}

    for _, row in financial.iterrows():

        grouped.setdefault(
            row["crno"], {}
        ).setdefault(
            row["year"], {}
        )[row["basis"]] = {
            "sales": row["sales"],
            "profit": row["profit"]
        }

    # 5. 종목별 조건 분석
    results = []
    completed = 0

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = [
            executor.submit(
                scan_company,
                row,
                grouped,
                years
            )
            for _, row in stocks.iterrows()
        ]

        for future in as_completed(futures):

            completed += 1

            result = future.result()

            if result:
                results.append(result)

            if completed % 100 == 0:

                log(
                    f"분석 진행: {completed:,}/"
                    f"{len(stocks):,} "
                    f"· 통과: {len(results):,}"
                )

    # 6. 결과 저장
    result_df = pd.DataFrame(results)

    if not result_df.empty:

        result_df = result_df.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

    csv_path = RESULT_DIR / "latest.csv"

    result_df.to_csv(
        csv_path,
        index=False,
        encoding="utf-8-sig"
    )

    now = datetime.now(
        timezone(timedelta(hours=9))
    )

    info = {
        "status": "success",
        "completed_at": now.isoformat(),
        "years": years,
        "market": args.market,
        "total_stocks": len(stocks),
        "financial_records": len(financial),
        "matched_stocks": len(result_df)
    }

    with open(
        RESULT_DIR / "run_info.json",
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            info,
            file,
            ensure_ascii=False,
            indent=2
        )

    log("===== 검색 완료 =====")

    log(
        f"최종 통과 종목: "
        f"{len(result_df):,}개"
    )

    log(
        f"결과 저장: {csv_path}"
    )


if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        log(
            f"검색 실패: {error}"
        )

        raise

