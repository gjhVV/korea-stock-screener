
from __future__ import annotations

import os
import re
import io
import json
import time
import zipfile
import argparse
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd


# =====================================================
# 1. 기본 설정
# =====================================================

VERSION = "11.0"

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

RESULT = Path("results")
CHECKPOINT = RESULT / "checkpoints"
CACHE = RESULT / "dart_cache"

for path in (RESULT, CHECKPOINT, CACHE):
    path.mkdir(parents=True, exist_ok=True)

KST = timezone(timedelta(hours=9))

MAX_WORKERS = max(
    1, min(int(os.getenv("MAX_WORKERS", "3")), 5)
)

PAGE_SIZE = 1000
TIMEOUT = (15, 60)
RETRIES = 5

thread_local = threading.local()
rate_lock = threading.Lock()
checkpoint_lock = threading.Lock()

last_request = 0.0
REQUEST_INTERVAL = 1.0


# =====================================================
# 2. 공통 함수
# =====================================================

def log(message):
    print(
        f"[{datetime.now(KST):%Y-%m-%d %H:%M:%S}] {message}",
        flush=True
    )


def session():
    if not hasattr(thread_local, "session"):
        s = requests.Session()
        s.headers.update({
            "User-Agent": f"KoreaStockScreener/{VERSION}"
        })
        thread_local.session = s

    return thread_local.session


def wait_rate():
    global last_request

    with rate_lock:
        now = time.monotonic()
        delay = REQUEST_INTERVAL - (now - last_request)

        if delay > 0:
            time.sleep(delay)

        last_request = time.monotonic()


def number(value):
    if value is None:
        return None

    try:
        value = str(value).replace(",", "").replace("%", "").strip()

        if value.lower() in ("", "-", "none", "nan", "null"):
            return None

        result = float(value)

        if not pd.notna(result):
            return None

        if result in (float("inf"), float("-inf")):
            return None

        return result

    except (ValueError, TypeError):
        return None


def atomic_json(filename, data):
    path = Path(filename)

    if not path.is_absolute():
        path = RESULT / path

    path.parent.mkdir(parents=True, exist_ok=True)

    temp = path.with_name(path.name + ".tmp")

    with open(temp, "w", encoding="utf-8") as f:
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


def atomic_csv(filename, df):
    path = RESULT / filename
    temp = path.with_name(path.stem + ".tmp.csv")

    df.to_csv(
        temp,
        index=False,
        encoding="utf-8-sig"
    )

    os.replace(temp, path)


def clean_error(error):
    message = str(error)

    for key in (FIN_KEY, KRX_KEY, DART_KEY):
        if key:
            message = message.replace(key, "***")

    message = re.sub(
        r"(serviceKey|crtfc_key)=[^&\s]+",
        r"\1=***",
        message
    )

    return message[:1000]


# =====================================================
# 3. 공공데이터 API
# =====================================================

def public_request(url, key, params, name):
    if not key:
        raise RuntimeError(f"{name} API 키가 없습니다.")

    query = {
        **params,
        "serviceKey": key,
        "resultType": "json"
    }

    for attempt in range(RETRIES + 1):
        try:
            wait_rate()

            response = session().get(
                url,
                params=query,
                timeout=TIMEOUT
            )

            if response.status_code in (401, 403):
                raise RuntimeError(
                    f"{name} 인증 오류: HTTP {response.status_code}"
                )

            if response.status_code == 429:
                raise RuntimeError(f"{name} 호출 제한")

            response.raise_for_status()

            data = response.json()

            response_data = data.get("response", data)

            header = response_data.get("header", {})

            if header:
                code = str(header.get("resultCode", "00"))

                if code not in ("00", "0"):
                    raise RuntimeError(
                        f"{name}: {header.get('resultMsg', code)}"
                    )

            return data

        except Exception:
            if attempt == RETRIES:
                raise

            delay = min(2 ** attempt, 30)
            log(f"{name} 재시도 {attempt + 1}/{RETRIES}")
            time.sleep(delay)


def parse_public(data):
    response_data = data.get("response", data)
    body = response_data.get("body", {})

    if not isinstance(body, dict):
        return [], 0

    items = body.get("items", {})
    rows = items.get("item", []) if isinstance(items, dict) else []

    if isinstance(rows, dict):
        rows = [rows]

    if not isinstance(rows, list):
        rows = []

    return rows, int(body.get("totalCount", 0) or 0)


# =====================================================
# 4. KRX 종목 조회
# =====================================================

def get_stocks():
    from datetime import date, timedelta

    rows = []

    for offset in range(15):
        bas_dt = (
            date.today() - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:
            page = 1
            current = []

            while True:
                data = public_request(
                    KRX_URL,
                    KRX_KEY,
                    {
                        "basDt": bas_dt,
                        "pageNo": page,
                        "numOfRows": PAGE_SIZE
                    },
                    "KRX"
                )

                items, total = parse_public(data)

                if not items:
                    break

                current.extend(items)

                if total and len(current) >= total:
                    break

                if len(items) < PAGE_SIZE:
                    break

                page += 1

                if page > 100:
                    raise RuntimeError("KRX 페이지 제한 초과")

            if current:
                rows = current
                log(f"KRX 기준일 {bas_dt}: {len(rows)}개")
                break

        except Exception as error:
            log(f"KRX 조회 재시도: {clean_error(error)}")

    if not rows:
        raise RuntimeError("KRX 상장종목 조회 실패")

    df = pd.DataFrame(rows)

    required = ["srtnCd", "itmsNm", "mrktCtg", "crno"]

    for col in required:
        if col not in df.columns:
            raise RuntimeError(f"KRX 필드 누락: {col}")

    df = df.dropna(subset=required).copy()

    df["srtnCd"] = (
        df["srtnCd"].astype(str)
        .str.replace(r"\.0$", "", regex=True)
        .str.zfill(6)
    )

    df["crno"] = (
        df["crno"].astype(str)
        .str.replace(r"\.0$", "", regex=True)
        .str.strip()
    )

    df = df[
        df["mrktCtg"].isin(["KOSPI", "KOSDAQ"])
        & df["srtnCd"].str.fullmatch(r"\d{6}", na=False)
        & df["crno"].str.fullmatch(r"\d{13}", na=False)
    ]

    df = df.drop_duplicates("srtnCd")

    return df.reset_index(drop=True)


# =====================================================
# 5. 연간 재무정보
# =====================================================

def get_annual_financial(crno, year):
    rows = []
    page = 1

    while True:
        data = public_request(
            FIN_URL,
            FIN_KEY,
            {
                "crno": str(crno),
                "bizYear": str(year),
                "pageNo": page,
                "numOfRows": PAGE_SIZE
            },
            "FIN"
        )

        items, total = parse_public(data)

        if not items:
            break

        rows.extend(items)

        if total and len(rows) >= total:
            break

        if len(items) < PAGE_SIZE:
            break

        page += 1

        if page > 100:
            raise RuntimeError("FIN 페이지 제한 초과")

    return rows


def basis(row):
    name = str(row.get("fnclDcdNm", "")).strip()
    code = str(row.get("fnclDcd", "")).strip().upper()

    if "연결" in name or "CONSOLIDATED" in code:
        return "연결"

    if "별도" in name or "SEPARATE" in code:
        return "별도"

    return None


def extract_annual(rows):
    candidates = {"연결": [], "별도": []}

    for row in rows:
        b = basis(row)

        if not b:
            continue

        sales = number(row.get("enpSaleAmt"))
        profit = number(row.get("enpBzopPft"))

        if sales is None or profit is None:
            continue

        candidates[b].append((sales, profit))

    result = {}

    for b, values in candidates.items():
        unique = set(values)

        if len(unique) == 1:
            sales, profit = next(iter(unique))

            result[b] = {
                "sales": sales,
                "profit": profit
            }

    return result


# =====================================================
# 6. 연간 체크포인트
# =====================================================

def annual_checkpoint(run_key):
    return CHECKPOINT / f"annual_{run_key}.json"


def load_annual_checkpoint(path):
    if not path.exists():
        return {}

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)

        return data if isinstance(data, dict) else {}

    except Exception:
        return {}


def save_annual_checkpoint(path, data):
    atomic_json(path, data)


# =====================================================
# 7. 연간 분석
# =====================================================

def analyze_annual(stock, financials, years):
    selected_basis = None

    for candidate in ("연결", "별도"):
        if all(
            candidate in financials.get(str(year), {})
            for year in years
        ):
            selected_basis = candidate
            break

    if not selected_basis:
        return None

    records = [
        financials[str(year)][selected_basis]
        for year in years
    ]

    sales = [number(x["sales"]) for x in records]
    profits = [number(x["profit"]) for x in records]

    if any(x is None or x <= 0 for x in sales):
        return None

    if any(x is None or x <= 0 for x in profits):
        return None

    if not sales[0] < sales[1] < sales[2]:
        return None

    result = {
        "종목명": stock["itmsNm"],
        "종목코드": stock["srtnCd"],
        "시장": stock["mrktCtg"],
        "재무제표": selected_basis
    }

    for i, year in enumerate(years):
        result[f"{year} 매출(억원)"] = round(sales[i] / 1e8, 2)
        result[f"{year} 영업이익(억원)"] = round(profits[i] / 1e8, 2)
        result[f"{year} 영업이익률(%)"] = round(
            profits[i] / sales[i] * 100, 2
        )

    result["최근 매출 증가율(%)"] = round(
        (sales[2] / sales[1] - 1) * 100, 2
    )

    result["3년 누적 매출 증가율(%)"] = round(
        (sales[2] / sales[0] - 1) * 100, 2
    )

    result["최근 영업이익 증가율(%)"] = round(
        (profits[2] / profits[1] - 1) * 100, 2
    )

    return result


# =====================================================
# 8. 연간 검색
# =====================================================

def run_annual(args):
    years = [
        args.end_year - 2,
        args.end_year - 1,
        args.end_year
    ]

    run_key = f"{args.market}_{args.end_year}"
    checkpoint_path = annual_checkpoint(run_key)

    if not args.resume:
        checkpoint_path.unlink(missing_ok=True)

    cached = load_annual_checkpoint(checkpoint_path)

    stocks = get_stocks()

    if args.market != "ALL":
        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    stocks = stocks.reset_index(drop=True)

    if stocks.empty:
        raise RuntimeError("검색 대상 종목이 없습니다.")

    log(f"연간 검색 시작: {years}")
    log(f"검색 대상: {len(stocks)}")

    results = []
    errors = []
    no_data = []

    def collect(stock):
        code = str(stock["srtnCd"])
        financials = cached.get(code, {})

        for year in years:
            key = str(year)

            if key in financials:
                continue

            rows = get_annual_financial(
                stock["crno"], year
            )

            financials[key] = extract_annual(rows)

        return code, financials

    pending = []

    for _, row in stocks.iterrows():
        stock = row.to_dict()
        code = str(stock["srtnCd"])

        if code in cached and all(
            str(y) in cached[code] for y in years
        ):
            result = analyze_annual(
                stock, cached[code], years
            )

            if result:
                results.append(result)

            continue

        pending.append(stock)

    total = len(pending)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(collect, stock): stock
            for stock in pending
        }

        for index, future in enumerate(as_completed(futures), 1):
            stock = futures[future]
            code = str(stock["srtnCd"])

            try:
                code, financials = future.result()

                with checkpoint_lock:
                    cached[code] = financials
                    save_annual_checkpoint(
                        checkpoint_path, cached
                    )

                result = analyze_annual(
                    stock, financials, years
                )

                if result:
                    results.append(result)
                else:
                    no_data.append({
                        "종목명": stock["itmsNm"],
                        "종목코드": code,
                        "사유": "검색 조건 미충족 또는 재무정보 부족"
                    })

            except Exception as error:
                errors.append({
                    "종목명": stock["itmsNm"],
                    "종목코드": code,
                    "오류": clean_error(error)
                })

            if index % 10 == 0 or index == total:
                save_annual_outputs(
                    results, errors, no_data,
                    years, args.market,
                    len(stocks), len(stocks) - total + index,
                    "running"
                )

                log(f"연간 진행: {index}/{total}")

    status = "success" if not errors else "partial"

    save_annual_outputs(
        results, errors, no_data,
        years, args.market,
        len(stocks), len(stocks), status
    )

    log(f"연간 검색 완료: {len(results)}개 충족")


def save_annual_outputs(
    results, errors, no_data,
    years, market, total, completed, status
):
    df = pd.DataFrame(results)

    if not df.empty:
        df = df.drop_duplicates("종목코드")
        df = df.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

    atomic_csv("latest.csv", df)
    atomic_csv("errors.csv", pd.DataFrame(errors))
    atomic_csv("no_data.csv", pd.DataFrame(no_data))

    atomic_json(
        "latest.json",
        df.to_dict(orient="records")
    )

    atomic_json(
        "run_info.json",
        {
            "version": VERSION,
            "status": status,
            "years": years,
            "market": market,
            "total_stocks": total,
            "completed_stocks": completed,
            "matched_stocks": len(df),
            "error_count": len(errors),
            "updated_at": datetime.now(KST).isoformat()
        }
    )


# =====================================================
# 9. DART API
# =====================================================

REPORT_CODES = {
    "Q1": "11013",
    "Q2": "11012",
    "Q3": "11014",
    "FY": "11011"
}


def dart_request(endpoint, params):
    if not DART_KEY:
        raise RuntimeError("DART API 키가 없습니다.")

    for attempt in range(RETRIES + 1):
        try:
            wait_rate()

            response = session().get(
                f"{DART_URL}/{endpoint}",
                params={
                    **params,
                    "crtfc_key": DART_KEY
                },
                timeout=TIMEOUT
            )

            response.raise_for_status()
            data = response.json()

            status = str(data.get("status", ""))

            if status == "000":
                return data.get("list", [])

            if status == "013":
                return []

            if status in ("020", "021", "100", "101", "800"):
                raise RuntimeError(
                    f"DART 인증 또는 호출 오류: {status}"
                )

            raise RuntimeError(
                f"DART 응답 오류: {status} {data.get('message', '')}"
            )

        except Exception:
            if attempt == RETRIES:
                raise

            time.sleep(min(2 ** attempt, 30))


def get_corp_codes():
    cache_file = RESULT / "corp_code.json"

    if cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))

            updated = datetime.fromisoformat(data["updated_at"])

            if (
                data.get("status") == "success"
                and (datetime.now(KST) - updated).days < 30
            ):
                return data["codes"]

        except Exception:
            pass

    wait_rate()

    response = session().get(
        f"{DART_URL}/corpCode.xml",
        params={"crtfc_key": DART_KEY},
        timeout=TIMEOUT
    )

    response.raise_for_status()

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        xml = archive.read("CORPCODE.xml")

    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml)
    codes = {}

    for item in root.findall("list"):
        stock = (item.findtext("stock_code") or "").strip()
        corp = (item.findtext("corp_code") or "").strip()

        if re.fullmatch(r"\d{6}", stock) and re.fullmatch(r"\d{8}", corp):
            codes[stock] = corp

    if not codes:
        raise RuntimeError("DART 기업코드가 없습니다.")

    atomic_json(
        "corp_code.json",
        {
            "status": "success",
            "codes": codes,
            "updated_at": datetime.now(KST).isoformat()
        }
    )

    return codes


def dart_metrics(rows):
    sales = []
    profits = []

    sales_names = {"매출액", "수익(매출액)", "영업수익"}
    profit_names = {"영업이익", "영업이익(손실)"}

    for row in rows:
        name = str(row.get("account_nm", "")).strip()
        account = str(row.get("account_id", "")).strip()

        value = number(row.get("thstrm_amount"))

        if value is None:
            continue

        if name in sales_names or account in (
            "ifrs-full_Revenue", "ifrs_Revenue", "Revenue"
        ):
            sales.append(value)

        if name in profit_names or account in (
            "ifrs-full_ProfitLossFromOperatingActivities",
            "dart_OperatingIncomeLoss",
            "OperatingIncomeLoss"
        ):
            profits.append(value)

    if len(set(sales)) != 1 or len(set(profits)) != 1:
        return None

    return {
        "sales": sales[0],
        "profit": profits[0]
    }


def get_dart_year(corp, year, fs):
    result = {}

    for period, report in REPORT_CODES.items():
        rows = dart_request(
            "fnlttSinglAcntAll.json",
            {
                "corp_code": corp,
                "bsns_year": str(year),
                "reprt_code": report,
                "fs_div": fs
            }
        )

        metric = dart_metrics(rows)

        if metric:
            result[period] = metric

    return result


def quarter_conversion(data):
    output = {}

    q1 = data.get("Q1")
    q2 = data.get("Q2")
    q3 = data.get("Q3")
    fy = data.get("FY")

    if q1:
        output["1분기"] = q1

    if q1 and q2:
        output["2분기"] = {
            "sales": q2["sales"] - q1["sales"],
            "profit": q2["profit"] - q1["profit"]
        }

    if q2 and q3:
        output["3분기"] = {
            "sales": q3["sales"] - q2["sales"],
            "profit": q3["profit"] - q2["profit"]
        }

    if q3 and fy:
        output["4분기"] = {
            "sales": fy["sales"] - q3["sales"],
            "profit": fy["profit"] - q3["profit"]
        }

    return output


# =====================================================
# 10. 분기 검색
# =====================================================

def run_quarterly(args):
    if not DART_KEY:
        log("DART 키가 없어 분기 검색을 건너뜁니다.")
        return

    years = args.quarterly_years

    if len(years) != 2 or years[0] >= years[1]:
        raise ValueError("분기 비교연도를 확인하세요.")

    stocks = get_stocks()

    if args.market != "ALL":
        stocks = stocks[
            stocks["mrktCtg"] == args.market
        ]

    corp_codes = get_corp_codes()

    run_key = f"{args.market}_{years[0]}_{years[1]}"
    checkpoint_file = CHECKPOINT / f"quarterly_{run_key}.json"

    cached = {}

    if args.resume and checkpoint_file.exists():
        try:
            cached = json.loads(
                checkpoint_file.read_text(encoding="utf-8")
            )
        except Exception:
            cached = {}

    results = []
    errors = []
    no_data = []

    for index, (_, row) in enumerate(stocks.iterrows(), 1):
        stock = row.to_dict()
        code = str(stock["srtnCd"])

        if code in cached:
            result = cached[code]
        else:
            corp = corp_codes.get(code)

            if not corp:
                no_data.append({
                    "종목명": stock["itmsNm"],
                    "종목코드": code,
                    "사유": "DART 기업코드 없음"
                })
                continue

            result = None
            error_messages = []

            for fs, basis_name in (("CFS", "연결"), ("OFS", "별도")):
                try:
                    yearly = {
                        str(year): get_dart_year(corp, year, fs)
                        for year in years
                    }

                    if any(yearly[str(y)] for y in years):
                        result = {
                            "종목명": stock["itmsNm"],
                            "종목코드": code,
                            "시장": stock["mrktCtg"],
                            "재무제표": basis_name,
                            "연도별": {
                                str(y): quarter_conversion(yearly[str(y)])
                                for y in years
                            }
                        }
                        break

                except Exception as error:
                    error_messages.append(clean_error(error))

            if result is None:
                errors.append({
                    "종목명": stock["itmsNm"],
                    "종목코드": code,
                    "오류": " | ".join(error_messages)
                })
                continue

            cached[code] = result
            atomic_json(checkpoint_file, cached)

        old = result["연도별"].get(str(years[0]), {})
        new = result["연도별"].get(str(years[1]), {})

        for quarter in ("1분기", "2분기", "3분기", "4분기"):
            a = old.get(quarter)
            b = new.get(quarter)

            if not a or not b:
                continue

            old_sales = number(a["sales"])
            new_sales = number(b["sales"])
            old_profit = number(a["profit"])
            new_profit = number(b["profit"])

            if (
                old_sales is None or new_sales is None
                or old_profit is None or new_profit is None
                or old_sales <= 0 or new_sales <= 0
            ):
                continue

            results.append({
                "종목명": result["종목명"],
                "종목코드": code,
                "시장": result["시장"],
                "재무제표": result["재무제표"],
                "분기": quarter,
                "비교기간": f"{years[0]} vs {years[1]}",
                f"{years[0]}년 매출(억원)": round(old_sales / 1e8, 2),
                f"{years[1]}년 매출(억원)": round(new_sales / 1e8, 2),
                f"{years[0]}년 영업이익(억원)": round(old_profit / 1e8, 2),
                f"{years[1]}년 영업이익(억원)": round(new_profit / 1e8, 2),
                "매출 증가율(%)": round(
                    (new_sales / old_sales - 1) * 100, 2
                ),
                "영업이익 증가율(%)": (
                    round((new_profit / old_profit - 1) * 100, 2)
                    if old_profit != 0 else None
                ),
                "영업이익률(%)": round(
                    new_profit / new_sales * 100, 2
                )
            })

        if index % 10 == 0:
            log(f"분기 진행: {index}/{len(stocks)}")

    df = pd.DataFrame(results)

    if not df.empty:
        df = df.sort_values(
            "매출 증가율(%)",
            ascending=False
        )

    atomic_csv("quarterly.csv", df)
    atomic_csv("quarterly_detail.csv", df)
    atomic_csv("quarterly_top.csv", df.head(50))
    atomic_csv("quarterly_errors.csv", pd.DataFrame(errors))
    atomic_csv("quarterly_no_data.csv", pd.DataFrame(no_data))

    atomic_json(
        "quarterly.json",
        df.to_dict(orient="records")
    )

    atomic_json(
        "quarterly_run_info.json",
        {
            "version": VERSION,
            "status": "partial" if errors else "success",
            "years": years,
            "total_stocks": len(stocks),
            "matched_rows": len(df),
            "errors": len(errors),
            "updated_at": datetime.now(KST).isoformat()
        }
    )

    log(f"분기 검색 완료: {len(df)}개 행")


# =====================================================
# 11. 통합 데이터
# =====================================================

def build_integrated_dataset():
    frames = []

    annual_path = RESULT / "latest.csv"
    quarterly_path = RESULT / "quarterly_detail.csv"

    if annual_path.exists():
        annual = pd.read_csv(
            annual_path,
            encoding="utf-8-sig"
        )

        if not annual.empty:
            annual.insert(0, "데이터 유형", "연간")
            frames.append(annual)

    if quarterly_path.exists():
        quarterly = pd.read_csv(
            quarterly_path,
            encoding="utf-8-sig"
        )

        if not quarterly.empty:
            quarterly.insert(0, "데이터 유형", "분기")
            frames.append(quarterly)

    combined = (
        pd.concat(frames, ignore_index=True, sort=False)
        if frames else pd.DataFrame()
    )

    atomic_csv("annual_quarterly.csv", combined)

    atomic_json(
        "annual_quarterly.json",
        combined.to_dict(orient="records")
    )

    return combined


# =====================================================
# 12. 메인
# =====================================================

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--end-year", type=int, default=2025)

    parser.add_argument(
        "--market",
        choices=["ALL", "KOSPI", "KOSDAQ"],
        default="ALL"
    )

    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--quarterly", action="store_true")
    parser.add_argument("--quarterly-years", default="2024,2025")

    args = parser.parse_args()

    if not FIN_KEY or not KRX_KEY:
        raise RuntimeError(
            "FIN_API_KEY와 KRX_API_KEY가 필요합니다."
        )

    args.quarterly_years = [
        int(x.strip())
        for x in args.quarterly_years.split(",")
    ]

    if args.quarterly:
        if not DART_KEY:
            log("DART API 키 없음. 분기 검색을 건너뜁니다.")
        else:
            run_quarterly(args)
    else:
        run_annual(args)

    build_integrated_dataset()

    log("작업 완료")


if __name__ == "__main__":
    try:
        main()

    except KeyboardInterrupt:
        log("사용자에 의해 중단되었습니다.")
        raise

    except Exception as error:
        message = clean_error(error)

        log("실행 실패: " + message)

        try:
            atomic_json(
                "failure.json",
                {
                    "version": VERSION,
                    "status": "failed",
                    "error": message,
                    "updated_at": datetime.now(KST).isoformat()
                }
            )
        except Exception:
            pass

        raise
