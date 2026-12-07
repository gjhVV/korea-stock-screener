
import streamlit as st
import pandas as pd
import json
from pathlib import Path

st.set_page_config(
    page_title="국내 주식 재무 스크리너",
    page_icon="📈",
    layout="wide"
)

st.title("📈 국내 주식 재무 스크리너")
st.caption("GitHub Actions 백그라운드 검색 결과")

RESULT_DIR = Path("results")
CSV_FILE = RESULT_DIR / "latest.csv"
INFO_FILE = RESULT_DIR / "run_info.json"

st.markdown(
    "[백그라운드 검색 시작 및 진행 상황 확인하기](https://github.com/gjhVV/korea-stock-screener/actions)"
)

st.info(
    "검색은 GitHub Actions에서 실행됩니다. "
    "이 화면을 닫아도 실행 중인 검색에는 영향을 주지 않습니다."
)

if st.button("🔄 검색 결과 새로고침"):
    st.rerun()

if not CSV_FILE.exists():

    st.warning(
        "아직 검색 결과가 없습니다. "
        "GitHub Actions에서 검색을 먼저 실행해주세요."
    )

    st.stop()

try:
    df = pd.read_csv(
        CSV_FILE,
        encoding="utf-8-sig"
    )

    info = {}

    if INFO_FILE.exists():
        with open(
            INFO_FILE,
            "r",
            encoding="utf-8"
        ) as file:
            info = json.load(file)

except Exception as error:

    st.error(f"결과 파일 읽기 실패: {error}")
    st.stop()

st.subheader("검색 실행 정보")

a, b, c = st.columns(3)

a.metric(
    "검색 대상",
    f"{info.get('total_stocks', 0):,}개"
)

b.metric(
    "조건 충족",
    f"{info.get('matched_stocks', len(df)):,}개"
)

c.metric(
    "재무 레코드",
    f"{info.get('financial_records', 0):,}건"
)

st.write(
    f"검색 연도: {info.get('years', '-')}"
)

st.write(
    f"시장: {info.get('market', '-')}"
)

st.write(
    f"완료 시간: {info.get('completed_at', '-')}"
)

st.divider()

st.subheader("📊 3년 연속 성장 종목")

if df.empty:

    st.warning("검색 조건을 충족한 종목이 없습니다.")

else:

    min_growth = st.number_input(
        "최소 최근 매출 증가율 (%)",
        min_value=0.0,
        value=0.0,
        step=1.0
    )

    if "최근 매출 증가율(%)" in df.columns:

        view = df[
            df["최근 매출 증가율(%)"] >= min_growth
        ].copy()

    else:
        view = df.copy()

    if "3년 누적 매출 증가율(%)" in view.columns:

        view = view.sort_values(
            "3년 누적 매출 증가율(%)",
            ascending=False
        )

    st.metric(
        "현재 표시 종목",
        f"{len(view):,}개"
    )

    st.dataframe(
        view,
        use_container_width=True,
        hide_index=True
    )

    st.subheader("매출 증가율 TOP 20")

    if "최근 매출 증가율(%)" in view.columns:

        chart = view.head(20).set_index(
            "종목명"
        )["최근 매출 증가율(%)"]

        st.bar_chart(chart)

    st.download_button(
        "📥 검색 결과 CSV 다운로드",
        data=view.to_csv(
            index=False,
            encoding="utf-8-sig"
        ),
        file_name="국내주식_재무검색결과.csv",
        mime="text/csv"
    )

st.divider()

st.caption(
    "데이터 출처: 금융위원회 기업재무정보 및 KRX 상장종목정보. "
    "검색 결과는 투자 참고자료이며 매수 추천이 아닙니다."
)
