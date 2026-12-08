
import os
import re
import sys
import json
import time
import argparse
import logging
from pathlib import Path
from datetime import date, timedelta
from typing import Optional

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

FIN_API_KEY = os.getenv("FIN_API_KEY", "").strip()
KRX_KEY = os.getenv("KRX_API_KEY", "").strip()
DART_API_KEY = os.getenv("DART_API_KEY", "").strip()

FIN_API_URL = os.getenv(
    "FIN_API_URL",
    ""
).strip()

KRX_API_URL = os.getenv(
    "KRX_API_URL",
    ""
).strip()

DART_API_URL = os.getenv(
    "DART_API_URL",
    "https://opendart.fss.or.kr/api"
).strip()

REQUEST_TIMEOUT = 30
MAX_RETRIES = 3

MARKETS = [
    "ALL",
    "KOSPI",
    "KOSDAQ",
    "KONEX",
]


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


def clean_error(error, secret=None):

    message = str(error)

    if secret:
        message = message.replace(
            secret,
            "***"
        )

    return message[:1000]


class FatalAPIError(RuntimeError):
    pass


# ============================================================
# 3. HTTP 요청
# ============================================================

SESSION = requests.Session()

SESSION.headers.update({
    "User-Agent": "KoreaStockScreener/1.0",
    "Accept": "application/json",
})


def request_json(
    url,
    params=None,
    secret=None
):

    if not url:
        raise RuntimeError(
            "API URL이 설정되지 않았습니다."
        )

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
                    "API 인증 실패"
                )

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
        "API 요청 실패: "
        + clean_error(last_error, secret)
    )


# ============================================================
# 4. 시장 정규화
# ============================================================

def normalize_market(value):
    """KRX 시장 구분값 정규화."""

    if value is None or pd.isna(value):
        return "UNKNOWN"

    raw = str(value).strip().upper()

    normalized = re.sub(
        r"[\s_-]+",
        "",
        raw
    )

    market_map = {
        "KOSPI": "KOSPI",
        "코스피": "KOSPI",
        "유가증권": "KOSPI",
        "유가증권시장": "KOSPI",
        "KOSPI시장": "KOSPI",

        "KOSDAQ": "KOSDAQ",
        "코스닥": "KOSDAQ",
        "코스닥시장": "KOSDAQ",
        "KOSDAQ시장": "KOSDAQ",

        "KONEX": "KONEX",
        "코넥스": "KONEX",
        "코넥스시장": "KONEX",
    }

    return market_map.get(
        normalized,
        "UNKNOWN"
    )


# ============================================================
# 5. 종목코드 정규화
# ============================================================

def normalize_stock_code(value):

    if value is None or pd.isna(value):
        return None

    raw = str(value).strip()

    raw = re.sub(
        r"\.0$",
        "",
        raw
    )

    raw = re.sub(
        r"\s+",
        "",
        raw
    )

    if not re.fullmatch(r"\d{1,6}", raw):
        return None

    return raw.zfill(6)


# ============================================================
# 6. API 데이터 페이지 수집
# ============================================================

def fetch_krx_pages(bas_dt):
    """
    KRX API 페이지 수집.

    실제 API의 페이지 파라미터와 응답 필드는
    사용하는 KRX API 명세에 맞게 설정해야 합니다.
    """

    if not KRX_API_URL:
        raise RuntimeError(
            "KRX_API_URL 환경변수가 없습니다."
        )

    if not KRX_KEY:
        raise FatalAPIError(
            "KRX_API_KEY가 없습니다."
        )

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

        if not isinstance(data, dict):
            raise RuntimeError(
                "KRX 응답 형식이 올바르지 않습니다."
            )

        body = data.get(
            "response",
            data
        )

        header = body.get(
            "header",
            {}
        )

        result_code = str(
            header.get("resultCode", "00")
        )

        if result_code not in ("00", "0", "200"):
            raise RuntimeError(
                "KRX API 오류: "
                + str(header.get("resultMsg", ""))
            )

        response_body = body.get(
            "body",
            {}
        )

        items = response_body.get(
            "items",
            {}
        )

        if isinstance(items, dict):
            items = items.get(
                "item",
                []
            )

        if isinstance(items, dict):
            items = [items]

        if not items:
            break

        rows.extend(items)

        total_count = response_body.get(
            "totalCount"
        )

        if total_count is not None:

            if len(rows) >= int(total_count):
                break

        if len(items) < page_size:
            break

        page += 1

        time.sleep(0.1)

    return rows


# ============================================================
# 7. KRX 전체 상장종목 조회
# ============================================================

def get_krx_stocks():

    log("KRX 상장종목 조회 시작")

    rows = []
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

            candidate = fetch_krx_pages(
                bas_dt
            )

            if not candidate:
                continue

            candidate_df = pd.DataFrame(
                candidate
            )

            missing = [
                col for col in required
                if col not in candidate_df.columns
            ]

            if missing:
                log(
                    f"KRX 필드 누락: {missing}"
                )
                continue

            candidate_df["srtnCd"] = (
                candidate_df["srtnCd"]
                .apply(normalize_stock_code)
            )

            candidate_df = candidate_df[
                candidate_df["srtnCd"].notna()
            ].copy()

            candidate_df = candidate_df[
                candidate_df["itmsNm"].notna()
            ].copy()

            if candidate_df.empty:
                continue

            rows = candidate_df.to_dict(
                orient="records"
            )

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

    if not rows:

        raise RuntimeError(
            "KRX 종목 조회 실패: "
            + clean_error(last_error, KRX_KEY)
        )

    df = pd.DataFrame(rows)

    for col in [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno"
    ]:

        if col not in df.columns:
            df[col] = ""

        df[col] = (
            df[col]
            .fillna("")
            .astype(str)
            .str.strip()
        )

    df["srtnCd"] = (
        df["srtnCd"]
        .apply(normalize_stock_code)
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

    df["crno_valid"] = (
        df["crno"].str.fullmatch(
            r"\d{13}",
            na=False
        )
    )

    df["market_raw"] = df["mrktCtg"]

    df["mrktCtg"] = (
        df["market_raw"]
        .apply(normalize_market)
    )

    df = df[
        df["srtnCd"].notna()
        & df["itmsNm"].ne("")
    ].copy()

    if df.empty:
        raise RuntimeError(
            "유효한 KRX 종목이 없습니다."
        )

    # 중복 기록
    duplicate_df = df[
        df.duplicated(
            subset=["srtnCd"],
            keep=False
        )
    ].copy()

    if not duplicate_df.empty:

        duplicate_df.to_csv(
            RESULT_DIR / "krx_duplicates.csv",
            index=False,
            encoding="utf-8-sig"
        )

    # 신뢰도 정렬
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

    # 시장 충돌 기록
    market_conflicts = (
        df.groupby("srtnCd")["mrktCtg"]
        .nunique()
    )

    conflict_codes = market_conflicts[
        market_conflicts > 1
    ].index

    if len(conflict_codes):

        conflict_df = df[
            df["srtnCd"].isin(conflict_codes)
        ].copy()

        conflict_df.to_csv(
            RESULT_DIR / "krx_market_conflicts.csv",
            index=False,
            encoding="utf-8-sig"
        )

        log(
            f"시장 충돌 종목: {len(conflict_codes):,}개"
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

    df.to_csv(
        RESULT_DIR / "krx_stocks.csv",
        index=False,
        encoding="utf-8-sig"
    )

    log(
        f"KRX 최종 종목: {len(df):,}개"
    )

    log(
        "시장별 종목: "
        + str(
            df["mrktCtg"].value_counts().to_dict()
        )
    )

    log(
        "법인등록번호 유효: "
        + str(int(df["crno_valid"].sum()))
    )

    return df


# ============================================================
# 8. DART 기업코드 조회
# ============================================================

def get_dart_corp_codes():

    if not DART_API_KEY:
        raise FatalAPIError(
            "DART_API_KEY가 없습니다."
        )

    cache_path = RESULT_DIR / "dart_corp_codes.csv"

    if cache_path.exists():

        df = pd.read_csv(
            cache_path,
            dtype=str
        )

        if not df.empty:
            return df

    url = (
        DART_API_URL.rstrip("/")
        + "/corpCode.xml"
    )

    response = SESSION.get(
        url,
        params={
            "crtfc_key": DART_API_KEY
        },
        timeout=REQUEST_TIMEOUT
    )

    response.raise_for_status()

    import zipfile
    from io import BytesIO

    with zipfile.ZipFile(
        BytesIO(response.content)
    ) as archive:

        xml_name = archive.namelist()[0]

        import xml.etree.ElementTree as ET

        root = ET.fromstring(
            archive.read(xml_name)
        )

    records = []

    for item in root.findall("list"):

        records.append({

            "corp_code": (
                item.findtext("corp_code") or ""
            ),

            "corp_name": (
                item.findtext("corp_name") or ""
            ),

            "stock_code": (
                item.findtext("stock_code") or ""
            ),

            "modify_date": (
                item.findtext("modify_date") or ""
            )

        })

    df = pd.DataFrame(records)

    df.to_csv(
        cache_path,
        index=False,
        encoding="utf-8-sig"
    )

    return df


# ============================================================
# 9. DART 기업코드 연결
# ============================================================

def merge_dart_codes(stocks):

    if not DART_API_KEY:
        log("DART API 미설정: 기업코드 연결 생략")
        return stocks

    dart = get_dart_corp_codes()

    dart["stock_code"] = (
        dart["stock_code"]
        .apply(normalize_stock_code)
    )

    dart = dart[
        dart["stock_code"].notna()
    ].copy()

    dart = dart.drop_duplicates(
        subset=["stock_code"],
        keep="last"
    )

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
        how="left"
    )

    merged.drop(
        columns=["stock_code"],
        inplace=True
    )

    matched = int(
        merged["corp_code"].notna().sum()
    )

    log(
        f"DART 기업코드 연결: {matched:,}개"
    )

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

    return path.exists()


def save_checkpoint(
    mode,
    year,
    code,
    status="completed"
):

    path = checkpoint_path(
        mode,
        year,
        code
    )

    temporary = path.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            {
                "mode": mode,
                "year": year,
                "code": code,
                "status": status,
                "updated_at": time.time()
            },
            ensure_ascii=False
        ),
        encoding="utf-8"
    )

    temporary.replace(path)


# ============================================================
# 11. 연간 재무정보 수집
# ============================================================

def fetch_annual_financial(
    stock,
    year
):
    """
    FIN_API_URL은 실제 재무 API 명세에 맞춰야 합니다.

    아래 파라미터 구조는 일반적인 REST API 예시입니다.
    실제 API가 다른 구조라면 이 함수의 요청 부분을
    해당 API에 맞게 변경해야 합니다.
    """

    if not FIN_API_URL:
        raise RuntimeError(
            "FIN_API_URL이 설정되지 않았습니다."
        )

    code = stock["srtnCd"]

    params = {
        "serviceKey": FIN_API_KEY,
        "stock_code": code,
        "year": year,
        "period": "annual"
    }

    data = request_json(
        FIN_API_URL,
        params,
        FIN_API_KEY
    )

    if isinstance(data, dict):

        items = (
            data.get("items")
            or data.get("data")
            or data.get("list")
            or []
        )

    else:
        items = []

    if isinstance(items, dict):
        items = [items]

    output = []

    for item in items:

        record = {
            "stock_code": code,
            "stock_name": stock["itmsNm"],
            "market": stock["mrktCtg"],
            "year": year,
            "period": "annual"
        }

        if isinstance(item, dict):
            record.update(item)

        output.append(record)

    return output


# ============================================================
# 12. 분기 재무정보 수집
# ============================================================

def fetch_quarterly_financial(
    stock,
    year,
    reprt_code
):

    if not DART_API_KEY:
        raise FatalAPIError(
            "DART_API_KEY가 없습니다."
        )

    corp_code = stock.get("corp_code")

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
        "reprt_code": reprt_code,
        "fs_div": "CFS"
    }

    data = request_json(
        url,
        params,
        DART_API_KEY
    )

    status = str(
        data.get("status", "")
    )

    if status not in ("000", "013"):
        raise RuntimeError(
            "DART 재무정보 오류: "
            + str(data.get("message", ""))
        )

    items = data.get(
        "list",
        []
    )

    output = []

    for item in items:

        record = {
            "stock_code": stock["srtnCd"],
            "stock_name": stock["itmsNm"],
            "market": stock["mrktCtg"],
            "corp_code": corp_code,
            "year": year,
            "reprt_code": reprt_code,
            "period": "quarterly"
        }

        record.update(item)

        output.append(record)

    return output


# ============================================================
# 13. 재무정보 수집 실행
# ============================================================

def filter_market(stocks, market):

    if market == "ALL":
        return stocks.copy()

    return stocks[
        stocks["mrktCtg"] == market
    ].copy()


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

    log(
        f"연간 검색 대상: {len(stocks):,}개"
    )

    all_records = []

    for year in range(
        end_year - 4,
        end_year + 1
    ):

        log(f"연간 검색 시작: {year}")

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

                records = fetch_annual_financial(
                    stock,
                    year
                )

                all_records.extend(records)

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
                    + clean_error(error, FIN_API_KEY)
                )

            if index % 100 == 0:

                log(
                    f"{year}: {index:,}/{len(stocks):,}"
                )

            time.sleep(0.15)

        if all_records:

            output_path = (
                RESULT_DIR
                / f"annual_{year}.csv"
            )

            save_records(
                all_records,
                output_path
            )

            all_records = []

    log("연간 검색 완료")


# ============================================================
# 14. 분기 검색 실행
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

    reprt_codes = {
        "1Q": "11013",
        "2Q": "11012",
        "3Q": "11014",
        "4Q": "11011"
    }

    log(
        f"분기 검색 대상: {len(stocks):,}개"
    )

    for year in years:

        for quarter, reprt_code in reprt_codes.items():

            log(
                f"분기 검색 시작: {year} {quarter}"
            )

            records = []

            for index, (_, stock) in enumerate(
                stocks.iterrows(),
                start=1
            ):

                code = stock["srtnCd"]

                checkpoint_key = (
                    f"{year}_{quarter}"
                )

                if resume and is_completed(
                    "quarterly",
                    checkpoint_key,
                    code
                ):
                    continue

                try:

                    result = fetch_quarterly_financial(
                        stock,
                        year,
                        reprt_code
                    )

                    for item in result:
                        item["quarter"] = quarter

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

                if index % 100 == 0:

                    log(
                        f"{year} {quarter}: "
                        f"{index:,}/{len(stocks):,}"
                    )

                time.sleep(0.15)

            if records:

                output_path = (
                    RESULT_DIR
                    / f"quarterly_{year}_{quarter}.csv"
                )

                save_records(
                    records,
                    output_path
                )

    log("분기 검색 완료")


# ============================================================
# 15. CSV 안전 저장
# ============================================================

def save_records(
    records,
    path
):

    if not records:
        return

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


# ============================================================
# 16. 결과 통합
# ============================================================

def build_results():

    log("통합 결과 생성 시작")

    annual_files = sorted(
        RESULT_DIR.glob("annual_*.csv")
    )

    quarterly_files = sorted(
        RESULT_DIR.glob("quarterly_*.csv")
    )

    annual_frames = []

    for path in annual_files:

        try:

            annual_frames.append(
                pd.read_csv(path)
            )

        except Exception as error:

            log(
                f"연간 파일 읽기 실패 {path}: {error}"
            )

    quarterly_frames = []

    for path in quarterly_files:

        try:

            quarterly_frames.append(
                pd.read_csv(path)
            )

        except Exception as error:

            log(
                f"분기 파일 읽기 실패 {path}: {error}"
            )

    if annual_frames:

        annual_df = pd.concat(
            annual_frames,
            ignore_index=True
        )

        save_records(
            annual_df.to_dict("records"),
            RESULT_DIR / "latest.csv"
        )

        log(
            f"연간 통합: {len(annual_df):,}행"
        )

    if quarterly_frames:

        quarterly_df = pd.concat(
            quarterly_frames,
            ignore_index=True
        )

        save_records(
            quarterly_df.to_dict("records"),
            RESULT_DIR / "latest_quarterly.csv"
        )

        log(
            f"분기 통합: {len(quarterly_df):,}행"
        )

    log("통합 결과 생성 완료")


# ============================================================
# 17. 명령행 인터페이스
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

    return parser.parse_args()


# ============================================================
# 18. 메인 실행
# ============================================================

def main():

    args = parse_args()

    if args.build_only:

        build_results()
        return

    if not FIN_API_KEY:
        raise FatalAPIError(
            "FIN_API_KEY가 없습니다."
        )

    if not KRX_KEY:
        raise FatalAPIError(
            "KRX_API_KEY가 없습니다."
        )

    if args.end_year < 2000:
        raise ValueError(
            "연간 종료 연도가 잘못되었습니다."
        )

    log("=" * 60)
    log("Korea Stock Screener 시작")
    log("=" * 60)

    stocks = get_krx_stocks()

    # DART 기업코드 연결
    if DART_API_KEY:
        stocks = merge_dart_codes(stocks)

    # 종목 목록 최종 저장
    stocks.to_csv(
        RESULT_DIR / "krx_stocks.csv",
        index=False,
        encoding="utf-8-sig"
    )

    if args.quarterly:

        years = [
            int(x.strip())
            for x in args.quarterly_years.split(",")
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
            + clean_error(
                error,
                FIN_API_KEY
            )
        )

        sys.exit(1)
