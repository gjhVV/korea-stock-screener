
def normalize_market(value):
    """KRX 시장 구분값 정규화."""

    if value is None or pd.isna(value):
        return "UNKNOWN"

    raw = str(value).strip().upper()

    # 공백 및 구분 문자 통일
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


def get_krx_stocks():
    """
    KRX 전체 상장종목 조회 및 정규화.

    - 법인등록번호 누락 허용
    - 종목코드 6자리 통일
    - KOSPI/KOSDAQ/KONEX 구분
    - UNKNOWN 종목 보존
    - 중복 종목 기록
    - 최근 영업일 탐색
    - 수집 데이터 품질 검증
    """

    from datetime import date, timedelta

    log("KRX 상장종목 조회 시작")

    rows = []
    selected_date = None
    last_error = None

    required = [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
    ]

    # 최근 영업일 탐색
    for offset in range(15):

        bas_dt = (
            date.today() - timedelta(days=offset)
        ).strftime("%Y%m%d")

        try:

            candidate = fetch_krx_pages(bas_dt)

            if not candidate:
                log(f"KRX 데이터 없음: {bas_dt}")
                continue

            candidate_df = pd.DataFrame(candidate)

            missing = [
                col for col in required
                if col not in candidate_df.columns
            ]

            if missing:
                log(
                    f"KRX 필드 누락 ({bas_dt}): "
                    + ", ".join(missing)
                )
                continue

            # 종목코드 정규화
            codes = (
                candidate_df["srtnCd"]
                .fillna("")
                .astype(str)
                .str.strip()
                .str.replace(r"\.0$", "", regex=True)
            )

            valid_codes = codes.str.fullmatch(
                r"\d{1,6}",
                na=False
            )

            candidate_df = candidate_df[
                valid_codes
            ].copy()

            candidate_df["srtnCd"] = (
                codes[valid_codes].str.zfill(6)
            )

            if candidate_df.empty:
                log(f"KRX 유효 종목 없음: {bas_dt}")
                continue

            rows = candidate_df.to_dict(
                orient="records"
            )

            selected_date = bas_dt

            log(
                f"KRX 기준일 {bas_dt}: "
                f"{len(rows):,}개"
            )

            break

        except FatalAPIError:
            raise

        except Exception as error:

            last_error = error

            log(
                f"KRX 조회 실패 ({bas_dt}): "
                + clean_error(error, KRX_KEY)
            )

    if not rows:

        message = "KRX 상장종목 조회 실패"

        if last_error:
            message += ": " + clean_error(
                last_error,
                KRX_KEY
            )

        raise RuntimeError(message)

    df = pd.DataFrame(rows)

    # 필수 컬럼 보완
    for col in [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno"
    ]:
        if col not in df.columns:
            df[col] = ""

    # 문자열 정규화
    for col in [
        "srtnCd",
        "itmsNm",
        "mrktCtg",
        "crno"
    ]:
        df[col] = (
            df[col]
            .fillna("")
            .astype(str)
            .str.strip()
        )

    # 종목코드 정규화
    df["srtnCd"] = (
        df["srtnCd"]
        .str.replace(r"\.0$", "", regex=True)
        .str.zfill(6)
    )

    # 종목코드 검증
    df = df[
        df["srtnCd"].str.fullmatch(
            r"\d{6}",
            na=False
        )
    ].copy()

    # 종목명 정규화
    df["itmsNm"] = (
        df["itmsNm"]
        .str.replace(r"\s+", " ", regex=True)
        .str.strip()
    )

    df = df[
        df["itmsNm"].ne("")
    ].copy()

    if df.empty:
        raise RuntimeError(
            "유효한 KRX 종목이 없습니다."
        )

    # 법인등록번호 정규화
    df["crno"] = (
        df["crno"]
        .str.replace(r"\.0$", "", regex=True)
        .str.replace(r"[^0-9]", "", regex=True)
    )

    df["crno_valid"] = (
        df["crno"].str.fullmatch(
            r"\d{13}",
            na=False
        )
    )

    # 원본 시장 정보 보존
    df["market_raw"] = df["mrktCtg"]

    df["mrktCtg"] = (
        df["market_raw"].apply(normalize_market)
    )

    # 중복 레코드 기록
    duplicate_mask = df.duplicated(
        subset=["srtnCd"],
        keep=False
    )

    duplicate_df = df[
        duplicate_mask
    ].copy()

    if not duplicate_df.empty:

        duplicate_path = (
            Path("results") / "krx_duplicates.csv"
        )

        duplicate_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        duplicate_df.to_csv(
            duplicate_path,
            index=False,
            encoding="utf-8-sig"
        )

        log(
            f"KRX 중복 레코드: "
            f"{len(duplicate_df):,}건"
        )

    # 대표 레코드 우선순위
    market_priority = {
        "KOSPI": 1,
        "KOSDAQ": 2,
        "KONEX": 3,
        "UNKNOWN": 9,
    }

    df["_market_priority"] = (
        df["mrktCtg"]
        .map(market_priority)
        .fillna(9)
    )

    df["_crno_priority"] = (
        ~df["crno_valid"]
    ).astype(int)

    # 유효한 식별정보와 시장정보 우선
    df = (
        df.sort_values(
            [
                "_crno_priority",
                "_market_priority",
                "itmsNm"
            ],
            ascending=True
        )
        .drop_duplicates(
            subset=["srtnCd"],
            keep="first"
        )
        .drop(
            columns=[
                "_market_priority",
                "_crno_priority"
            ]
        )
        .reset_index(drop=True)
    )

    df["krx_bas_dt"] = selected_date

    # 최종 데이터 검증
    if df.empty:
        raise RuntimeError(
            "최종 KRX 종목 데이터가 비어 있습니다."
        )

    if df["srtnCd"].duplicated().any():
        raise RuntimeError(
            "KRX 종목코드 중복이 남아 있습니다."
        )

    if not df["srtnCd"].str.fullmatch(
        r"\d{6}",
        na=False
    ).all():
        raise RuntimeError(
            "잘못된 종목코드가 발견되었습니다."
        )

    # 시장별 통계
    market_counts = (
        df["mrktCtg"]
        .value_counts()
        .to_dict()
    )

    valid_crno_count = int(
        df["crno_valid"].sum()
    )

    unknown_count = int(
        (df["mrktCtg"] == "UNKNOWN").sum()
    )

    log(f"KRX 기준일: {selected_date}")

    log(
        f"KRX 최종 유효 종목: "
        f"{len(df):,}개"
    )

    log(
        f"법인등록번호 유효: "
        f"{valid_crno_count:,}개"
    )

    log(
        f"법인등록번호 누락: "
        f"{len(df) - valid_crno_count:,}개"
    )

    log(
        f"시장 미확인: {unknown_count:,}개"
    )

    log(
        "최종 시장별 종목 수: "
        + str(market_counts)
    )

    # 종목 목록 저장
    stock_path = (
        Path("results") / "krx_stocks.csv"
    )

    stock_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    df.to_csv(
        stock_path,
        index=False,
        encoding="utf-8-sig"
    )

    log(
        f"KRX 종목 목록 저장 완료: "
        f"{stock_path}"
    )

    return df
