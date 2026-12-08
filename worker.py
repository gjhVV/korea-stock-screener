
def normalize_market(value):
    """KRX 시장 구분값 정규화."""

    if value is None:
        return None

    raw = str(value).strip()
    upper = raw.upper()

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
    }

    return market_map.get(upper)


def get_krx_stocks():

    from datetime import date, timedelta

    log("KRX 상장종목 조회 시작")

    rows = []

    for offset in range(15):

        bas_dt = (
            date.today() - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:

            candidate = fetch_krx_pages(bas_dt)

            if candidate:
                rows = candidate

                log(
                    f"KRX 기준일 {bas_dt}: "
                    f"{len(rows):,}개"
                )

                break

        except FatalAPIError:
            raise

        except Exception as error:

            log(
                "KRX 조회 실패: "
                + clean_error(error, KRX_KEY)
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
            "KRX 필드 누락: "
            + ", ".join(missing)
        )

    # 원본 시장 구분값 기록
    raw_markets = (
        df["mrktCtg"]
        .astype(str)
        .str.strip()
        .value_counts()
        .to_dict()
    )

    log(
        "KRX 원본 시장 구분: "
        + str(raw_markets)
    )

    # 종목코드 정리
    df["srtnCd"] = (
        df["srtnCd"]
        .astype(str)
        .str.replace(r"\.0$", "", regex=True)
        .str.strip()
        .str.zfill(6)
    )

    # 법인등록번호 정리
    df["crno"] = (
        df["crno"]
        .astype(str)
        .str.replace(r"\.0$", "", regex=True)
        .str.strip()
    )

    df["itmsNm"] = (
        df["itmsNm"]
        .astype(str)
        .str.strip()
    )

    # 시장명 정규화
    df["market_raw"] = (
        df["mrktCtg"]
        .astype(str)
        .str.strip()
    )

    df["mrktCtg"] = df["market_raw"].apply(
        normalize_market
    )

    # 종목 식별정보 검증
    df = df[
        df["srtnCd"].str.fullmatch(
            r"\d{6}",
            na=False
        )
    ]

    df = df[
        df["crno"].str.fullmatch(
            r"\d{13}",
            na=False
        )
    ]

    df = df[
        df["itmsNm"].ne("")
    ]

    # 중복 종목 제거
    df = df.drop_duplicates(
        subset=["srtnCd"],
        keep="last"
    )

    # 시장별 정규화 결과 기록
    normalized_counts = (
        df["mrktCtg"]
        .fillna("UNKNOWN")
        .value_counts()
        .to_dict()
    )

    log(
        "KRX 정규화 시장 구분: "
        + str(normalized_counts)
    )

    # 시장 미확인 종목은 임의로 분류하지 않음.
    # ALL 검색에서는 보존하고 UNKNOWN으로 표시.
    df["mrktCtg"] = df["mrktCtg"].fillna(
        "UNKNOWN"
    )

    df = df.reset_index(drop=True)

    if df.empty:
        raise RuntimeError(
            "유효한 KRX 종목이 없습니다. "
            "종목코드와 법인등록번호를 확인하세요."
        )

    log(
        f"KRX 유효 종목 확보: {len(df):,}개"
    )

    log(
        "최종 시장별 종목 수: "
        + str(
            df["mrktCtg"]
            .value_counts()
            .to_dict()
        )
    )

    return df
