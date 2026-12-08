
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
from urllib.parse import unquote

import requests
import pandas as pd

from dotenv import load_dotenv

# .env 환경변수 불러오기
load_dotenv()


# ============================================================
# 1. 기본 설정
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

RESULT_DIR = BASE_DIR / "results"
CHECKPOINT_DIR = RESULT_DIR / "checkpoints"
PART_DIR = RESULT_DIR / "parts"

for directory in (
    RESULT_DIR,
    CHECKPOINT_DIR,
    PART_DIR
):
    directory.mkdir(parents=True, exist_ok=True)


def load_env():

    try:
        from dotenv import load_dotenv
        load_dotenv(BASE_DIR / ".env")
    except ImportError:
        pass


load_env()

KRX_KEY = os.getenv("KRX_API_KEY", "").strip()
DART_API_KEY = os.getenv("DART_API_KEY", "").strip()

KRX_API_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetKrxListedInfoService_V2/getItemInfo_V2"
)

DART_API_URL = os.getenv(
    "DART_API_URL",
    "https://opendart.fss.or.kr/api"
).strip()

REQUEST_TIMEOUT = 40
MAX_RETRIES = 4
REQUEST_INTERVAL = 0.2

AMOUNT_DIVISOR = 100_000_000

MARKETS = [
    "ALL",
    "KOSPI",
    "KOSDAQ",
    "KONEX"
]

REPORT_CODES = {
    "Q1": "11013",
    "Q2": "11012",
    "Q3": "11014",
    "Q4": "11011",
}

METRIC_ACCOUNT_IDS = {
    "revenue": {
        "ifrs-full-revenue",
        "ifrs-full-revenuefromcontractswithcustomers",
        "dart_Revenue",
    },

    "operating_profit": {
        "dart_OperatingIncomeLoss",
        "ifrs-full-operatingprofitloss",
    },
}

METRIC_NAMES = {
    "revenue": {
        "매출액",
        "수익(매출액)",
        "영업수익",
        "매출",
    },

    "operating_profit": {
        "영업이익",
        "영업이익(손실)",
    },
}


# ============================================================
# 2. 로깅
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger("stock-worker")


def log(message):
    logger.info(message)


class FatalAPIError(RuntimeError):
    pass


# ============================================================
# 3. 공통 유틸리티
# ============================================================

def clean_error(error, secret=None):

    message = str(error)

    if secret:
        message = message.replace(secret, "***")

        decoded = unquote(secret)

        if decoded:
            message = message.replace(decoded, "***")

    return message[:1000]


def normalize_service_key(key):

    key = str(key or "").strip()

    if not key:
        return ""

    return unquote(key)


def normalize_stock_code(value):

    if value is None or pd.isna(value):
        return None

    raw = str(value).strip()

    raw = re.sub(r"\.0$", "", raw)

    raw = re.sub(r"\s+", "", raw)

    if not re.fullmatch(r"\d{1,6}", raw):
        return None

    return raw.zfill(6)


def normalize_corp_code(value):

    if value is None or pd.isna(value):
        return None

    raw = re.sub(
        r"[^0-9]",
        "",
        str(value).strip()
    )

    return (
        raw
        if re.fullmatch(r"\d{8}", raw)
        else None
    )


def normalize_market(value):

    if value is None or pd.isna(value):
        return "UNKNOWN"

    raw = str(value).strip().upper()

    raw = re.sub(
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

    return mapping.get(raw, "UNKNOWN")


def parse_amount(value):

    if value is None or pd.isna(value):
        return None

    raw = str(value).strip()

    if raw in (
        "",
        "-",
        "nan",
        "None",
        "null"
    ):
        return None

    raw = raw.replace(",", "")

    negative = (
        raw.startswith("(")
        and raw.endswith(")")
    )

    if negative:
        raw = raw[1:-1]

    try:

        amount = float(raw)

        return -amount if negative else amount

    except (ValueError, TypeError):
        return None


# ============================================================
# 4. HTTP 세션
# ============================================================

SESSION = requests.Session()

SESSION.headers.update({
    "User-Agent": "KoreaStockScreener/5.0",
    "Accept": "application/json",
})


def request_response(
    url,
    params=None,
    secret=None
):

    if not url:
        raise RuntimeError("API URL이 없습니다.")

    last_error = None

    for attempt in range(MAX_RETRIES):

        try:

            response = SESSION.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT
            )

            if response.status_code in (401, 403):

                raise FatalAPIError(
                    "API 인증 실패: HTTP "
                    + str(response.status_code)
                )

            if response.status_code == 429:

                time.sleep(2 ** attempt)

                continue

            response.raise_for_status()

            return response

        except FatalAPIError:
            raise

        except requests.RequestException as error:

            last_error = error

            if attempt < MAX_RETRIES - 1:

                time.sleep(2 ** attempt)

    raise RuntimeError(
        "HTTP 요청 실패: "
        + clean_error(last_error, secret)
    )


def request_json(
    url,
    params=None,
    secret=None
):

    response = request_response(
        url,
        params,
        secret
    )

    try:

        data = response.json()

    except ValueError as error:

        raise RuntimeError(
            "JSON 응답 오류: "
            + response.text[:500]
        ) from error

    if not isinstance(data, dict):

        raise RuntimeError(
            "API 응답이 JSON 객체가 아닙니다."
        )

    return data


# ============================================================
# 5. CSV 저장
# ============================================================

def save_records(records, path):

    if records is None:
        return

    if isinstance(records, pd.DataFrame):

        df = records.copy()

    else:

        df = pd.DataFrame(records)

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


def read_csv_safe(path):

    path = Path(path)

    if not path.exists():
        return pd.DataFrame()

    try:

        return pd.read_csv(
            path,
            dtype=str
        )

    except Exception as error:

        log(
            f"CSV 읽기 실패 {path.name}: "
            + clean_error(error)
        )

        return pd.DataFrame()


# ============================================================
# 6. 체크포인트
# ============================================================

def safe_token(value):

    return re.sub(
        r"[^A-Za-z0-9_-]",
        "",
        str(value)
    )


def part_path(
    mode,
    year,
    code,
    report=""
):

    return PART_DIR / (
        f"{safe_token(mode)}_"
        f"{safe_token(year)}_"
        f"{safe_token(report)}_"
        f"{safe_token(code)}.csv"
    )


def checkpoint_path(
    mode,
    year,
    code,
    report=""
):

    return CHECKPOINT_DIR / (
        f"{safe_token(mode)}_"
        f"{safe_token(year)}_"
        f"{safe_token(report)}_"
        f"{safe_token(code)}.json"
    )


def is_completed(
    mode,
    year,
    code,
    report=""
):

    path = checkpoint_path(
        mode,
        year,
        code,
        report
    )

    if not path.exists():
        return False

    try:

        data = json.loads(
            path.read_text(
                encoding="utf-8"
            )
        )

        return (
            data.get("status") == "completed"
            and part_path(
                mode,
                year,
                code,
                report
            ).exists()
        )

    except Exception:

        return False


def save_checkpoint(
    mode,
    year,
    code,
    report="",
    status="completed"
):

    path = checkpoint_path(
        mode,
        year,
        code,
        report
    )

    temporary = path.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            {
                "mode": mode,
                "year": str(year),
                "report": str(report),
                "code": str(code),
                "status": status,
                "updated_at": time.time(),
            },
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    temporary.replace(path)


# ============================================================
# 7. 오류 기록
# ============================================================

def save_error(
    mode,
    year,
    code,
    error,
    report=""
):

    path = RESULT_DIR / "errors.csv"

    record = {
        "mode": mode,
        "year": str(year),
        "report": str(report),
        "stock_code": str(code),

        "error": clean_error(
            error,
            DART_API_KEY
        ),

        "updated_at": time.strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
    }

    old = read_csv_safe(path)

    df = pd.concat(
        [
            old,
            pd.DataFrame([record])
        ],
        ignore_index=True
    )

    save_records(df, path)


# ============================================================
# 8. KRX API 응답 처리
# ============================================================

def extract_krx_items(data):

    body = data.get(
        "response",
        data
    )

    if not isinstance(body, dict):

        raise RuntimeError(
            "KRX 응답 구조 오류"
        )

    header = body.get(
        "header",
        {}
    )

    if isinstance(header, dict):

        result_code = str(
            header.get("resultCode", "00")
        )

        if result_code not in (
            "00",
            "0",
            "200"
        ):

            raise RuntimeError(
                "KRX API 오류 ["
                + result_code
                + "]: "
                + str(
                    header.get(
                        "resultMsg",
                        ""
                    )
                )
            )

    response_body = body.get(
        "body",
        {}
    )

    if not isinstance(response_body, dict):

        raise RuntimeError(
            "KRX body 형식 오류"
        )

    items = response_body.get(
        "items",
        []
    )

    if isinstance(items, dict):

        items = items.get(
            "item",
            []
        )

    if isinstance(items, dict):
        items = [items]

    if items is None:
        items = []

    if not isinstance(items, list):

        raise RuntimeError(
            "KRX items 형식 오류"
        )

    return items, response_body


# ============================================================
# 9. KRX 페이지 수집
# ============================================================

def fetch_krx_pages(bas_dt):

    if not KRX_KEY:

        raise FatalAPIError(
            "KRX_API_KEY가 없습니다."
        )

    service_key = normalize_service_key(
        KRX_KEY
    )

    rows = []

    page = 1
    page_size = 1000

    while True:

        params = {
            "serviceKey": service_key,
            "basDt": bas_dt,
            "pageNo": page,
            "numOfRows": page_size,
            "resultType": "JSON",
        }

        data = request_json(
            KRX_API_URL,
            params,
            KRX_KEY
        )

        items, body = extract_krx_items(
            data
        )

        if not items:
            break

        rows.extend(items)

        total_count = body.get(
            "totalCount"
        )

        if total_count is not None:

            try:

                if len(rows) >= int(total_count):
                    break

            except (ValueError, TypeError):
                pass

        if len(items) < page_size:
            break

        page += 1

        time.sleep(REQUEST_INTERVAL)

    return rows


# ============================================================
# 10. KRX 전체 종목 수집
# ============================================================

def get_krx_stocks():

    log("KRX 상장종목 수집 시작")

    selected_rows = None
    selected_date = None
    last_error = None

    for offset in range(30):

        bas_dt = (
            date.today()
            - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:

            log(
                f"KRX 기준일 조회: {bas_dt}"
            )

            rows = fetch_krx_pages(
                bas_dt
            )

            if not rows:
                continue

            df = pd.DataFrame(rows)

            required = [
                "srtnCd",
                "itmsNm",
                "mrktCtg",
            ]

            if not all(
                col in df.columns
                for col in required
            ):

                raise RuntimeError(
                    "KRX 필드 누락: "
                    + str(
                        list(df.columns)
                    )
                )

            selected_rows = df

            selected_date = bas_dt

            break

        except FatalAPIError:
            raise

        except Exception as error:

            last_error = error

            log(
                f"KRX 조회 실패 {bas_dt}: "
                + clean_error(
                    error,
                    KRX_KEY
                )
            )

    if selected_rows is None:

        raise RuntimeError(
            "KRX 종목 조회 실패: "
            + clean_error(
                last_error,
                KRX_KEY
            )
        )

    df = selected_rows.copy()

    columns = [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno",
        "corpNm",
        "isinCd",
        "basDt",
    ]

    for col in columns:

        if col not in df.columns:
            df[col] = ""

        df[col] = (
            df[col]
            .fillna("")
            .astype(str)
            .str.strip()
        )

    df["srtnCd"] = df[
        "srtnCd"
    ].apply(normalize_stock_code)

    df = df[
        df["srtnCd"].notna()
        & df["itmsNm"].ne("")
    ].copy()

    if df.empty:

        raise RuntimeError(
            "유효한 KRX 종목이 없습니다."
        )

    df["itmsNm"] = (
        df["itmsNm"]
        .str.replace(
            r"\s+",
            " ",
            regex=True
        )
        .str.strip()
    )

    df["crno"] = (
        df["crno"]
        .str.replace(
            r"\.0$",
            "",
            regex=True
        )
        .str.replace(
            r"[^0-9]",
            "",
            regex=True
        )
    )

    df["crno_valid"] = df[
        "crno"
    ].str.fullmatch(
        r"\d{13}",
        na=False
    )

    df["market_raw"] = df[
        "mrktCtg"
    ]

    df["mrktCtg"] = df[
        "market_raw"
    ].apply(normalize_market)

    df["krx_bas_dt"] = selected_date

    duplicates = df[
        df.duplicated(
            "srtnCd",
            keep=False
        )
    ].copy()

    save_records(
        duplicates,
        RESULT_DIR / "krx_duplicates.csv"
    )

    df["_crno_priority"] = (
        ~df["crno_valid"]
    ).astype(int)

    df["_market_priority"] = (
        df["mrktCtg"]
        .map({
            "KOSPI": 1,
            "KOSDAQ": 2,
            "KONEX": 3,
            "UNKNOWN": 9,
        })
        .fillna(9)
    )

    df = (
        df.sort_values(
            [
                "_crno_priority",
                "_market_priority",
                "itmsNm",
            ]
        )
        .drop_duplicates(
            "srtnCd",
            keep="first"
        )
        .drop(
            columns=[
                "_crno_priority",
                "_market_priority",
            ]
        )
        .reset_index(drop=True)
    )

    save_records(
        df,
        RESULT_DIR / "krx_stocks.csv"
    )

    log(
        f"KRX 수집 완료: {len(df):,}개"
    )

    return df


# ============================================================
# 11. DART 기업코드 수집
# ============================================================

def get_dart_corp_codes(
    force_refresh=False
):

    if not DART_API_KEY:

        raise FatalAPIError(
            "DART_API_KEY가 없습니다."
        )

    cache_path = (
        RESULT_DIR / "dart_corp_codes.csv"
    )

    if (
        not force_refresh
        and cache_path.exists()
    ):

        cached = read_csv_safe(
            cache_path
        )

        required = {
            "corp_code",
            "corp_name",
            "stock_code",
            "modify_date",
        }

        if (
            required.issubset(cached.columns)
            and not cached.empty
        ):

            return cached

    url = (
        DART_API_URL.rstrip("/")
        + "/corpCode.xml"
    )

    log("DART 기업코드 ZIP 다운로드")

    response = request_response(
        url,
        {
            "crtfc_key": DART_API_KEY
        },
        DART_API_KEY
    )

    content = response.content

    if not zipfile.is_zipfile(
        BytesIO(content)
    ):

        try:

            root = ET.fromstring(
                content
            )

            raise FatalAPIError(
                "DART 오류 ["
                + root.findtext(
                    "status",
                    ""
                )
                + "]: "
                + root.findtext(
                    "message",
                    ""
                )
            )

        except ET.ParseError as error:

            raise RuntimeError(
                "DART 응답이 ZIP 파일이 아닙니다."
            ) from error

    records = []

    with zipfile.ZipFile(
        BytesIO(content)
    ) as archive:

        xml_files = [
            name
            for name in archive.namelist()
            if name.lower().endswith(".xml")
        ]

        if not xml_files:

            raise RuntimeError(
                "DART ZIP 내부 XML 파일이 없습니다."
            )

        root = ET.fromstring(
            archive.read(
                xml_files[0]
            )
        )

    for item in root.findall("list"):

        corp_code = normalize_corp_code(
            item.findtext("corp_code")
        )

        if not corp_code:
            continue

        stock_code = normalize_stock_code(
            item.findtext("stock_code")
        )

        records.append({

            "corp_code": corp_code,

            "corp_name": (
                item.findtext("corp_name") or ""
            ).strip(),

            "stock_code": stock_code,

            "modify_date": (
                item.findtext("modify_date") or ""
            ).strip(),

        })

    if not records:

        raise RuntimeError(
            "DART 기업코드 데이터가 없습니다."
        )

    df = pd.DataFrame(records)

    save_records(
        df,
        cache_path
    )

    log(
        f"DART 기업코드 수집 완료: {len(df):,}"
    )

    return df


# ============================================================
# 12. KRX - DART 매칭
# ============================================================

def merge_dart_codes(
    stocks,
    force_refresh=False
):

    dart = get_dart_corp_codes(
        force_refresh
    )

    dart["stock_code"] = dart[
        "stock_code"
    ].apply(normalize_stock_code)

    dart["corp_code"] = dart[
        "corp_code"
    ].apply(normalize_corp_code)

    dart = dart[
        dart["stock_code"].notna()
        & dart["corp_code"].notna()
    ].copy()

    duplicates = dart[
        dart.duplicated(
            "stock_code",
            keep=False
        )
    ].copy()

    save_records(
        duplicates,
        RESULT_DIR / "dart_duplicates.csv"
    )

    dart = (
        dart.sort_values(
            [
                "stock_code",
                "modify_date",
                "corp_code",
            ],
            ascending=[
                True,
                False,
                True
            ]
        )
        .drop_duplicates(
            "stock_code",
            keep="first"
        )
    )

    stocks = stocks.copy()

    stocks["srtnCd"] = stocks[
        "srtnCd"
    ].apply(normalize_stock_code)

    stocks = stocks[
        stocks["srtnCd"].notna()
    ].copy()

    stocks = stocks.drop(
        columns=[
            col for col in (
                "corp_code",
                "corp_name",
                "dart_linked"
            )
            if col in stocks.columns
        ]
    )

    merged = stocks.merge(
        dart[
            [
                "stock_code",
                "corp_code",
                "corp_name",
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

    save_records(
        merged[
            ~merged["dart_linked"]
        ],
        RESULT_DIR / "dart_link_errors.csv"
    )

    save_records(
        merged,
        RESULT_DIR / "krx_stocks.csv"
    )

    linked = int(
        merged["dart_linked"].sum()
    )

    log(
        f"KRX 종목: {len(merged):,}"
    )

    log(
        f"DART 연결: {linked:,}"
    )

    log(
        f"DART 미연결: "
        f"{len(merged) - linked:,}"
    )

    return merged


# ============================================================
# 13. DART 재무 API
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

    status = str(
        data.get("status", "")
    )

    if status == "013":
        return []

    if status != "000":

        if status in (
            "010",
            "011",
            "012"
        ):

            raise FatalAPIError(
                f"DART 인증/사용제한 오류 [{status}]: "
                + str(
                    data.get(
                        "message",
                        ""
                    )
                )
            )

        raise RuntimeError(
            f"DART 재무 API 오류 [{status}]: "
            + str(
                data.get(
                    "message",
                    ""
                )
            )
        )

    items = data.get(
        "list",
        []
    )

    if not isinstance(items, list):

        raise RuntimeError(
            "DART list 응답 형식 오류"
        )

    return items


# ============================================================
# 14. CFS 우선 / OFS 대체
# ============================================================

def fetch_financial_with_fallback(
    stock,
    year,
    reprt_code
):

    cfs = fetch_dart_financial(
        stock,
        year,
        reprt_code,
        "CFS"
    )

    if cfs:
        return cfs, "CFS"

    ofs = fetch_dart_financial(
        stock,
        year,
        reprt_code,
        "OFS"
    )

    if ofs:
        return ofs, "OFS"

    return [], None


# ============================================================
# 15. 계정 식별
# ============================================================

def identify_metric(item):

    account_id = str(
        item.get(
            "account_id",
            ""
        )
    ).strip()

    account_name = str(
        item.get(
            "account_nm",
            ""
        )
    ).strip()

    for metric, ids in METRIC_ACCOUNT_IDS.items():

        if account_id in ids:
            return metric, 1

    for metric, names in METRIC_NAMES.items():

        if account_name in names:
            return metric, 2

    return None, 99


# ============================================================
# 16. 재무 데이터 추출
# ============================================================

def extract_financial_records(
    stock,
    year,
    quarter,
    reprt_code,
    items,
    fs_div
):

    candidates = {
        "revenue": [],
        "operating_profit": [],
    }

    for item in items:

        if str(
            item.get("sj_div", "")
        ).strip() not in (
            "IS",
            "CIS"
        ):
            continue

        metric, priority = identify_metric(
            item
        )

        if metric is None:
            continue

        amount = parse_amount(
            item.get("thstrm_amount")
        )

        if amount is None:
            continue

        candidates[metric].append({

            "priority": priority,

            "account_id": str(
                item.get(
                    "account_id",
                    ""
                )
            ),

            "account_name": str(
                item.get(
                    "account_nm",
                    ""
                )
            ),

            "amount": amount,

            "currency": str(
                item.get(
                    "currency",
                    "KRW"
                )
            ),

            "thstrm_nm": str(
                item.get(
                    "thstrm_nm",
                    ""
                )
            ),

            "frmtrm_nm": str(
                item.get(
                    "frmtrm_nm",
                    ""
                )
            ),

        })

    output = []

    for metric, rows in candidates.items():

        if not rows:
            continue

        rows.sort(
            key=lambda item: (
                item["priority"],
                item["account_id"],
                item["account_name"],
            )
        )

        selected = rows[0]

        amount = selected["amount"]

        output.append({

            "종목코드": stock["srtnCd"],

            "종목명": stock["itmsNm"],

            "시장": stock["mrktCtg"],

            "corp_code": stock["corp_code"],

            "재무제표": fs_div,

            "연도": int(year),

            "분기": quarter,

            "항목": metric,

            "계정명": selected["account_name"],

            "계정ID": selected["account_id"],

            "원본금액": amount,

            "금액(억원)": (
                amount / AMOUNT_DIVISOR
            ),

            "통화": selected["currency"],

            "보고서코드": reprt_code,

            "당기명": selected["thstrm_nm"],

            "전기명": selected["frmtrm_nm"],

            "데이터구분": (
                "누적" if quarter else "연간"
            ),

        })

    return output


# ============================================================
# 17. 종목별 보고서 수집
# ============================================================

def collect_one_report(
    stock,
    year,
    report_key,
    reprt_code,
    mode,
    resume
):

    code = stock["srtnCd"]

    output_path = part_path(
        mode,
        year,
        code,
        report_key
    )

    if resume and is_completed(
        mode,
        year,
        code,
        report_key
    ):

        return read_csv_safe(
            output_path
        ).to_dict("records")

    items, fs_div = fetch_financial_with_fallback(
        stock,
        year,
        reprt_code
    )

    records = extract_financial_records(
        stock,
        year,
        None if mode == "annual" else report_key,
        reprt_code,
        items,
        fs_div
    )

    save_records(
        records,
        output_path
    )

    save_checkpoint(
        mode,
        year,
        code,
        report_key,
        "completed"
    )

    return records


# ============================================================
# 18. 시장 필터
# ============================================================

def filter_market(
    stocks,
    market
):

    if market == "ALL":
        return stocks.copy()

    return stocks[
        stocks["mrktCtg"] == market
    ].copy()


def get_linked_stocks(
    stocks,
    market
):

    stocks = filter_market(
        stocks,
        market
    )

    if "dart_linked" in stocks.columns:

        linked = (
            stocks["dart_linked"]
            .astype(str)
            .str.lower()
            .isin([
                "true",
                "1"
            ])
        )

        stocks = stocks[
            linked
        ].copy()

    else:

        stocks = stocks[
            stocks["corp_code"].notna()
        ].copy()

    return stocks


# ============================================================
# 19. 연간 데이터 수집
# ============================================================

def run_annual(
    stocks,
    end_year,
    market,
    resume
):

    stocks = get_linked_stocks(
        stocks,
        market
    )

    start_year = end_year - 4

    log(
        f"연간 수집 대상: {len(stocks):,}"
    )

    for year in range(
        start_year,
        end_year + 1
    ):

        log(
            f"연간 수집 시작: {year}"
        )

        success = 0
        failure = 0

        for index, (_, stock) in enumerate(
            stocks.iterrows(),
            start=1
        ):

            try:

                collect_one_report(
                    stock,
                    year,
                    "ANNUAL",
                    REPORT_CODES["Q4"],
                    "annual",
                    resume
                )

                success += 1

            except FatalAPIError:
                raise

            except Exception as error:

                failure += 1

                log(
                    f"연간 실패 {stock['srtnCd']}: "
                    + clean_error(
                        error,
                        DART_API_KEY
                    )
                )

                save_error(
                    "annual",
                    year,
                    stock["srtnCd"],
                    error,
                    "ANNUAL"
                )

            if index % 100 == 0:

                log(
                    f"{year}: "
                    f"{index:,}/{len(stocks):,}"
                )

            time.sleep(
                REQUEST_INTERVAL
            )

        log(
            f"{year} 완료: "
            f"성공 {success:,}, 실패 {failure:,}"
        )


# ============================================================
# 20. 분기 누적 데이터 수집
# ============================================================

def run_quarterly(
    stocks,
    years,
    market,
    resume
):

    stocks = get_linked_stocks(
        stocks,
        market
    )

    log(
        f"분기 수집 대상: {len(stocks):,}"
    )

    reports = [
        ("Q1", REPORT_CODES["Q1"]),
        ("Q2", REPORT_CODES["Q2"]),
        ("Q3", REPORT_CODES["Q3"]),
        ("Q4", REPORT_CODES["Q4"]),
    ]

    for year in years:

        for quarter, reprt_code in reports:

            log(
                f"분기 누적 수집 시작: "
                f"{year} {quarter}"
            )

            success = 0
            failure = 0

            for index, (_, stock) in enumerate(
                stocks.iterrows(),
                start=1
            ):

                try:

                    collect_one_report(
                        stock,
                        year,
                        quarter,
                        reprt_code,
                        "quarterly",
                        resume
                    )

                    success += 1

                except FatalAPIError:
                    raise

                except Exception as error:

                    failure += 1

                    log(
                        f"분기 실패 "
                        f"{stock['srtnCd']} "
                        f"{year} {quarter}: "
                        + clean_error(
                            error,
                            DART_API_KEY
                        )
                    )

                    save_error(
                        "quarterly",
                        year,
                        stock["srtnCd"],
                        error,
                        quarter
                    )

                if index % 100 == 0:

                    log(
                        f"{year} {quarter}: "
                        f"{index:,}/{len(stocks):,}"
                    )

                time.sleep(
                    REQUEST_INTERVAL
                )

            log(
                f"{year} {quarter} 완료: "
                f"성공 {success:,}, 실패 {failure:,}"
            )


# ============================================================
# 21. 파트 파일 통합
# ============================================================

def collect_part_files(mode):

    files = sorted(
        PART_DIR.glob(
            f"{mode}_*.csv"
        )
    )

    frames = []

    for path in files:

        try:

            df = pd.read_csv(
                path,
                dtype=str
            )

            if not df.empty:
                frames.append(df)

        except Exception as error:

            log(
                f"파트 파일 읽기 실패 "
                f"{path.name}: "
                + clean_error(error)
            )

    if not frames:
        return pd.DataFrame()

    return pd.concat(
        frames,
        ignore_index=True
    )


# ============================================================
# 22. 연간 결과 통합
# ============================================================

def build_annual_results():

    df = collect_part_files(
        "annual"
    )

    if df.empty:

        log(
            "연간 재무 데이터가 없습니다."
        )

        return df

    df["연도"] = pd.to_numeric(
        df["연도"],
        errors="coerce"
    )

    df["원본금액"] = pd.to_numeric(
        df["원본금액"],
        errors="coerce"
    )

    df["금액(억원)"] = (
        df["원본금액"]
        / AMOUNT_DIVISOR
    )

    df = df.drop_duplicates(
        subset=[
            "종목코드",
            "연도",
            "재무제표",
            "항목",
        ],
        keep="last"
    )

    df = df.sort_values(
        [
            "종목코드",
            "연도",
            "항목",
        ]
    ).reset_index(drop=True)

    save_records(
        df,
        RESULT_DIR / "latest.csv"
    )

    log(
        f"연간 통합 완료: {len(df):,}행"
    )

    return df


# ============================================================
# 23. 실제 분기 실적 변환
# ============================================================

def convert_cumulative_to_quarterly():

    log(
        "실제 분기 실적 계산 시작"
    )

    df = collect_part_files(
        "quarterly"
    )

    if df.empty:

        log(
            "분기 데이터가 없습니다."
        )

        return pd.DataFrame()

    # --------------------------------------------------------
    # 데이터 정리
    # --------------------------------------------------------

    df["연도"] = pd.to_numeric(
        df["연도"],
        errors="coerce"
    )

    df["원본금액"] = pd.to_numeric(
        df["원본금액"],
        errors="coerce"
    )

    df["분기번호"] = pd.to_numeric(
        df["분기"].astype(str).str.extract(
            r"Q([1-4])"
        )[0],
        errors="coerce"
    )

    df = df.dropna(
        subset=[
            "종목코드",
            "연도",
            "분기번호",
            "원본금액",
            "항목",
            "재무제표",
        ]
    ).copy()

    df["분기번호"] = (
        df["분기번호"].astype(int)
    )

    df["연도"] = (
        df["연도"].astype(int)
    )

    # --------------------------------------------------------
    # 중복 제거
    # --------------------------------------------------------

    keys = [
        "종목코드",
        "연도",
        "재무제표",
        "항목",
    ]

    df = df.sort_values(
        keys + ["분기번호"]
    )

    df = df.drop_duplicates(
        subset=keys + ["분기번호"],
        keep="last"
    )

    output = []

    # --------------------------------------------------------
    # 누적 실적 -> 실제 분기 실적
    # --------------------------------------------------------

    for group_key, group in df.groupby(
        keys,
        dropna=False
    ):

        group = group.sort_values(
            "분기번호"
        )

        cumulative = {}

        source_rows = {}

        for _, row in group.iterrows():

            quarter = int(
                row["분기번호"]
            )

            cumulative[quarter] = float(
                row["원본금액"]
            )

            source_rows[quarter] = row

        # Q1 ~ Q4
        for quarter in range(1, 5):

            if quarter not in cumulative:
                continue

            current_amount = cumulative[
                quarter
            ]

            if quarter == 1:

                actual_amount = current_amount

                calculation = "1분기 누적"

            else:

                previous_quarter = (
                    quarter - 1
                )

                if previous_quarter not in cumulative:

                    log(
                        f"분기 계산 제외: "
                        f"{group_key}, "
                        f"Q{quarter}, "
                        f"직전 누적 데이터 없음"
                    )

                    continue

                previous_amount = cumulative[
                    previous_quarter
                ]

                actual_amount = (
                    current_amount
                    - previous_amount
                )

                if quarter == 2:

                    calculation = (
                        "반기 누적 - 1분기 누적"
                    )

                elif quarter == 3:

                    calculation = (
                        "3분기 누적 - 반기 누적"
                    )

                else:

                    calculation = (
                        "연간 누적 - 3분기 누적"
                    )

            record = source_rows[
                quarter
            ].to_dict()

            record["분기"] = f"Q{quarter}"

            record["분기번호"] = quarter

            record["원본금액"] = actual_amount

            record["금액(억원)"] = (
                actual_amount
                / AMOUNT_DIVISOR
            )

            record["누적금액"] = (
                current_amount
            )

            record["계산방식"] = calculation

            record["데이터구분"] = "실제분기"

            output.append(record)

    # --------------------------------------------------------
    # 결과 저장
    # --------------------------------------------------------

    result = pd.DataFrame(
        output
    )

    if result.empty:

        log(
            "실제 분기 실적 결과가 없습니다."
        )

        return result

    result = result.sort_values(
        [
            "종목코드",
            "연도",
            "분기번호",
            "항목",
        ]
    ).reset_index(drop=True)

    result["원본금액"] = pd.to_numeric(
        result["원본금액"],
        errors="coerce"
    )

    result["금액(억원)"] = (
        result["원본금액"]
        / AMOUNT_DIVISOR
    )

    summary = (
        result.groupby(
            ["연도", "분기"],
            dropna=False
        )
        .size()
        .reset_index(
            name="데이터건수"
        )
    )

    save_records(
        summary,
        RESULT_DIR / "quarterly_summary.csv"
    )

    save_records(
        result,
        RESULT_DIR / "latest_quarterly.csv"
    )

    log(
        f"실제 분기 실적 계산 완료: "
        f"{len(result):,}행"
    )

    log(
        "분기별 건수: "
        + str(
            result["분기"].value_counts().to_dict()
        )
    )

    return result


# ============================================================
# 24. 재무 데이터 검증
# ============================================================

def validate_financial_data():

    log(
        "재무 데이터 검증 시작"
    )

    reports = []

    for name, filename in (
        ("annual", "latest.csv"),
        ("quarterly", "latest_quarterly.csv"),
    ):

        df = read_csv_safe(
            RESULT_DIR / filename
        )

        if df.empty:
            continue

        amount = pd.to_numeric(
            df["원본금액"],
            errors="coerce"
        )

        reports.append({

            "dataset": name,

            "rows": len(df),

            "missing_amount": int(
                amount.isna().sum()
            ),

            "negative_amount": int(
                (amount < 0).sum()
            ),

            "duplicate_rows": int(
                df.duplicated(
                    subset=[
                        "종목코드",
                        "연도",
                        "항목",
                        "재무제표",
                    ],
                    keep=False
                ).sum()
            ),

        })

    validation = pd.DataFrame(
        reports
    )

    save_records(
        validation,
        RESULT_DIR / "data_validation.csv"
    )

    log(
        "재무 데이터 검증 완료"
    )

    return validation


# ============================================================
# 25. 결과 통합
# ============================================================

def build_results():

    log("=" * 60)

    log(
        "전체 결과 통합 시작"
    )

    log("=" * 60)

    annual = build_annual_results()

    quarterly = convert_cumulative_to_quarterly()

    validation = validate_financial_data()

    log("=" * 60)

    log(
        f"연간 데이터: {len(annual):,}행"
    )

    log(
        f"분기 데이터: {len(quarterly):,}행"
    )

    log(
        "결과 통합 완료"
    )

    log("=" * 60)

    return annual, quarterly, validation


# ============================================================
# 26. 실행 정보
# ============================================================

def save_run_info(
    stocks,
    end_year,
    market,
    quarterly,
    years
):

    linked = (
        stocks["dart_linked"]
        .astype(str)
        .str.lower()
        .isin([
            "true",
            "1"
        ])
        if "dart_linked" in stocks.columns
        else pd.Series(
            False,
            index=stocks.index
        )
    )

    info = {

        "project": "Korea Stock Screener 5.0",

        "updated_at": time.strftime(
            "%Y-%m-%d %H:%M:%S"
        ),

        "end_year": end_year,

        "market": market,

        "total_stocks": len(stocks),

        "dart_linked": int(
            linked.sum()
        ),

        "dart_unlinked": int(
            (~linked).sum()
        ),

        "quarterly": quarterly,

        "quarterly_years": years,

        "krx_api": KRX_API_URL,

    }

    path = (
        RESULT_DIR / "run_info.json"
    )

    temporary = path.with_suffix(
        ".tmp"
    )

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
# 27. CLI
# ============================================================

def parse_args():

    parser = argparse.ArgumentParser(
        description="Korea Stock Screener 5.0"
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
        default="2024,2025"
    )

    parser.add_argument(
        "--resume",
        action="store_true"
    )

    parser.add_argument(
        "--refresh-corp",
        action="store_true"
    )

    parser.add_argument(
        "--build-only",
        action="store_true"
    )

    parser.add_argument(
        "--skip-annual",
        action="store_true"
    )

    parser.add_argument(
        "--skip-quarterly",
        action="store_true"
    )

    return parser.parse_args()


# ============================================================
# 28. 메인 실행
# ============================================================

def main():

    args = parse_args()

    if args.build_only:

        build_results()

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
            "종료 연도가 잘못되었습니다."
        )

    try:

        years = [
            int(value.strip())
            for value in args.quarterly_years.split(",")
        ]

    except ValueError as error:

        raise ValueError(
            "분기 연도 형식이 잘못되었습니다."
        ) from error

    if len(years) != 2:

        raise ValueError(
            "분기 연도는 두 개를 입력해야 합니다."
        )

    if years[0] >= years[1]:

        raise ValueError(
            "분기 연도는 과거부터 입력해야 합니다."
        )

    if min(years) < 2000:

        raise ValueError(
            "분기 연도가 잘못되었습니다."
        )

    log("=" * 60)

    log(
        "Korea Stock Screener 5.0 시작"
    )

    log("=" * 60)

    log(
        "1. KRX 상장종목 수집"
    )

    stocks = get_krx_stocks()

    log(
        "2. DART 기업코드 매칭"
    )

    stocks = merge_dart_codes(
        stocks,
        force_refresh=args.refresh_corp
    )

    save_run_info(
        stocks,
        args.end_year,
        args.market,
        args.quarterly,
        years
    )

    if not args.skip_annual:

        log(
            "3. 연간 재무정보 수집"
        )

        run_annual(
            stocks,
            args.end_year,
            args.market,
            args.resume
        )

    if (
        args.quarterly
        and not args.skip_quarterly
    ):

        log(
            "4. 분기 누적 재무정보 수집"
        )

        run_quarterly(
            stocks,
            years,
            args.market,
            args.resume
        )

    log(
        "5. 결과 통합"
    )

    build_results()

    log("=" * 60)

    log(
        "Korea Stock Screener 5.0 완료"
    )

    log("=" * 60)


# ============================================================
# 29. 프로그램 시작
# ============================================================

if __name__ == "__main__":

    try:

        main()

    except KeyboardInterrupt:

        log(
            "사용자 중단"
        )

        sys.exit(130)

    except Exception as error:

        log(
            "실행 오류: "
            + clean_error(
                error,
                KRX_KEY
            )
        )

        sys.exit(1)
