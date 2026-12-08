
import os
import re
import sys
import json
import time
import argparse
import logging
import zipfile
import threading
import xml.etree.ElementTree as ET

from io import BytesIO
from pathlib import Path
from datetime import date, timedelta
from collections import deque
from concurrent.futures import (
    ThreadPoolExecutor,
    wait,
    FIRST_COMPLETED,
)
from urllib.parse import unquote

import requests
import pandas as pd
from requests.adapters import HTTPAdapter


# ============================================================
# 1. 기본 설정
# ============================================================

VERSION = "4.4"

BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"
CHECKPOINT_DIR = RESULT_DIR / "checkpoints"
PART_DIR = RESULT_DIR / "parts"

for directory in (RESULT_DIR, CHECKPOINT_DIR, PART_DIR):
    directory.mkdir(parents=True, exist_ok=True)

DART_API_KEY = os.getenv("DART_API_KEY", "").strip()
KRX_KEY = os.getenv("KRX_API_KEY", "").strip()

KRX_API_URL = (
    "https://apis.data.go.kr/1160100/"
    "GetKrxListedInfoService_V2/getItemInfo_V2"
)

DART_API_URL = os.getenv(
    "DART_API_URL",
    "https://opendart.fss.or.kr/api"
).strip()

REQUEST_TIMEOUT = (10, 30)
MAX_RETRIES = 3
DEFAULT_WORKERS = 5
MAX_PENDING_FACTOR = 2
AMOUNT_DIVISOR = 100_000_000

REPORT_CODES = {
    1: "11013",
    2: "11012",
    3: "11014",
    4: "11011",
}

MARKETS = ["ALL", "KOSPI", "KOSDAQ", "KONEX"]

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
        "매출액", "수익(매출액)", "영업수익", "매출",
    },
    "operating_profit": {
        "영업이익", "영업이익(손실)",
    },
}

THREAD_LOCAL = threading.local()
FILE_LOCK = threading.Lock()
LOG_LOCK = threading.Lock()


# ============================================================
# 2. 로깅
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

logger = logging.getLogger("stock-worker")


def log(message):
    with LOG_LOCK:
        logger.info(message)


class FatalAPIError(RuntimeError):
    pass


def clean_error(error, secret=None):
    message = str(error)

    if secret:
        secret = str(secret)
        message = message.replace(secret, "***")
        message = message.replace(unquote(secret), "***")

    return message[:1000]


# ============================================================
# 3. HTTP 세션
# ============================================================

def get_session():
    if not hasattr(THREAD_LOCAL, "session"):
        session = requests.Session()

        session.headers.update({
            "User-Agent": f"KoreaStockScreener/{VERSION}",
            "Accept": "application/json, application/xml, text/xml",
        })

        adapter = HTTPAdapter(
            pool_connections=10,
            pool_maxsize=10,
            max_retries=0,
        )

        session.mount("https://", adapter)
        session.mount("http://", adapter)

        THREAD_LOCAL.session = session

    return THREAD_LOCAL.session


def normalize_service_key(key):
    return unquote(str(key or "").strip())


def request_response(url, params=None, secret=None):
    if not url:
        raise RuntimeError("API URL이 없습니다.")

    last_error = None
    session = get_session()

    for attempt in range(MAX_RETRIES):
        try:
            response = session.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code in (401, 403):
                raise FatalAPIError(
                    f"API 인증 실패 HTTP {response.status_code}"
                )

            if response.status_code == 429:
                if attempt < MAX_RETRIES - 1:
                    time.sleep(2 ** attempt)
                    continue

                raise RuntimeError("API 호출 제한 초과 HTTP 429")

            if response.status_code >= 500:
                if attempt < MAX_RETRIES - 1:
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
        "HTTP 요청 실패: " + clean_error(last_error, secret)
    )


def request_json(url, params=None, secret=None):
    response = request_response(url, params, secret)

    try:
        data = response.json()
    except ValueError as error:
        raise RuntimeError(
            "JSON 응답 오류: " + response.text[:300]
        ) from error

    if not isinstance(data, dict):
        raise RuntimeError("JSON 객체가 아닙니다.")

    return data


# ============================================================
# 4. 공통 데이터 정규화
# ============================================================

def normalize_stock_code(value):
    if value is None or pd.isna(value):
        return None

    raw = re.sub(r"\.0$", "", str(value).strip())
    raw = re.sub(r"\s+", "", raw)

    if not re.fullmatch(r"\d{1,6}", raw):
        return None

    return raw.zfill(6)


def normalize_corp_code(value):
    if value is None or pd.isna(value):
        return None

    raw = re.sub(r"[^0-9]", "", str(value))

    return raw if re.fullmatch(r"\d{8}", raw) else None


def normalize_market(value):
    if value is None or pd.isna(value):
        return "UNKNOWN"

    raw = re.sub(
        r"[\s_-]+",
        "",
        str(value).strip().upper()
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

    if raw.lower() in ("", "-", "nan", "none", "null"):
        return None

    raw = raw.replace(",", "")

    negative = raw.startswith("(") and raw.endswith(")")

    if negative:
        raw = raw[1:-1]

    try:
        result = float(raw)
        return -result if negative else result
    except (ValueError, TypeError):
        return None


# ============================================================
# 5. 파일 저장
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
    path.parent.mkdir(parents=True, exist_ok=True)

    with FILE_LOCK:
        temporary = path.with_name(
            path.name + f".{threading.get_ident()}.tmp"
        )

        df.to_csv(
            temporary,
            index=False,
            encoding="utf-8-sig",
        )

        os.replace(temporary, path)


def read_csv_safe(path):
    path = Path(path)

    if not path.exists():
        return pd.DataFrame()

    try:
        return pd.read_csv(path, dtype=str)
    except Exception as error:
        log(f"CSV 읽기 실패 {path.name}: {clean_error(error)}")
        return pd.DataFrame()


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    temporary = path.with_name(
        path.name + f".{threading.get_ident()}.tmp"
    )

    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    os.replace(temporary, path)


# ============================================================
# 6. 체크포인트
# ============================================================

def safe_token(value):
    return re.sub(r"[^A-Za-z0-9_-]", "", str(value))


def part_path(mode, year, code, report=""):
    return PART_DIR / (
        f"{safe_token(mode)}_"
        f"{safe_token(year)}_"
        f"{safe_token(report)}_"
        f"{safe_token(code)}.csv"
    )


def checkpoint_path(mode, year, code, report=""):
    return CHECKPOINT_DIR / (
        f"{safe_token(mode)}_"
        f"{safe_token(year)}_"
        f"{safe_token(report)}_"
        f"{safe_token(code)}.json"
    )


def is_completed(mode, year, code, report=""):
    cp = checkpoint_path(mode, year, code, report)
    part = part_path(mode, year, code, report)

    if not cp.exists() or not part.exists():
        return False

    try:
        data = json.loads(cp.read_text(encoding="utf-8"))

        if data.get("status") != "completed":
            return False

        # 완료 체크포인트가 있어도 파트 파일이 비정상이면 재수집
        pd.read_csv(part, nrows=1)

        return True

    except Exception:
        return False


def save_checkpoint(
    mode,
    year,
    code,
    report="",
    status="completed",
    error=None,
):
    atomic_json(
        checkpoint_path(mode, year, code, report),
        {
            "mode": mode,
            "year": str(year),
            "report": str(report),
            "code": str(code),
            "status": status,
            "error": clean_error(error, DART_API_KEY) if error else None,
            "updated_at": time.time(),
        },
    )


# ============================================================
# 7. 오류 기록
# ============================================================

def save_error(mode, year, code, error, report=""):
    path = RESULT_DIR / "errors.csv"

    record = {
        "mode": mode,
        "year": str(year),
        "report": str(report),
        "stock_code": str(code),
        "error": clean_error(error, DART_API_KEY),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    with FILE_LOCK:
        old = read_csv_safe(path)

        df = pd.concat(
            [old, pd.DataFrame([record])],
            ignore_index=True,
        )

        temporary = path.with_name(
            path.name + f".{threading.get_ident()}.tmp"
        )

        df.to_csv(
            temporary,
            index=False,
            encoding="utf-8-sig",
        )

        os.replace(temporary, path)


# ============================================================
# 8. KRX XML 파싱
# ============================================================

def local_tag(tag):
    return str(tag).split("}")[-1]


def xml_item_to_dict(element):
    result = {}

    for child in element:
        key = local_tag(child.tag)
        value = child.text.strip() if child.text else ""

        result[key] = value

    return result


def parse_krx_xml(content):
    root = ET.fromstring(content)

    nodes = list(root.iter())

    header = {}
    body = {}
    items = []

    for node in nodes:
        tag = local_tag(node.tag)

        if tag == "header":
            header = {
                local_tag(child.tag): (
                    child.text.strip() if child.text else ""
                )
                for child in node
            }

        if tag == "body":
            for child in node:
                child_tag = local_tag(child.tag)

                if child_tag == "totalCount":
                    body["totalCount"] = (
                        child.text.strip() if child.text else "0"
                    )

                if child_tag == "items":
                    for item in child:
                        if local_tag(item.tag) == "item":
                            items.append(xml_item_to_dict(item))

        if tag == "item" and not items:
            items.append(xml_item_to_dict(node))

    return {
        "response": {
            "header": header,
            "body": {
                "totalCount": body.get("totalCount", 0),
                "items": {"item": items},
            },
        }
    }


# ============================================================
# 9. KRX JSON/XML 응답 자동 판별
# ============================================================

def parse_krx_response(response):
    content = response.content

    if not content:
        raise RuntimeError("KRX 빈 응답")

    try:
        data = response.json()

        # JSON 안에 XML 문자열이 들어오는 예외 처리
        if isinstance(data, str):
            stripped = data.strip()

            if stripped.startswith("<"):
                return parse_krx_xml(stripped.encode("utf-8"))

            data = json.loads(stripped)

        if isinstance(data, dict):
            return data

    except (ValueError, TypeError):
        pass

    try:
        return parse_krx_xml(content)
    except Exception as error:
        raise RuntimeError(
            "KRX JSON/XML 파싱 실패: "
            + response.text[:500]
        ) from error


def extract_krx_items(data):
    body = data.get("response", data)

    if not isinstance(body, dict):
        raise RuntimeError("KRX response 구조 오류")

    header = body.get("header", {})

    if isinstance(header, dict):
        result_code = str(
            header.get("resultCode", "00")
        ).strip()

        if result_code not in ("00", "0", "200"):
            raise RuntimeError(
                f"KRX API 오류 [{result_code}]: "
                f"{header.get('resultMsg', '')}"
            )

    response_body = body.get("body", {})

    if not isinstance(response_body, dict):
        raise RuntimeError("KRX body 형식 오류")

    items = response_body.get("items", [])

    # items가 JSON 문자열인 경우
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            items = []

    # items.item 형식
    if isinstance(items, dict):
        items = items.get("item", items)

    # 단일 item 객체
    if isinstance(items, dict):
        items = [items]

    if items is None:
        items = []

    if not isinstance(items, list):
        raise RuntimeError(
            f"KRX items 형식 오류: {type(items).__name__}"
        )

    return items, response_body


# ============================================================
# 10. KRX 페이지 수집
# ============================================================

def fetch_krx_pages(bas_dt):
    if not KRX_KEY:
        raise FatalAPIError("KRX_API_KEY가 없습니다.")

    rows = []
    page = 1
    page_size = 1000

    while True:
        params = {
            "serviceKey": normalize_service_key(KRX_KEY),
            "basDt": bas_dt,
            "pageNo": page,
            "numOfRows": page_size,
            "resultType": "JSON",
        }

        response = request_response(
            KRX_API_URL,
            params,
            KRX_KEY,
        )

        data = parse_krx_response(response)
        items, body = extract_krx_items(data)

        if not items:
            if page == 1:
                return []
            break

        rows.extend(items)

        try:
            total_count = int(body.get("totalCount", 0) or 0)
        except (ValueError, TypeError):
            total_count = 0

        log(
            f"KRX 페이지 {page}: "
            f"{len(rows):,}/{total_count or '?'}"
        )

        if total_count and len(rows) >= total_count:
            break

        if len(items) < page_size:
            break

        page += 1

    return rows


# ============================================================
# 11. KRX 필드명 자동 매핑
# ============================================================

KRX_FIELD_ALIASES = {
    "srtnCd": [
        "srtnCd", "srtn_cd", "shortCode",
        "stockCode", "isuSrtCd", "isu_cd",
    ],
    "itmsNm": [
        "itmsNm", "itms_nm", "itemName",
        "stockName", "corpNm", "corp_name",
    ],
    "mrktCtg": [
        "mrktCtg", "mrkt_ctg", "market",
        "marketName", "marketCategory",
    ],
    "crno": [
        "crno", "cr_no", "corporationNumber",
    ],
    "corpNm": [
        "corpNm", "corp_name", "companyName",
    ],
    "isinCd": [
        "isinCd", "isin_cd", "isin",
    ],
    "basDt": [
        "basDt", "bas_dt", "baseDate",
    ],
}


def find_column(df, aliases):
    normalized = {
        re.sub(r"[^a-z0-9]", "", str(col).lower()): col
        for col in df.columns
    }

    for alias in aliases:
        key = re.sub(r"[^a-z0-9]", "", alias.lower())

        if key in normalized:
            return normalized[key]

    return None


def normalize_krx_dataframe(rows):
    df = pd.DataFrame(rows)

    if df.empty:
        return df

    output = pd.DataFrame(index=df.index)

    for target, aliases in KRX_FIELD_ALIASES.items():
        source = find_column(df, aliases)

        if source is None:
            output[target] = ""
        else:
            output[target] = df[source]

    return output


# ============================================================
# 12. KRX 상장종목 수집
# ============================================================

def get_krx_stocks():
    log("금융위원회 KRX 상장종목 수집 시작")

    selected_rows = None
    selected_date = None
    last_error = None

    for offset in range(30):
        bas_dt = (
            date.today() - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:
            log(f"KRX 기준일 조회: {bas_dt}")

            rows = fetch_krx_pages(bas_dt)

            if not rows:
                continue

            df = normalize_krx_dataframe(rows)

            if df.empty:
                continue

            # 필드 누락 원인 진단
            if df["srtnCd"].eq("").all():
                raise RuntimeError(
                    "KRX 종목코드 필드 인식 실패. "
                    f"원본 필드: {list(pd.DataFrame(rows).columns)}"
                )

            if df["itmsNm"].eq("").all():
                raise RuntimeError(
                    "KRX 종목명 필드 인식 실패. "
                    f"원본 필드: {list(pd.DataFrame(rows).columns)}"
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
                + clean_error(error, KRX_KEY)
            )

    if selected_rows is None:
        raise RuntimeError(
            "KRX 종목 조회 실패: "
            + clean_error(last_error, KRX_KEY)
        )

    df = selected_rows.copy()

    for col in KRX_FIELD_ALIASES:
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

    df = df[
        df["srtnCd"].notna()
        & df["itmsNm"].ne("")
    ].copy()

    if df.empty:
        raise RuntimeError(
            "유효한 KRX 종목이 없습니다. "
            "KRX 원본 필드와 응답 내용을 확인해야 합니다."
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
        r"\d{13}", na=False
    )

    df["market_raw"] = df["mrktCtg"]
    df["mrktCtg"] = df["market_raw"].apply(
        normalize_market
    )

    df["krx_bas_dt"] = selected_date

    save_records(
        df[df.duplicated("srtnCd", keep=False)],
        RESULT_DIR / "krx_duplicates.csv",
    )

    market_counts = df.groupby("srtnCd")["mrktCtg"].nunique()
    conflicts = market_counts[market_counts > 1].index

    save_records(
        df[df["srtnCd"].isin(conflicts)],
        RESULT_DIR / "krx_market_conflicts.csv",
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
        df.sort_values([
            "_crno_priority",
            "_market_priority",
            "itmsNm",
        ])
        .drop_duplicates("srtnCd", keep="first")
        .drop(columns=[
            "_crno_priority",
            "_market_priority",
        ])
        .reset_index(drop=True)
    )

    save_records(df, RESULT_DIR / "krx_stocks.csv")

    log(f"KRX 수집 완료: {len(df):,}개")

    log(
        "시장별 종목: "
        + str(df["mrktCtg"].value_counts().to_dict())
    )

    return df


# ============================================================
# 13. DART 기업코드 ZIP
# ============================================================

def get_dart_corp_codes(force_refresh=False):
    if not DART_API_KEY:
        raise FatalAPIError("DART_API_KEY가 없습니다.")

    cache_path = RESULT_DIR / "dart_corp_codes.csv"

    if not force_refresh and cache_path.exists():
        cached = read_csv_safe(cache_path)

        required = {
            "corp_code",
            "corp_name",
            "stock_code",
            "modify_date",
        }

        if required.issubset(cached.columns) and not cached.empty:
            log(f"DART 캐시 사용: {len(cached):,}개")
            return cached

    url = DART_API_URL.rstrip("/") + "/corpCode.xml"

    log("DART 기업코드 ZIP 다운로드")

    response = request_response(
        url,
        {"crtfc_key": DART_API_KEY},
        DART_API_KEY,
    )

    content = response.content

    if not zipfile.is_zipfile(BytesIO(content)):
        try:
            root = ET.fromstring(content)

            raise FatalAPIError(
                f"DART 오류 [{root.findtext('status', '')}]: "
                f"{root.findtext('message', '')}"
            )
        except ET.ParseError as error:
            raise RuntimeError(
                "DART 응답이 ZIP 파일이 아닙니다."
            ) from error

    with zipfile.ZipFile(BytesIO(content)) as archive:
        xml_files = [
            name for name in archive.namelist()
            if name.lower().endswith(".xml")
        ]

        if not xml_files:
            raise RuntimeError("DART XML 파일이 없습니다.")

        root = ET.fromstring(archive.read(xml_files[0]))

    records = []

    for item in root.iter():
        if local_tag(item.tag) != "list":
            continue

        values = {
            local_tag(child.tag): (
                child.text.strip() if child.text else ""
            )
            for child in item
        }

        corp_code = normalize_corp_code(
            values.get("corp_code")
        )

        if not corp_code:
            continue

        records.append({
            "corp_code": corp_code,
            "corp_name": values.get("corp_name", ""),
            "stock_code": normalize_stock_code(
                values.get("stock_code")
            ),
            "modify_date": values.get("modify_date", ""),
        })

    if not records:
        raise RuntimeError("DART 기업코드 데이터가 없습니다.")

    df = pd.DataFrame(records)

    save_records(df, cache_path)

    log(f"DART 기업코드 수집 완료: {len(df):,}개")

    return df


# ============================================================
# 14. KRX - DART 매칭
# ============================================================

def merge_dart_codes(stocks, force_refresh=False):
    log("KRX - DART 기업코드 매칭 시작")

    dart = get_dart_corp_codes(force_refresh)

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

    save_records(
        dart[dart.duplicated("stock_code", keep=False)],
        RESULT_DIR / "dart_duplicates.csv",
    )

    dart = (
        dart.sort_values(
            ["stock_code", "modify_date", "corp_code"],
            ascending=[True, False, True],
        )
        .drop_duplicates("stock_code", keep="first")
    )

    stocks = stocks.copy()

    stocks["srtnCd"] = stocks["srtnCd"].apply(
        normalize_stock_code
    )

    stocks = stocks[stocks["srtnCd"].notna()].copy()

    stocks = stocks.drop(
        columns=[
            col for col in (
                "corp_code",
                "corp_name",
                "dart_linked",
            )
            if col in stocks.columns
        ]
    )

    merged = stocks.merge(
        dart[["stock_code", "corp_code", "corp_name"]],
        left_on="srtnCd",
        right_on="stock_code",
        how="left",
        validate="many_to_one",
    )

    merged = merged.drop(columns=["stock_code"])

    merged["dart_linked"] = (
        merged["corp_code"].notna()
        & merged["corp_code"].ne("")
    )

    save_records(
        merged[~merged["dart_linked"]],
        RESULT_DIR / "dart_link_errors.csv",
    )

    save_records(merged, RESULT_DIR / "krx_stocks.csv")

    linked = int(merged["dart_linked"].sum())

    log(f"전체 종목: {len(merged):,}")
    log(f"DART 연결 성공: {linked:,}")
    log(f"DART 연결 실패: {len(merged) - linked:,}")

    if len(merged):
        log(f"연결률: {linked / len(merged) * 100:.2f}%")

    return merged


# ============================================================
# 15. DART 재무 API
# ============================================================

def fetch_dart_financial(stock, year, reprt_code, fs_div):
    corp_code = normalize_corp_code(stock.get("corp_code"))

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

    data = request_json(url, params, DART_API_KEY)

    status = str(data.get("status", ""))

    if status == "013":
        return []

    if status != "000":
        if status in ("010", "011", "012"):
            raise FatalAPIError(
                f"DART 인증/사용제한 오류 [{status}]: "
                + str(data.get("message", ""))
            )

        raise RuntimeError(
            f"DART 오류 [{status}]: {data.get('message', '')}"
        )

    items = data.get("list", [])

    if not isinstance(items, list):
        raise RuntimeError("DART list 응답 형식 오류")

    return items


def fetch_financial_with_fallback(stock, year, reprt_code):
    cfs = fetch_dart_financial(
        stock, year, reprt_code, "CFS"
    )

    if cfs:
        return cfs, "CFS"

    ofs = fetch_dart_financial(
        stock, year, reprt_code, "OFS"
    )

    if ofs:
        return ofs, "OFS"

    return [], None


# ============================================================
# 16. 재무 계정 식별
# ============================================================

def identify_metric(item):
    account_id = str(
        item.get("account_id", "")
    ).strip()

    account_name = str(
        item.get("account_nm", "")
    ).strip()

    for metric, ids in METRIC_ACCOUNT_IDS.items():
        if account_id in ids:
            return metric, 1

    for metric, names in METRIC_NAMES.items():
        if account_name in names:
            return metric, 2

    return None, 99


def extract_financial_records(
    stock,
    year,
    quarter,
    reprt_code,
    items,
    fs_div,
):
    candidates = {
        "revenue": [],
        "operating_profit": [],
    }

    for item in items:
        if str(item.get("sj_div", "")).strip() not in (
            "IS", "CIS"
        ):
            continue

        metric, priority = identify_metric(item)

        if metric is None:
            continue

        amount = parse_amount(
            item.get("thstrm_amount")
        )

        if amount is None:
            continue

        candidates[metric].append({
            "priority": priority,
            "account_id": str(item.get("account_id", "")),
            "account_name": str(item.get("account_nm", "")),
            "amount": amount,
            "currency": str(item.get("currency", "KRW")),
            "thstrm_nm": str(item.get("thstrm_nm", "")),
            "frmtrm_nm": str(item.get("frmtrm_nm", "")),
        })

    output = []

    for metric, rows in candidates.items():
        if not rows:
            continue

        rows.sort(
            key=lambda x: (
                x["priority"],
                x["account_id"],
                x["account_name"],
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
            "금액(억원)": amount / AMOUNT_DIVISOR,
            "통화": selected["currency"],
            "보고서코드": reprt_code,
            "당기명": selected["thstrm_nm"],
            "전기명": selected["frmtrm_nm"],
            "데이터구분": "누적" if quarter else "연간",
        })

    return output


# ============================================================
# 17. 종목별 재무 수집
# ============================================================

def collect_one_report(
    stock,
    year,
    report_key,
    reprt_code,
    mode,
    resume,
):
    code = stock["srtnCd"]

    output_path = part_path(
        mode, year, code, report_key
    )

    if resume and is_completed(
        mode, year, code, report_key
    ):
        return read_csv_safe(output_path).to_dict("records")

    last_error = None

    for attempt in range(2):
        try:
            items, fs_div = fetch_financial_with_fallback(
                stock, year, reprt_code
            )

            records = extract_financial_records(
                stock,
                year,
                None if mode == "annual" else report_key,
                reprt_code,
                items,
                fs_div,
            )

            # 빈 결과도 정상 완료로 기록
            save_records(records, output_path)

            save_checkpoint(
                mode,
                year,
                code,
                report_key,
                "completed",
            )

            return records

        except FatalAPIError:
            raise

        except Exception as error:
            last_error = error

            if attempt == 0:
                time.sleep(1)

    save_checkpoint(
        mode,
        year,
        code,
        report_key,
        "failed",
        last_error,
    )

    raise last_error


# ============================================================
# 18. 시장 필터
# ============================================================

def filter_market(stocks, market):
    if market == "ALL":
        return stocks.copy()

    return stocks[
        stocks["mrktCtg"] == market
    ].copy()


def get_linked_stocks(stocks, market):
    stocks = filter_market(stocks, market)

    if "dart_linked" in stocks.columns:
        linked = (
            stocks["dart_linked"]
            .astype(str)
            .str.lower()
            .isin(["true", "1"])
        )

        stocks = stocks[linked].copy()

    else:
        stocks = stocks[
            stocks["corp_code"].notna()
        ].copy()

    return stocks.reset_index(drop=True)


# ============================================================
# 19. 메모리 제한 병렬 엔진
# ============================================================

def run_parallel(
    stocks,
    year,
    report_key,
    reprt_code,
    mode,
    resume,
    workers,
):
    total = len(stocks)

    if total == 0:
        log("수집 대상이 없습니다.")
        return

    log(
        f"{year} {report_key} 수집 시작: "
        f"{total:,}개 / workers={workers}"
    )

    start_time = time.time()

    completed = 0
    success = 0
    failure = 0

    stock_iter = iter(
        stock.to_dict()
        for _, stock in stocks.iterrows()
    )

    pending = {}

    max_pending = max(
        workers,
        workers * MAX_PENDING_FACTOR,
    )

    def submit_next(executor):
        try:
            stock = next(stock_iter)
        except StopIteration:
            return False

        future = executor.submit(
            collect_one_report,
            stock,
            year,
            report_key,
            reprt_code,
            mode,
            resume,
        )

        pending[future] = stock
        return True

    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="dart-worker",
    ) as executor:

        for _ in range(min(total, max_pending)):
            submit_next(executor)

        while pending:
            done, _ = wait(
                pending,
                return_when=FIRST_COMPLETED,
            )

            for future in done:
                stock = pending.pop(future)
                code = stock["srtnCd"]

                completed += 1

                try:
                    future.result()
                    success += 1

                except FatalAPIError:
                    for running in pending:
                        running.cancel()
                    raise

                except Exception as error:
                    failure += 1

                    log(
                        f"수집 실패 {code}: "
                        + clean_error(error, DART_API_KEY)
                    )

                    save_error(
                        mode,
                        year,
                        code,
                        error,
                        report_key,
                    )

                if completed % 25 == 0 or completed == total:
                    elapsed = time.time() - start_time
                    speed = completed / elapsed if elapsed else 0

                    remaining = (
                        (total - completed) / speed
                        if speed else 0
                    )

                    log(
                        f"[진행률] {year} {report_key} "
                        f"{completed:,}/{total:,} "
                        f"({completed / total * 100:.1f}%) "
                        f"성공 {success:,} "
                        f"실패 {failure:,} "
                        f"속도 {speed:.2f}/초 "
                        f"잔여 {remaining / 60:.1f}분"
                    )

                submit_next(executor)

    elapsed = time.time() - start_time

    log(
        f"{year} {report_key} 완료 | "
        f"성공 {success:,} | 실패 {failure:,} | "
        f"소요 {elapsed / 60:.1f}분"
    )


# ============================================================
# 20. 연간 수집
# ============================================================

def run_annual(
    stocks,
    end_year,
    market,
    resume,
    workers,
):
    stocks = get_linked_stocks(stocks, market)

    start_year = end_year - 4

    log(f"연간 수집 대상: {len(stocks):,}개")

    for year in range(start_year, end_year + 1):
        run_parallel(
            stocks,
            year,
            "ANNUAL",
            REPORT_CODES[4],
            "annual",
            resume,
            workers,
        )

    log("연간 재무정보 수집 완료")


# ============================================================
# 21. 분기 수집
# ============================================================

def run_quarterly(
    stocks,
    years,
    market,
    resume,
    workers,
):
    stocks = get_linked_stocks(stocks, market)

    log(f"분기 수집 대상: {len(stocks):,}개")

    reports = [
        ("Q1", REPORT_CODES[1]),
        ("Q2", REPORT_CODES[2]),
        ("Q3", REPORT_CODES[3]),
        ("Q4", REPORT_CODES[4]),
    ]

    for year in years:
        for quarter, reprt_code in reports:
            run_parallel(
                stocks,
                year,
                quarter,
                reprt_code,
                "quarterly",
                resume,
                workers,
            )

    log("분기 누적 수집 완료")


# ============================================================
# 22. 파트 파일 통합
# ============================================================

def collect_part_files(mode):
    files = sorted(PART_DIR.glob(f"{mode}_*.csv"))

    frames = []

    for path in files:
        try:
            df = pd.read_csv(path)

            if not df.empty:
                frames.append(df)

        except Exception as error:
            log(
                f"파트 읽기 실패 {path.name}: "
                + clean_error(error)
            )

    if not frames:
        return pd.DataFrame()

    return pd.concat(
        frames,
        ignore_index=True,
    )


# ============================================================
# 23. 연간 결과
# ============================================================

def build_annual_results():
    df = collect_part_files("annual")

    if df.empty:
        log("연간 재무 데이터가 없습니다.")
        return df

    df["연도"] = pd.to_numeric(
        df["연도"], errors="coerce"
    )

    df["원본금액"] = pd.to_numeric(
        df["원본금액"], errors="coerce"
    )

    df["금액(억원)"] = (
        df["원본금액"] / AMOUNT_DIVISOR
    )

    df = df.drop_duplicates(
        subset=[
            "종목코드",
            "연도",
            "재무제표",
            "항목",
        ],
        keep="last",
    )

    df = df.sort_values(
        ["종목코드", "연도", "항목"]
    ).reset_index(drop=True)

    save_records(df, RESULT_DIR / "latest.csv")

    log(f"연간 통합 완료: {len(df):,}행")

    return df


# ============================================================
# 24. 누적 실적 -> 실제 분기 실적
# ============================================================

def convert_cumulative_to_quarterly():
    log("실제 분기 실적 계산 시작")

    df = collect_part_files("quarterly")

    if df.empty:
        log("분기 데이터가 없습니다.")
        return pd.DataFrame()

    df["연도"] = pd.to_numeric(
        df["연도"], errors="coerce"
    )

    df["원본금액"] = pd.to_numeric(
        df["원본금액"], errors="coerce"
    )

    df["분기번호"] = pd.to_numeric(
        df["분기"].astype(str).str.extract(
            r"Q([1-4])"
        )[0],
        errors="coerce",
    )

    df = df.dropna(
        subset=["연도", "분기번호", "원본금액"]
    ).copy()

    df["분기번호"] = df["분기번호"].astype(int)

    keys = [
        "종목코드",
        "연도",
        "재무제표",
        "항목",
    ]

    df = df.sort_values(keys + ["분기번호"])

    df = df.drop_duplicates(
        subset=keys + ["분기번호"],
        keep="last",
    )

    output = []

    for _, group in df.groupby(keys, dropna=False):
        group = group.sort_values("분기번호")

        values = {
            int(row["분기번호"]): row
            for _, row in group.iterrows()
        }

        previous = None

        for quarter in range(1, 5):
            current = values.get(quarter)

            if current is None:
                continue

            current_amount = float(
                current["원본금액"]
            )

            if quarter == 1:
                actual_amount = current_amount

            else:
                if previous is None:
                    previous = current
                    continue

                previous_amount = float(
                    previous["원본금액"]
                )

                actual_amount = (
                    current_amount - previous_amount
                )

            record = current.to_dict()

            record["분기"] = quarter
            record["분기번호"] = quarter
            record["원본금액"] = actual_amount

            record["금액(억원)"] = (
                actual_amount / AMOUNT_DIVISOR
            )

            record["데이터구분"] = "실제분기"
            record["누적금액"] = current_amount

            record["계산방식"] = (
                "1분기 누적"
                if quarter == 1
                else "당기 누적 - 직전 누적"
            )

            output.append(record)
            previous = current

    result = pd.DataFrame(output)

    if not result.empty:
        result = result.sort_values(
            [
                "종목코드",
                "연도",
                "분기번호",
                "항목",
            ]
        )

    save_records(
        result,
        RESULT_DIR / "latest_quarterly.csv",
    )

    log(f"실제 분기 실적 계산 완료: {len(result):,}행")

    return result


# ============================================================
# 25. 데이터 검증
# ============================================================

def validate_financial_data():
    log("재무 데이터 검증 시작")

    reports = []

    for name, filename in (
        ("annual", "latest.csv"),
        ("quarterly", "latest_quarterly.csv"),
    ):
        df = read_csv_safe(RESULT_DIR / filename)

        if df.empty:
            continue

        amount = pd.to_numeric(
            df["원본금액"], errors="coerce"
        )

        duplicate_keys = (
            [
                "종목코드",
                "연도",
                "항목",
                "재무제표",
            ]
            if name == "annual"
            else [
                "종목코드",
                "연도",
                "분기",
                "항목",
                "재무제표",
            ]
        )

        reports.append({
            "dataset": name,
            "rows": len(df),
            "missing_amount": int(amount.isna().sum()),
            "negative_amount": int((amount < 0).sum()),
            "duplicate_rows": int(
                df.duplicated(
                    subset=duplicate_keys,
                    keep=False,
                ).sum()
            ),
        })

    validation = pd.DataFrame(reports)

    save_records(
        validation,
        RESULT_DIR / "data_validation.csv",
    )

    log("재무 데이터 검증 완료")

    return validation


# ============================================================
# 26. 결과 통합
# ============================================================

def build_results():
    log("=" * 60)
    log("전체 결과 통합 시작")
    log("=" * 60)

    annual = build_annual_results()

    quarterly = convert_cumulative_to_quarterly()

    validation = validate_financial_data()

    log("=" * 60)
    log(f"연간 데이터: {len(annual):,}행")
    log(f"분기 데이터: {len(quarterly):,}행")
    log("결과 통합 완료")
    log("=" * 60)

    return annual, quarterly, validation


# ============================================================
# 27. 실행 정보
# ============================================================

def save_run_info(
    stocks,
    end_year,
    market,
    quarterly,
    years,
    workers,
):
    linked = (
        stocks["dart_linked"]
        .astype(str)
        .str.lower()
        .isin(["true", "1"])
        if "dart_linked" in stocks.columns
        else pd.Series(False, index=stocks.index)
    )

    info = {
        "project": f"Korea Stock Screener {VERSION}",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "end_year": end_year,
        "market": market,
        "total_stocks": len(stocks),
        "dart_linked": int(linked.sum()),
        "dart_unlinked": int((~linked).sum()),
        "quarterly": quarterly,
        "quarterly_years": years,
        "workers": workers,
        "krx_api": KRX_API_URL,
    }

    atomic_json(
        RESULT_DIR / "run_info.json",
        info,
    )


# ============================================================
# 28. CLI
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description=f"Korea Stock Screener {VERSION}"
    )

    parser.add_argument(
        "--end-year",
        type=int,
        default=date.today().year,
    )

    parser.add_argument(
        "--market",
        choices=MARKETS,
        default="ALL",
    )

    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
    )

    parser.add_argument(
        "--quarterly",
        action="store_true",
    )

    parser.add_argument(
        "--quarterly-years",
        default="2024,2025",
    )

    parser.add_argument(
        "--resume",
        action="store_true",
    )

    parser.add_argument(
        "--refresh-corp",
        action="store_true",
    )

    parser.add_argument(
        "--build-only",
        action="store_true",
    )

    parser.add_argument(
        "--skip-annual",
        action="store_true",
    )

    parser.add_argument(
        "--skip-quarterly",
        action="store_true",
    )

    return parser.parse_args()


# ============================================================
# 29. 메인
# ============================================================

def main():
    args = parse_args()

    if args.build_only:
        build_results()
        return

    if not KRX_KEY:
        raise FatalAPIError("KRX_API_KEY가 없습니다.")

    if not DART_API_KEY:
        raise FatalAPIError("DART_API_KEY가 없습니다.")

    if args.end_year < 2000:
        raise ValueError("종료 연도가 잘못되었습니다.")

    if not 1 <= args.workers <= 10:
        raise ValueError(
            "workers는 1~10 사이로 설정하세요."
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
        raise ValueError("분기 연도가 잘못되었습니다.")

    log("=" * 60)
    log(f"Korea Stock Screener {VERSION} 시작")
    log(f"병렬 작업자: {args.workers}")
    log(f"재개 모드: {args.resume}")
    log("=" * 60)

    log("1. KRX 상장종목 수집")

    stocks = get_krx_stocks()

    log("2. DART 기업코드 매칭")

    stocks = merge_dart_codes(
        stocks,
        force_refresh=args.refresh_corp,
    )

    save_run_info(
        stocks,
        args.end_year,
        args.market,
        args.quarterly,
        years,
        args.workers,
    )

    if not args.skip_annual:
        log("3. 연간 재무정보 병렬 수집")

        run_annual(
            stocks,
            args.end_year,
            args.market,
            args.resume,
            args.workers,
        )

    if args.quarterly and not args.skip_quarterly:
        log("4. 분기 재무정보 병렬 수집")

        run_quarterly(
            stocks,
            years,
            args.market,
            args.resume,
            args.workers,
        )

    log("5. 결과 통합")

    build_results()

    log("=" * 60)
    log(f"Korea Stock Screener {VERSION} 완료")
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
