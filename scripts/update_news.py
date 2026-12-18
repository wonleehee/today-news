import os
import json
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
import requests
from google import genai
from google.genai import types
from pydantic import BaseModel, Field


class WeatherItem(BaseModel):
    line1: str = Field(
        description="반드시 '서울  날씨요약 (오전 날씨 / 오후 날씨)' 형식으로 작성 (예: 서울  맑음 (오전 맑음 / 오후 구름 많음))"
    )
    line2: str = Field(
        description="반드시 '최저 O° / 최고 O° (체감 O°~O°)' 형식으로 작성 (예: 최저 2° / 최고 12° (체감 1°~11°))"
    )


class MarketQuote(BaseModel):
    label: str = Field(description="지표명 (원/달러, 코스피, 코스닥, 나스닥)")
    value: str = Field(description="현재 수치 (예: 1,326.58원, 5,073.97, 734.26, 23,308.75)")
    change: str = Field(description="등락폭 및 등락률 (예: +3.26원 (+0.25%), +0.19%, +3.73%, -1.18%)")
    direction: str = Field(description="상승이면 up, 하락이면 down, 보합이면 flat")


class NewsItem(BaseModel):
    title: str = Field(description="핵심 이슈 헤드라인 (25자 이내, 순수 명사구, 사건·사고는 반드시 실제 시·구·동 또는 도로명 포함)")
    text: str = Field(
        description=(
            "제목(title)을 첫 문장에서 그대로 반복하지 말고, "
            "① 사건·이슈의 사전 배경과 경위(일시·실제 행정구역명·대상·원인), "
            "② 핵심 수치·사실·피해·양측 입장, "
            "③ 구체적인 결정·처분·영향을 담은 3개의 짧은 단문. "
            "'~조사 착수', '~수사 확대', '~합동 감식 진행' 같은 뻔한 상투적 마무리 문장은 절대 넣지 말 것. "
            "문장 끝뿐만 아니라 문장 내부에서도 '~하면서', '~불거지며', '~높였고', '~위해' 같은 동사·형용사 활용형을 최소화하고, "
            "각 문장을 서술어 없는 압축된 명사구(체언 종결)로 끊어서 작성할 것."
        )
    )


class DailyNewsData(BaseModel):
    weather: WeatherItem
    market: list[MarketQuote] = Field(
        description="원/달러, 코스피, 코스닥, 나스닥 4개 시장 지표 카드",
        min_length=4,
        max_length=4,
    )
    politics: list[NewsItem] = Field(description="정치 & 외교 핵심 뉴스 정확히 2건", min_length=2, max_length=2)
    economy: list[NewsItem] = Field(
        description="경제 핵심 뉴스 정확히 3건 (1: 글로벌 거시경제, 2: 산업 트렌드, 3: 생활물가·가계경제)",
        min_length=3,
        max_length=3,
    )
    society: list[NewsItem] = Field(description="사회 & 사건사고 핵심 뉴스 정확히 3건", min_length=3, max_length=3)


def fetch_seoul_weather() -> str:
    url = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude=37.5665&longitude=126.9780"
        "&hourly=weather_code"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min,apparent_temperature_max,apparent_temperature_min"
        "&timezone=Asia%2FSeoul&forecast_days=1"
    )
    try:
        res = requests.get(url, timeout=15)
        res.raise_for_status()
        data = res.json()
        hourly = data.get("hourly", {})
        daily = data.get("daily", {})
        summary = {
            "daily": daily,
            "am_09_weather_code": (hourly.get("weather_code") or [None] * 24)[9],
            "pm_15_weather_code": (hourly.get("weather_code") or [None] * 24)[15],
        }
        return json.dumps(summary, ensure_ascii=False)
    except Exception as e:
        return f"날씨 API 조회 실패: {e}"


def fetch_market_indices() -> str:
    symbols = {
        "원/달러": "KRW%3DX",
        "코스피": "%5EKS11",
        "코스닥": "%5EKQ11",
        "나스닥": "%5EIXIC",
        "WTI_유가": "CL%3DF",
    }
    headers = {"User-Agent": "Mozilla/5.0"}
    results = {}
    for name, sym in symbols.items():
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d"
            res = requests.get(url, headers=headers, timeout=10)
            res.raise_for_status()
            result = res.json()["chart"]["result"][0]
            meta = result["meta"]
            closes = [c for c in result["indicators"]["quote"][0]["close"] if c is not None]
            cur = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
            prev = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose")
            if cur and prev:
                diff = cur - prev
                pct = (diff / prev) * 100
                results[name] = {
                    "price": round(cur, 2),
                    "diff": round(diff, 2),
                    "pct": round(pct, 2),
                }
        except Exception as e:
            results[name] = f"조회 실패: {e}"
    return json.dumps(results, ensure_ascii=False)


def fetch_google_news_rss(query: str, limit: int = 25) -> list[dict]:
    encoded = urllib.parse.quote(f"{query} when:1d")
    url = f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"
    items = []
    try:
        res = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        res.raise_for_status()
        root = ET.fromstring(res.text)
        for item in root.findall("./channel/item")[:limit]:
            title = item.findtext("title") or ""
            pub_date = item.findtext("pubDate") or ""
            source = item.findtext("source") or ""
            items.append({"title": title, "source": source, "pubDate": pub_date})
    except Exception as e:
        items.append({"error": str(e)})
    return items


def main():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY가 비어 있습니다. Settings > Secrets and variables > Actions를 확인하세요.")

    kst = timezone(timedelta(hours=9))
    now_kst = datetime.now(kst)
    today_key = now_kst.strftime("%Y-%m-%d")

    data_path = "data.json"
    if os.path.exists(data_path):
        with open(data_path, "r", encoding="utf-8") as f:
            all_data = json.load(f)
    else:
        all_data = {}

    # 최근 3일치 제목 + 요약 앞부분 추출 (주제·키워드 중복 원천 차단용)
    past_dates = sorted([d for d in all_data.keys() if d < today_key])[-3:]
    recent_history = []
    for d in past_dates:
        day_obj = all_data[d]
        for cat in ["politics", "economy", "society"]:
            for item in day_obj.get(cat, []):
                t = item.get("title", "")
                snippet = item.get("text", "")[:45]
                recent_history.append(f"[{d} / {cat}] {t} ({snippet}...)")

    weather_raw = fetch_seoul_weather()
    market_raw = fetch_market_indices()
    news_raw = {
        "정치_외교": fetch_google_news_rss("한국 정치 대통령 국회 외교", limit=25),
        "경제_글로벌거시": fetch_google_news_rss("미국 연준 기준금리 환율 관세 무역수지 국제유가 글로벌 경기", limit=25),
        "경제_산업트렌드": fetch_google_news_rss("반도체 AI 배터리 조선 바이오 수출 설비투자 산업통상자원부 공급망", limit=25),
        "경제_생활가계": fetch_google_news_rss("소비자물가 공공요금 아파트 청약 전월세 예금금리 세제 지원금", limit=25),
        "사회_중대사고재난": fetch_google_news_rss("화재 사망 추돌 붕괴 폭발 산재 단수 정전 대응1단계", limit=25),
        "사회_주요수사판결": fetch_google_news_rss("구속 송치 징역 선고 대법원 검찰 경찰 전세사기 해킹", limit=25),
    }

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=60000),  # 60초 여유 확보
    )

    prompt = f"""
기준 시각: {now_kst.strftime("%Y-%m-%d %H:%M")} (KST)

아래 제공된 서울 기상 데이터, 주요 시장 지표, 지난 24시간 한국 주요 언론사 뉴스 목록을 종합하여 오늘의 데일리 뉴스 JSON을 작성하라.

[엄격한 작성 규칙]
1. 구성:
   - weather: 서울 오늘 날씨 요약 (line1, line2)
   - market: 제공된 [주요 시장 지수·환율 데이터]를 바탕으로 반드시 [원/달러, 코스피, 코스닥, 나스닥] 순서의 4개 지표 카드 작성
     * 원/달러 value는 '1,326.58원', change는 '+3.26원 (+0.25%)' 형식
     * 코스피·코스닥·나스닥 value는 천단위 콤마 포함 소수점 둘째자리(예: '5,073.97'), change는 '+0.19%' 또는 '-1.18%' 형식
   - politics: 정치 & 외교 핵심 이슈 2건
   - economy: 경제 핵심 이슈 3건
   - society: 사회 & 사건사고 핵심 이슈 3건
1-1. 수치·팩트 환각 절대 금지 (최우선 준수):
   - 기사 본문(text)에 쓰는 모든 수치(유가, 금리, 환율, 수출액, 피해 규모 등)와 상승/하락 방향은 반드시 아래 [주요 시장 지수·환율 데이터] 또는 [최근 24시간 언론사별 헤드라인 데이터] 원문에 실제로 적힌 값만 사용할 것.
   - 특히 국제유가(WTI)를 언급할 때는 반드시 [주요 시장 지수·환율 데이터]의 WTI_유가 price·pct 수치를 기준으로 상승/하락 방향을 맞추고, 제공된 데이터에 없는 숫자를 과거 기억이나 추측으로 절대 지어내지 말 것.
2. 최근 3일간 주제·키워드 중복 절대 금지 (매우 중요):
   - 아래 [최근 3일간 이미 다룬 기사 목록]과 동일한 사안, 같은 정책 키워드는 제목을 바꿔서라도 절대 다시 뽑지 말 것.
   - 매일 같은 레퍼토리가 반복되지 않도록, 반드시 최근 3일간 다루지 않은 새로운 소재와 수치를 우선 선별할 것.
3. 경제(economy) 3건 구성 규칙 (3개 축에서 1건씩 선별):
   - 개별 특정 기업(삼성전자, 현대차 등)의 단독 실적·신제품·인사 소식은 절대 제외할 것.
   - 3건이 서로 다른 분야가 되도록 아래 3개 축에서 반드시 1건씩 선별할 것:
     * 1번 기사 [글로벌 거시경제 & 통상]: 미 연준(Fed)·주요국 중앙은행 통화정책, 미국·중국·유럽 경기·물가·고용 지표, 글로벌 관세·통상 갈등, 국제 유가·원자재·환율 거시 흐름 등
     * 2번 기사 [산업 트렌드 & 수출·투자]: 개별 기업이 아닌 반도체·AI·배터리·조선·방산·바이오·자동차 등 **한국 주력 산업 전반의 수출입 통계, 글로벌 공급망 재편, 대규모 설비투자 흐름, 정부의 산업 육성·규제 완화 정책** 등
     * 3번 기사 [생활물가 & 부동산·가계경제]: 농축수산물·공공요금·유류세 변동, 아파트 청약·전월세 동향, 예·적금·ISA 금리 및 세제·민생 지원금 등 구체적 날짜와 수치가 있는 생활경제 이슈
4. 사회 & 사건사고(society) 3건 선별 기준 및 구체적 지역명 규칙 (최우선 준수):
   - [선별 기준 — 중대성과 파급력 우선] 아래 3가지 유형 중 파급력이 큰 실제 사건·사고만 3건 선별할 것:
     1) 대형 화재·교통사고·붕괴·폭발·중대산업재해 또는 대규모 단수·정전·통신장애 등 인명·재산·시민 불편 피해가 큰 물리적 사고·재난
     2) 다수 피해자 사기(전세사기·투자사기 조직 총책 등), 중대 강력범죄 구속·송치, 대법원·주요 법원의 사회적 파장이 큰 판결 선고
     3) 대규모 개인정보 유출·해킹, 유해물질·리콜 등 시민 생활 안전과 직결된 중대 사건
   - [구체적 지역명 강제] 사건·사고·재난·범죄 기사는 절대 '도심', '수도권', '지방', '한 아파트', '일부 지역', '한 공사장'처럼 두루뭉술하게 뭉뚱그려 쓰지 말 것. 반드시 기사 원문에 나온 실제 행정구역명(예: 서울 강남구, 경기 화성시 동탄동, 인천 부평구, 경부고속도로 천안IC 인근 등)이나 관할 법원·수사기관 명칭을 제목과 본문에 정확히 명시할 것.
   - [사회면 절대 제외 대상]
     * 실제 지명·법원·수사기관명을 확인할 수 없는 모호한 기사
     * 단순 말단 보이스피싱 수거책 검거나 경미한 접촉사고 같은 단발성 잡사건
     * 정치·탄핵·시국선언·집회·찬반 논쟁, 정부 부처의 단순 안전 점검 홍보·예방 캠페인·정책 발표, 연예인 개인 가십
5. 정치 & 사회 카테고리 분리:
   - politics(정치 & 외교)와 society(사회 & 사건사고)의 주제가 절대 겹치지 않게 할 것.
6. 날씨(weather) 작성 규칙:
   - line1: '서울  날씨요약 (오전 날씨 / 오후 날씨)' 형식만 사용할 것 (예: 서울  맑음 (오전 맑음 / 오후 구름 많음)).
   - line2: '최저 O° / 최고 O° (체감 O°~O°)' 형식만 사용할 것 (예: 최저 2° / 최고 12° (체감 1°~11°)).
   - 기상 코드(WMO): 0=맑음, 1~3=구름 많음, 45~48=안개, 51~67=비, 71~77=눈, 80~82=소나기, 85~86=눈보라, 95~99=천둥·비.
7. 뉴스(politics/economy/society) 문체 규칙 (매우 중요 — 압축 명사구 단문):
   - 각 뉴스 항목의 text는 3개의 짧은 단문으로 작성할 것.
   - [사전 배경·맥락 필수] 독자가 제목만 보고는 알 수 없는 '사건의 발단, 범행·갈등 경위, 정책 추진 배경'을 첫 문장~둘째 문장에서 구체적 육하원칙(일시, 구체적 행정구역명, 대상, 원인, 수치)으로 짚어줄 것.
   - [제목 반복 금지] 제목(title)에 쓴 주어와 서술 내용을 본문 첫 문장에서 그대로 다시 반복하지 말 것.
   - [문장 전체 명사구화] 문장 끝('~함', '~임', '~됨', '~짐', '~림', '~다', '~요' 금지)뿐만 아니라, 문장 중간에서도 '~하면서', '~불거지며', '~높였고', '~인해', '~위해' 같은 동사·형용사 연결어미를 배제하고 명사·조사 중심의 압축된 명사구 단문으로 쓸 것.
   - [상투적 마무리 문장 절대 금지]
     * 모든 사건·사고 끝에 관성처럼 붙는 "조사 착수", "수사 확대", "합동 감식 진행", "추가 안전 점검 실시", "경위 파악 중", "후속 조치 예정" 같은 뻔한 문장은 절대 쓰지 말 것.
     * "귀추가 주목됨", "흐름이 주목됨", "신중한 접근이 요구됨", "대립이 지속될 전망임" 같은 빈껍데기 문장도 금지.
     * 세 번째 문장까지 오직 확인된 실제 사실·수치·피해 규모·처분 결과만 담백하게 적을 것.
   - URL 링크, 출처 표기, 줄바꿈(\\n) 문단 구분은 넣지 말 것.

[최근 3일간 이미 다룬 기사 목록 (동일 주제·키워드 절대 회피)]
{chr(10).join(recent_history) if recent_history else "없음"}

[서울 기상청/Open-Meteo 데이터]
{weather_raw}

[주요 시장 지수·환율 데이터]
{market_raw}

[최근 24시간 언론사별 헤드라인 데이터]
{json.dumps(news_raw, ensure_ascii=False)}
"""

    models_to_try = ["gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
    response = None
    last_err = None

    for model_name in models_to_try:
        try:
            print(f"모델 시도 중: {model_name}")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=DailyNewsData,
                    temperature=0.2,
                ),
            )
            break
        except Exception as e:
            print(f"[{model_name}] 실패: {e}")
            last_err = e

    if response is None:
        raise RuntimeError(f"모든 모델 호출 실패. 마지막 오류: {last_err}")

    parsed = json.loads(response.text)

    all_data[today_key] = parsed
    sorted_data = dict(sorted(all_data.items()))

    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(sorted_data, f, ensure_ascii=False, indent=2)

    print(f"[{today_key}] data.json 업데이트 완료")


if __name__ == "__main__":
    main()
