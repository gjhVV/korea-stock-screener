
import os
import re
import sys
import json
import time
import argparse
import logging
import zipfile
import xml.etree.ElementTree as ET

from io import BytesIO
from pathlib import Path
from datetime import date, timedelta

import requests
import pandas as pd


# ============================================================
# 1. 기본 설정
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

RESULT_DIR = BASE_DIR / "results"
CHECKPOINT_DIR = RESULT_DIR / "checkpoints"

RESULT_DIR.mkdir(parents=True, exist_ok=True)
CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)

DART_API_KEY = os.getenv("DART_API_KEY", "").strip()
KRX_KEY = os.getenv("KRX_API_KEY", "").strip()

KRX_API_URL = os.getenv("KRX_API_URL", "").strip()

DART_API_URL = os.getenv(
    "DART_API_URL",
    "https://opendart.fss.or.kr/api"
).strip()

REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
REQUEST_INTERVAL = 0.15

AMOUNT_DIVISOR = 100_000_000

MARKETS = [
    "ALL",
    "KOSPI",
    "KOSDAQ",
    "KONEX",
]

REPORT_CODES = {
    1: "11013",
    2: "11012",
    3: "11014",
    4: "11011",
}


# ============================================================
# 2. 로깅
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

logger = logging.getLogger("stock-worker")


def log(message):
    logger.info(message)


class FatalAPIError(RuntimeError):
    pass


def clean_error(error, secret=None):

    message = str(error)

    if secret:
        message = message.replace(secret, "***")

    return message[:1000]


# ============================================================
# 3. HTTP 요청
# ============================================================

SESSION = requests.Session()

SESSION.headers.update({
    "User-Agent": "KoreaStockScreener/2.0",
    "Accept": "application/json",
})


def request_json(url, params=None, secret=None):

    if not url:
        raise RuntimeError("API URL이 설정되지 않았습니다.")

    last_error = None

    for attempt in range(MAX_RETRIES):

        try:

            response = SESSION.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT
            )

            if response.status_code in (401, 403):
                raise FatalAPIError("API HTTP 인증 실패")

            if response.status_code == 429:
                time.sleep(2 ** attempt)
                continue

            response.raise_for_status()

            try:
                data = response.json()
            except ValueError as error:
                raise RuntimeError(
                    "API JSON 응답 오류"
                ) from error

            return data

        except FatalAPIError:
            raise

        except requests.RequestException as error:

            last_error = error

            if attempt < MAX_RETRIES - 1:
                time.sleep(2 ** attempt)

    raise RuntimeError(
        "API 요청 실패: " + clean_error(last_error, secret)
    )


# ============================================================
# 4. 데이터 정규화
# ============================================================

def normalize_stock_code(value):

    if value is None or pd.isna(value):
        return None

    raw = str(value).strip()

    raw = re.sub(r"\.0$", "", raw)
    raw = re.sub(r"\s+", "", raw)

    if not re.fullmatch(r"\d{1,6}", raw):
        return None

    return raw.zfill(6)


def normalize_market(value):

    if value is None or pd.isna(value):
        return "UNKNOWN"

    raw = str(value).strip().upper()

    normalized = re.sub(
        r"[\s_-]+",
        "",
        raw
    )

    mapping = {
        "KOSPI": "KOSPI",
        "코스피": "KOSPI",
        "유가증권": "KOSPI",
        "유가증권시장": "KOSPI",

        "KOSDAQ": "KOSDAQ",
        "코스닥": "KOSDAQ",
        "코스닥시장": "KOSDAQ",

        "KONEX": "KONEX",
        "코넥스": "KONEX",
        "코넥스시장": "KONEX",
    }

    return mapping.get(normalized, "UNKNOWN")


def normalize_corp_code(value):

    if value is None or pd.isna(value):
        return None

    raw = str(value).strip()

    if re.fullmatch(r"\d{8}", raw):
        return raw

    return None


def parse_amount(value):

    if value is None or pd.isna(value):
        return None

    raw = str(value).strip()

    if raw in ("", "-", "nan", "None"):
        return None

    raw = raw.replace(",", "")

    try:
        return float(raw)
    except ValueError:
        return None


def to_eok(value):

    amount = parse_amount(value)

    if amount is None:
        return None

    return amount / AMOUNT_DIVISOR


# ============================================================
# 5. CSV 안전 저장
# ============================================================

def save_records(records, path):

    if records is None:
        return

    df = (
        records.copy()
        if isinstance(records, pd.DataFrame)
        else pd.DataFrame(records)
    )

    path = Path(path)

    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temporary = path.with_suffix(
        path.suffix + ".tmp"
    )

    df.to_csv(
        temporary,
        index=False,
        encoding="utf-8-sig"
    )

    temporary.replace(path)


# ============================================================
# 6. KRX API 페이지 수집
# ============================================================

def fetch_krx_pages(bas_dt):

    if not KRX_API_URL:
        raise RuntimeError("KRX_API_URL이 없습니다.")

    if not KRX_KEY:
        raise FatalAPIError("KRX_API_KEY가 없습니다.")

    rows = []

    page = 1
    page_size = 1000

    while True:

        params = {
            "serviceKey": KRX_KEY,
            "basDt": bas_dt,
            "pageNo": page,
            "numOfRows": page_size,
            "resultType": "json",
        }

        data = request_json(
            KRX_API_URL,
            params,
            KRX_KEY
        )

        body = data.get("response", data)

        header = body.get("header", {})

        result_code = str(
            header.get("resultCode", "00")
        )

        if result_code not in ("00", "0", "200"):
            raise RuntimeError(
                "KRX API 오류: "
                + str(header.get("resultMsg", ""))
            )

        response_body = body.get("body", {})

        items = response_body.get("items", {})

        if isinstance(items, dict):
            items = items.get("item", [])

        if isinstance(items, dict):
            items = [items]

        if not items:
            break

        rows.extend(items)

        total_count = response_body.get("totalCount")

        if total_count is not None:

            if len(rows) >= int(total_count):
                break

        if len(items) < page_size:
            break

        page += 1

        time.sleep(REQUEST_INTERVAL)

    return rows


# ============================================================
# 7. KRX 전체 종목 수집
# ============================================================

def get_krx_stocks():

    log("KRX 종목 수집 시작")

    selected_rows = []
    selected_date = None
    last_error = None

    required = [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
    ]

    for offset in range(15):

        bas_dt = (
            date.today() - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:

            candidate = fetch_krx_pages(bas_dt)

            if not candidate:
                continue

            df = pd.DataFrame(candidate)

            if not all(col in df.columns for col in required):
                continue

            df["srtnCd"] = df["srtnCd"].apply(
                normalize_stock_code
            )

            df = df[
                df["srtnCd"].notna()
                & df["itmsNm"].notna()
            ].copy()

            if df.empty:
                continue

            selected_rows = df.to_dict("records")
            selected_date = bas_dt

            break

        except FatalAPIError:
            raise

        except Exception as error:

            last_error = error

            log(
                f"KRX 조회 실패 {bas_dt}: "
                + clean_error(error, KRX_KEY)
            )

    if not selected_rows:

        raise RuntimeError(
            "KRX 종목 수집 실패: "
            + clean_error(last_error, KRX_KEY)
        )

    df = pd.DataFrame(selected_rows)

    for col in ["srtnCd", "itmsNm", "mrktCtg", "crno"]:

        if col not in df.columns:
            df[col] = ""

        df[col] = (
            df[col]
            .fillna("")
            .astype(str)
            .str.strip()
        )

    df["srtnCd"] = df["srtnCd"].apply(
        normalize_stock_code
    )

    df["itmsNm"] = (
        df["itmsNm"]
        .str.replace(r"\s+", " ", regex=True)
        .str.strip()
    )

    df["crno"] = (
        df["crno"]
        .str.replace(r"\.0$", "", regex=True)
        .str.replace(r"[^0-9]", "", regex=True)
    )

    df["crno_valid"] = df["crno"].str.fullmatch(
        r"\d{13}",
        na=False
    )

    df["market_raw"] = df["mrktCtg"]

    df["mrktCtg"] = df["market_raw"].apply(
        normalize_market
    )

    df = df[
        df["srtnCd"].notna()
        & df["itmsNm"].ne("")
    ].copy()

    if df.empty:
        raise RuntimeError("유효한 KRX 종목이 없습니다.")

    # 중복 종목 기록
    duplicate_df = df[
        df.duplicated(
            subset=["srtnCd"],
            keep=False
        )
    ].copy()

    save_records(
        duplicate_df,
        RESULT_DIR / "krx_duplicates.csv"
    )

    # 시장 충돌 기록
    conflict_codes = (
        df.groupby("srtnCd")["mrktCtg"]
        .nunique()
    )

    conflict_codes = conflict_codes[
        conflict_codes > 1
    ].index

    conflict_df = df[
        df["srtnCd"].isin(conflict_codes)
    ].copy()

    save_records(
        conflict_df,
        RESULT_DIR / "krx_market_conflicts.csv"
    )

    # 대표 종목 선택
    df["_crno_priority"] = (
        ~df["crno_valid"]
    ).astype(int)

    df["_market_priority"] = (
        df["mrktCtg"]
        .map({
            "KOSPI": 1,
            "KOSDAQ": 2,
            "KONEX": 3,
            "UNKNOWN": 9
        })
        .fillna(9)
    )

    df = (
        df.sort_values(
            [
                "_crno_priority",
                "_market_priority",
                "itmsNm"
            ]
        )
        .drop_duplicates(
            subset=["srtnCd"],
            keep="first"
        )
        .drop(
            columns=[
                "_crno_priority",
                "_market_priority"
            ]
        )
        .reset_index(drop=True)
    )

    df["krx_bas_dt"] = selected_date

    save_records(
        df,
        RESULT_DIR / "krx_stocks.csv"
    )

    log(f"KRX 최종 종목: {len(df):,}개")

    return df


# ============================================================
# 8. DART 기업코드 ZIP 다운로드
# ============================================================

def get_dart_corp_codes(force_refresh=False):

    if not DART_API_KEY:
        raise FatalAPIError("DART_API_KEY가 없습니다.")

    cache_path = RESULT_DIR / "dart_corp_codes.csv"

    if not force_refresh and cache_path.exists():

        try:

            cached = pd.read_csv(
                cache_path,
                dtype=str
            )

            required = [
                "corp_code",
                "corp_name",
                "stock_code",
                "modify_date"
            ]

            if (
                all(col in cached.columns for col in required)
                and not cached.empty
            ):

                log(
                    f"DART 기업코드 캐시 사용: "
                    f"{len(cached):,}개"
                )

                return cached

        except Exception as error:

            log(
                "DART 캐시 오류: "
                + clean_error(error)
            )

    url = DART_API_URL.rstrip("/") + "/corpCode.xml"

    log("DART 기업코드 ZIP 다운로드")

    try:

        response = SESSION.get(
            url,
            params={"crtfc_key": DART_API_KEY},
            timeout=REQUEST_TIMEOUT
        )

        response.raise_for_status()

    except requests.RequestException as error:

        raise RuntimeError(
            "DART ZIP 다운로드 실패: "
            + clean_error(error, DART_API_KEY)
        ) from error

    content = response.content

    if not zipfile.is_zipfile(BytesIO(content)):

        try:

            root = ET.fromstring(content)

            status = root.findtext("status", "")
            message = root.findtext("message", "")

            raise FatalAPIError(
                f"DART 오류 [{status}]: {message}"
            )

        except ET.ParseError:

            raise RuntimeError(
                "DART 응답이 정상 ZIP 파일이 아닙니다."
            )

    records = []

    try:

        with zipfile.ZipFile(BytesIO(content)) as archive:

            xml_files = [
                name for name in archive.namelist()
                if name.lower().endswith(".xml")
            ]

            if not xml_files:
                raise RuntimeError(
                    "ZIP 내부 XML 파일이 없습니다."
                )

            with archive.open(xml_files[0]) as xml_file:

                root = ET.parse(xml_file).getroot()

        for item in root.findall("list"):

            corp_code = (
                item.findtext("corp_code") or ""
            ).strip()

            corp_name = (
                item.findtext("corp_name") or ""
            ).strip()

            stock_code = (
                item.findtext("stock_code") or ""
            ).strip()

            modify_date = (
                item.findtext("modify_date") or ""
            ).strip()

            if not re.fullmatch(r"\d{8}", corp_code):
                continue

            stock_code = normalize_stock_code(
                stock_code
            )

            records.append({
                "corp_code": corp_code,
                "corp_name": corp_name,
                "stock_code": stock_code,
                "modify_date": modify_date,
            })

    except FatalAPIError:
        raise

    except Exception as error:

        raise RuntimeError(
            "DART XML 파싱 실패: "
            + clean_error(error, DART_API_KEY)
        ) from error

    if not records:
        raise RuntimeError(
            "DART 기업코드가 없습니다."
        )

    df = pd.DataFrame(records)

    save_records(df, cache_path)

    log(f"DART 전체 기업코드: {len(df):,}개")

    return df


# ============================================================
# 9. KRX - DART 기업코드 연결
# ============================================================

def merge_dart_codes(stocks):

    if not DART_API_KEY:
        raise FatalAPIError("DART_API_KEY가 없습니다.")

    log("KRX - DART 기업코드 연결")

    dart = get_dart_corp_codes(
        force_refresh=True
    )

    dart["stock_code"] = dart["stock_code"].apply(
        normalize_stock_code
    )

    dart["corp_code"] = dart["corp_code"].apply(
        normalize_corp_code
    )

    dart = dart[
        dart["stock_code"].notna()
        & dart["corp_code"].notna()
    ].copy()

    # 중복 기업코드 기록
    duplicates = dart[
        dart.duplicated(
            subset=["stock_code"],
            keep=False
        )
    ].copy()

    save_records(
        duplicates,
        RESULT_DIR / "dart_duplicates.csv"
    )

    # 최신 수정일 우선
    dart = dart.sort_values(
        [
            "stock_code",
            "modify_date",
            "corp_code"
        ],
        ascending=[True, False, True]
    )

    dart = dart.drop_duplicates(
        subset=["stock_code"],
        keep="first"
    )

    stocks = stocks.copy()

    stocks["srtnCd"] = stocks["srtnCd"].apply(
        normalize_stock_code
    )

    stocks = stocks[
        stocks["srtnCd"].notna()
    ].copy()

    for col in [
        "corp_code",
        "corp_name",
        "dart_linked"
    ]:

        if col in stocks.columns:
            stocks.drop(columns=[col], inplace=True)

    merged = stocks.merge(
        dart[
            [
                "stock_code",
                "corp_code",
                "corp_name"
            ]
        ],
        left_on="srtnCd",
        right_on="stock_code",
        how="left",
        validate="many_to_one"
    )

    merged.drop(
        columns=["stock_code"],
        inplace=True
    )

    merged["dart_linked"] = (
        merged["corp_code"].notna()
        & merged["corp_code"].ne("")
    )

    failed = merged[
        ~merged["dart_linked"]
    ].copy()

    save_records(
        failed,
        RESULT_DIR / "dart_link_errors.csv"
    )

    save_records(
        merged,
        RESULT_DIR / "krx_stocks.csv"
    )

    linked = int(merged["dart_linked"].sum())

    total = len(merged)

    log(f"KRX 전체 종목: {total:,}")
    log(f"DART 연결 성공: {linked:,}")
    log(f"DART 연결 실패: {total - linked:,}")

    if total:
        log(f"연결 성공률: {linked / total * 100:.2f}%")

    return merged


# ============================================================
# 10. 체크포인트
# ============================================================

def checkpoint_path(mode, year, code):

    safe_code = re.sub(
        r"[^A-Za-z0-9_-]",
        "",
        str(code)
    )

    return (
        CHECKPOINT_DIR
        / f"{mode}_{year}_{safe_code}.json"
    )


def is_completed(mode, year, code):

    path = checkpoint_path(
        mode,
        year,
        code
    )

    if not path.exists():
        return False

    try:

        data = json.loads(
            path.read_text(encoding="utf-8")
        )

        return data.get("status") == "completed"

    except Exception:
        return False


def save_checkpoint(mode, year, code, status="completed"):

    path = checkpoint_path(
        mode,
        year,
        code
    )

    temporary = path.with_suffix(".tmp")

    temporary.write_text(
        json.dumps({
            "mode": mode,
            "year": year,
            "code": code,
            "status": status,
            "updated_at": time.time()
        }, ensure_ascii=False),
        encoding="utf-8"
    )

    temporary.replace(path)


# ============================================================
# 11. DART 재무 API 호출
# ============================================================

def fetch_dart_financial(
    stock,
    year,
    reprt_code,
    fs_div
):

    corp_code = normalize_corp_code(
        stock.get("corp_code")
    )

    if not corp_code:
        return []

    url = (
        DART_API_URL.rstrip("/")
        + "/fnlttSinglAcntAll.json"
    )

    params = {
        "crtfc_key": DART_API_KEY,
        "corp_code": corp_code,
        "bsns_year": str(year),
        "reprt_code": str(reprt_code),
        "fs_div": fs_div,
    }

    data = request_json(
        url,
        params,
        DART_API_KEY
    )

    status = str(data.get("status", ""))

    if status == "013":
        return []

    if status != "000":

        raise RuntimeError(
            f"DART 재무 API 오류 [{status}]: "
            + str(data.get("message", ""))
        )

    items = data.get("list", [])

    if not isinstance(items, list):
        raise RuntimeError(
            "DART 재무 API list 형식 오류"
        )

    return items


# ============================================================
# 12. CFS 우선 / OFS 대체
# ============================================================

def fetch_financial_with_fallback(
    stock,
    year,
    reprt_code
):

    cfs_items = fetch_dart_financial(
        stock,
        year,
        reprt_code,
        "CFS"
    )

    if cfs_items:

        return cfs_items, "CFS"

    ofs_items = fetch_dart_financial(
        stock,
        year,
        reprt_code,
        "OFS"
    )

    if ofs_items:

        return ofs_items, "OFS"

    return [], None


# ============================================================
# 13. 재무제표 표준화
# ============================================================

def extract_financial_records(
    stock,
    year,
    quarter,
    reprt_code,
    items,
    fs_div
):

    output = []

    for item in items:

        account_id = str(
            item.get("account_id", "")
        ).strip()

        account_name = str(
            item.get("account_nm", "")
        ).strip()

        sj_div = str(
            item.get("sj_div", "")
        ).strip()

        # 손익계산서 계정만 추출
        if sj_div not in ("IS", "CIS"):
            continue

        if account_id in (
            "ifrs-full-revenue",
            "ifrs-full-revenuefromcontractswithcustomers"
        ):
            metric = "revenue"

        elif account_name in (
            "매출액",
            "수익(매출액)",
            "영업수익"
        ):
            metric = "revenue"

        elif account_id in (
            "dart_OperatingIncomeLoss",
            "ifrs-full-operatingprofitloss"
        ):
            metric = "operating_profit"

        elif account_name == "영업이익":
            metric = "operating_profit"

        else:
            continue

        amount = parse_amount(
            item.get("thstrm_amount")
        )

        if amount is None:
            continue

        output.append({

            "종목코드": stock["srtnCd"],

            "종목명": stock["itmsNm"],

            "시장": stock["mrktCtg"],

            "corp_code": stock["corp_code"],

            "재무제표": fs_div,

            "연도": int(year),

            "분기": quarter,

            "계정명": account_name,

            "계정ID": account_id,

            "항목": metric,

            "금액(억원)": to_eok(amount),

            "원본금액": amount,

            "통화": item.get("currency", "KRW"),

            "보고서코드": reprt_code,

            "당기명": item.get("thstrm_nm", ""),

            "전기명": item.get("frmtrm_nm", ""),

            "데이터구분": "누적"

        })

    return output


# ============================================================
# 14. 연간 재무 수집
# ============================================================

def run_annual(
    stocks,
    end_year,
    market,
    resume
):

    stocks = filter_market(
        stocks,
        market
    )

    stocks = stocks[
        stocks["dart_linked"].astype(bool)
    ].copy()

    start_year = end_year - 4

    log(
        f"연간 수집 대상: {len(stocks):,}개"
    )

    for year in range(start_year, end_year + 1):

        log(f"연간 수집 시작: {year}")

        records = []

        for index, (_, stock) in enumerate(
            stocks.iterrows(),
            start=1
        ):

            code = stock["srtnCd"]

            if resume and is_completed(
                "annual",
                year,
                code
            ):
                continue

            try:

                items, fs_div = fetch_financial_with_fallback(
                    stock,
                    year,
                    REPORT_CODES[4]
                )

                result = extract_financial_records(
                    stock,
                    year,
                    None,
                    REPORT_CODES[4],
                    items,
                    fs_div
                )

                records.extend(result)

                save_checkpoint(
                    "annual",
                    year,
                    code
                )

            except FatalAPIError:
                raise

            except Exception as error:

                log(
                    f"연간 실패 {code}: "
                    + clean_error(error, DART_API_KEY)
                )

                save_error(
                    "annual",
                    year,
                    code,
                    error
                )

            if index % 100 == 0:
                log(
                    f"{year}: {index:,}/{len(stocks):,}"
                )

            time.sleep(REQUEST_INTERVAL)

        save_records(
            records,
            RESULT_DIR / f"annual_{year}.csv"
        )

    log("연간 수집 완료")


# ============================================================
# 15. 분기 누적 데이터 수집
# ============================================================

def run_quarterly(
    stocks,
    years,
    market,
    resume
):

    stocks = filter_market(
        stocks,
        market
    )

    stocks = stocks[
        stocks["dart_linked"].astype(bool)
    ].copy()

    log(
        f"분기 수집 대상: {len(stocks):,}개"
    )

    for year in years:

        for quarter in (1, 2, 3, 4):

            reprt_code = REPORT_CODES[quarter]

            records = []

            log(
                f"분기 수집 시작: {year} Q{quarter}"
            )

            for index, (_, stock) in enumerate(
                stocks.iterrows(),
                start=1
            ):

                code = stock["srtnCd"]

                checkpoint_key = f"{year}_Q{quarter}"

                if resume and is_completed(
                    "quarterly",
                    checkpoint_key,
                    code
                ):
                    continue

                try:

                    items, fs_div = fetch_financial_with_fallback(
                        stock,
                        year,
                        reprt_code
                    )

                    result = extract_financial_records(
                        stock,
                        year,
                        quarter,
                        reprt_code,
                        items,
                        fs_div
                    )

                    records.extend(result)

                    save_checkpoint(
                        "quarterly",
                        checkpoint_key,
                        code
                    )

                except FatalAPIError:
                    raise

                except Exception as error:

                    log(
                        f"분기 실패 {code}: "
                        + clean_error(error, DART_API_KEY)
                    )

                    save_error(
                        "quarterly",
                        checkpoint_key,
                        code,
                        error
                    )

                if index % 100 == 0:

                    log(
                        f"{year} Q{quarter}: "
                        f"{index:,}/{len(stocks):,}"
                    )

                time.sleep(REQUEST_INTERVAL)

            save_records(
                records,
                RESULT_DIR
                / f"quarterly_cumulative_{year}_Q{quarter}.csv"
            )

    log("분기 누적 수집 완료")


# ============================================================
# 16. 오류 기록
# ============================================================

def save_error(mode, year, code, error):

    path = RESULT_DIR / (
        "errors.csv"
        if mode == "annual"
        else "quarterly_errors.csv"
    )

    record = {
        "mode": mode,
        "year": year,
        "stock_code": code,
        "error": clean_error(error, DART_API_KEY),
        "updated_at": time.strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    }

    if path.exists():

        try:

            df = pd.read_csv(path)

            df = pd.concat(
                [
                    df,
                    pd.DataFrame([record])
                ],
                ignore_index=True
            )

        except Exception:
            df = pd.DataFrame([record])

    else:
        df = pd.DataFrame([record])

    save_records(df, path)


# ============================================================
# 17. 시장 필터
# ============================================================

def filter_market(stocks, market):

    if market == "ALL":
        return stocks.copy()

    return stocks[
        stocks["mrktCtg"] == market
    ].copy()


# ============================================================
# 18. 분기 누적 실적 -> 실제 분기 실적
# ============================================================

def convert_cumulative_to_quarterly():

    log("실제 분기 실적 환산 시작")

    files = sorted(
        RESULT_DIR.glob(
            "quarterly_cumulative_*.csv"
        )
    )

    if not files:
        log("분기 누적 파일이 없습니다.")
        return

    df = pd.concat(
        [
            pd.read_csv(path)
            for path in files
        ],
        ignore_index=True
    )

    if df.empty:
        return

    # 연도/분기/종목/계정별 누적 금액
    key_columns = [
        "종목코드",
        "연도",
        "재무제표",
        "항목",
    ]

    df["분기"] = pd.to_numeric(
        df["분기"],
        errors="coerce"
    )

    df["원본금액"] = pd.to_numeric(
        df["원본금액"],
        errors="coerce"
    )

    # 동일 기업/계정의 동일 분기 데이터가 복수면
    # 계정 ID가 서로 다른 데이터의 혼합을 방지
    df = df.sort_values(
        [
            "종목코드",
            "연도",
            "재무제표",
            "항목",
            "분기"
        ]
    )

    output = []

    group_columns = key_columns + ["계정ID"]

    for _, group in df.groupby(
        group_columns,
        dropna=False
    ):

        group = group.sort_values("분기")

        previous_amount = None

        for _, row in group.iterrows():

            quarter = int(row["분기"])

            cumulative = row["원본금액"]

            if pd.isna(cumulative):
                continue

            if quarter == 1:

                actual = cumulative

            elif previous_amount is None:

                # 이전 누적 데이터가 없으면
                # 분기 실적을 추정하지 않는다.
                previous_amount = cumulative
                continue

            else:

                actual = cumulative - previous_amount

            previous_amount = cumulative

            record = row.to_dict()

            record["원본금액"] = actual

            record["금액(억원)"] = (
                actual / AMOUNT_DIVISOR
            )

            record["데이터구분"] = "실제분기"

            output.append(record)

    result = pd.DataFrame(output)

    if not result.empty:

        result["분기"] = result["분기"].astype(int)

        save_records(
            result,
            RESULT_DIR / "latest_quarterly.csv"
        )

    log(
        f"실제 분기 데이터 환산 완료: {len(result):,}행"
    )


# ============================================================
# 19. 결과 통합
# ============================================================

def build_results():

    log("결과 통합 시작")

    annual_files = sorted(
        RESULT_DIR.glob("annual_*.csv")
    )

    annual_frames = []

    for path in annual_files:

        try:

            annual_frames.append(
                pd.read_csv(path)
            )

        except Exception as error:

            log(
                f"연간 CSV 읽기 실패: {path.name} "
                + clean_error(error)
            )

    if annual_frames:

        annual_df = pd.concat(
            annual_frames,
            ignore_index=True
        )

        save_records(
            annual_df,
            RESULT_DIR / "latest.csv"
        )

        log(
            f"연간 통합: {len(annual_df):,}행"
        )

    # 분기 환산
    convert_cumulative_to_quarterly()

    log("결과 통합 완료")


# ============================================================
# 20. 실행 정보 저장
# ============================================================

def save_run_info(args, stocks):

    info = {
        "project": "Korea Stock Screener",
        "updated_at": time.strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
        "end_year": args.end_year,
        "market": args.market,
        "total_stocks": len(stocks),
        "dart_linked": int(
            stocks["dart_linked"].sum()
        ),
        "dart_unlinked": int(
            (~stocks["dart_linked"]).sum()
        ),
        "quarterly": args.quarterly,
    }

    path = RESULT_DIR / "run_info.json"

    temporary = path.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            info,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    temporary.replace(path)


# ============================================================
# 21. 명령행 인자
# ============================================================

def parse_args():

    parser = argparse.ArgumentParser(
        description="Korea Stock Screener"
    )

    parser.add_argument(
        "--end-year",
        type=int,
        default=date.today().year
    )

    parser.add_argument(
        "--market",
        choices=MARKETS,
        default="ALL"
    )

    parser.add_argument(
        "--quarterly",
        action="store_true"
    )

    parser.add_argument(
        "--quarterly-years",
        type=str,
        default="2024,2025"
    )

    parser.add_argument(
        "--resume",
        action="store_true"
    )

    parser.add_argument(
        "--build-only",
        action="store_true"
    )

    parser.add_argument(
        "--test-dart-link",
        action="store_true"
    )

    parser.add_argument(
        "--test-dart-financial",
        action="store_true"
    )

    parser.add_argument(
        "--test-stock",
        type=str,
        default="005930"
    )

    parser.add_argument(
        "--test-year",
        type=int,
        default=2025
    )

    return parser.parse_args()


# ============================================================
# 22. DART 연결 테스트
# ============================================================

def test_dart_link():

    if not DART_API_KEY:
        raise FatalAPIError("DART_API_KEY가 없습니다.")

    stocks = pd.read_csv(
        RESULT_DIR / "krx_stocks.csv",
        dtype=str
    )

    result = merge_dart_codes(stocks)

    log(
        f"DART 연결 테스트 완료: {len(result):,}개"
    )


# ============================================================
# 23. DART 재무 API 단일 종목 테스트
# ============================================================

def test_dart_financial(stock_code, year):

    if not DART_API_KEY:
        raise FatalAPIError("DART_API_KEY가 없습니다.")

    stocks = pd.read_csv(
        RESULT_DIR / "krx_stocks.csv",
        dtype=str
    )

    stocks["srtnCd"] = stocks["srtnCd"].apply(
        normalize_stock_code
    )

    selected = stocks[
        stocks["srtnCd"] == normalize_stock_code(stock_code)
    ]

    if selected.empty:
        raise RuntimeError(
            "테스트 종목을 찾을 수 없습니다."
        )

    stock = selected.iloc[0]

    if not normalize_corp_code(stock.get("corp_code")):
        raise RuntimeError(
            "테스트 종목의 DART 기업코드가 없습니다."
        )

    items, fs_div = fetch_financial_with_fallback(
        stock,
        year,
        REPORT_CODES[4]
    )

    records = extract_financial_records(
        stock,
        year,
        None,
        REPORT_CODES[4],
        items,
        fs_div
    )

    save_records(
        records,
        RESULT_DIR / "dart_financial_test.csv"
    )

    log(
        f"재무 API 테스트: {stock_code}, "
        f"{year}, {fs_div}, {len(records)}개 항목"
    )


# ============================================================
# 24. 메인
# ============================================================

def main():

    args = parse_args()

    if args.build_only:
        build_results()
        return

    if args.test_dart_link:
        test_dart_link()
        return

    if args.test_dart_financial:
        test_dart_financial(
            args.test_stock,
            args.test_year
        )
        return

    if not KRX_KEY:
        raise FatalAPIError(
            "KRX_API_KEY가 없습니다."
        )

    if not DART_API_KEY:
        raise FatalAPIError(
            "DART_API_KEY가 없습니다."
        )

    if args.end_year < 2000:
        raise ValueError(
            "연간 종료 연도가 잘못되었습니다."
        )

    log("=" * 60)
    log("Korea Stock Screener 시작")
    log("=" * 60)

    stocks = get_krx_stocks()

    stocks = merge_dart_codes(stocks)

    save_run_info(args, stocks)

    if args.quarterly:

        years = [
            int(value.strip())
            for value in args.quarterly_years.split(",")
        ]

        if len(years) != 2:
            raise ValueError(
                "분기 연도는 두 개를 입력해야 합니다."
            )

        if years[0] >= years[1]:
            raise ValueError(
                "과거 연도부터 입력해야 합니다."
            )

        run_quarterly(
            stocks,
            years,
            args.market,
            args.resume
        )

    else:

        run_annual(
            stocks,
            args.end_year,
            args.market,
            args.resume
        )

    build_results()

    log("=" * 60)
    log("Korea Stock Screener 완료")
    log("=" * 60)


if __name__ == "__main__":

    try:
        main()

    except KeyboardInterrupt:

        log("사용자 중단")
        sys.exit(130)

    except Exception as error:

        log(
            "실행 오류: "
            + clean_error(error, DART_API_KEY)
        )

        sys.exit(1)
