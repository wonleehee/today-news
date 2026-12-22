import os
import time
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
    title: str = Field(description="핵심 이슈 헤드라인 (25자 이내, 순수 명사구, 사건·사고는 반드시 실제 시·구·동 또는 법원·경찰청명 포함)")
    text: str = Field(
        description=(
            "제목(title)을 첫 문장에서 그대로 반복하지 말고, 전체 120~180자 내외의 충실한 3문장으로 작성. "
            "① 사건·이슈가 발생한 구체적 배경·원인·일시·대상·기관명, "
            "② 핵심 사실·수치·쟁점·양측 입장(원문에 적힌 수치만 사용), "
            "③ 구체적인 결정·처분·시장 및 생활 영향. "
            "너무 짧은 단어 나열식 단문 금지. 문장 끝은 깔끔하게 명사형('~기록.', '~확정.', '~전망.', '~발표.')으로 마무리하되, "
            "문장 내부는 독자가 맥락을 충분히 이해할 수 있도록 조사와 수식어를 자연스럽게 사용해 설명할 것."
        )
    )


class WeatherMarketData(BaseModel):
    weather: WeatherItem
    market: list[MarketQuote] = Field(
        description="원/달러, 코스피, 코스닥, 나스닥 4개 시장 지표 카드",
        min_length=4,
        max_length=4,
    )


class SectionNewsData(BaseModel):
    items: list[NewsItem] = Field(description="해당 섹션 핵심 뉴스 정확히 3건", min_length=3, max_length=3)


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


def fetch_google_news_rss(query: str, limit: int = 50) -> list[dict]:
    encoded = urllib.parse.quote(f"{query} when:1d")
    url = f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"
    items = []
    for attempt in range(3):
        try:
            res = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            res.raise_for_status()
            root = ET.fromstring(res.text)
            for item in root.findall("./channel/item")[:limit]:
                title = item.findtext("title") or ""
                pub_date = item.findtext("pubDate") or ""
                source = item.findtext("source") or ""
                if title:
                    items.append({"title": title, "source": source, "pubDate": pub_date})
            break
        except Exception as e:
            print(f"[RSS {attempt+1}/3 실패] {query}: {e}")
            time.sleep(2)
    return items


def call_gemini_with_fallback(client, prompt: str, schema, models_to_try: list[str]):
    last_err = None
    for model_name in models_to_try:
        try:
            print(f"  모델 시도 중: {model_name}")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=0.2,
                ),
            )
            return json.loads(response.text)
        except Exception as e:
            print(f"  [{model_name}] 실패: {e}")
            last_err = e
    raise RuntimeError(f"모든 모델 호출 실패. 마지막 오류: {last_err}")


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

    # 1. 최근 3일치 제목에서 중복 방지용 핵심 단어 추출
    past_dates = sorted([d for d in all_data.keys() if d < today_key])[-3:]
    banned_words = set()
    recent_history = []
    common_words = {
        "서울시", "경기도", "서울특별시", "한국", "정부", "발생", "수급", "선고",
        "사기", "혐의", "가격", "변화", "시장", "아파트", "주택", "단지", "동향",
        "수출", "수출입", "산업", "반도체", "경제", "사회", "정치", "외교", "화재",
    }

    for d in past_dates:
        day_obj = all_data[d]
        for cat in ["politics", "economy", "society", "incidents"]:
            for item in day_obj.get(cat, []):
                t = item.get("title", "")
                recent_history.append(f"[{d} / {cat}] {t}")
                for w in t.replace(",", " ").replace(".", " ").split():
                    if len(w) >= 2 and w not in common_words:
                        banned_words.add(w)

    # 2. 비정치 섹션(경제/사회/사건사고)에서 명백한 정치·정당 기사 및 전세사기만 제외
    pol_banned = {
        "대통령", "청와대", "여당", "야당", "국회", "국민의힘", "민주당",
        "개혁신당", "조국혁신당", "최고위원", "당원권", "공천", "탄핵", "대법원장",
        "시국선언", "모병제", "신년회견", "지지율", "청문회", "비서실장",
    }
    incidents_extra_banned = {"전세사기", "보증금 편취", "빌라왕"}

    def filter_duplicates(rss_list: list[dict]) -> list[dict]:
        return [a for a in rss_list if sum(1 for bw in banned_words if bw in a.get("title", "")) < 2]

    def filter_non_politics(rss_list: list[dict], extra_banned: set[str] | None = None) -> list[dict]:
        banned = pol_banned | (extra_banned or set())
        clean = [a for a in rss_list if not any(bw in a.get("title", "") for bw in banned)]
        if len(clean) >= 3:
            deduped = filter_duplicates(clean)
            return deduped if len(deduped) >= 3 else clean
        return rss_list[:15]

    # 3. 요일별 경제 테마 로테이션 (월·수·금·일 = A조 / 화·목·토 = B조)
    weekday = now_kst.weekday()
    if weekday in (0, 2, 4, 6):
        econ_group_name = "A조"
        econ_queries = {
            "글로벌거시": "금리 환율 관세 유가",
            "산업트렌드": "반도체 AI 바이오 조선",
            "생활물가세제": "물가 공공요금 세제 지원금",
        }
        econ_rule = "1번 글로벌 거시·통상 / 2번 산업 트렌드(개별 기업 단독 소식 제외) / 3번 생활물가·세금·지원금"
    else:
        econ_group_name = "B조"
        econ_queries = {
            "금융자본": "국채 금리 환율 금값",
            "부동산주거": "아파트 청약 분양 전월세",
            "소비고용": "소비 유통 고용 최저임금",
        }
        econ_rule = "1번 금융시장·자본 흐름 / 2번 부동산·청약·대출 / 3번 소비·유통·고용 트렌드"

    # 4. 섹션별 RSS 분리 수집 (짧고 잘 걸리는 검색어 사용)
    print("날씨·시장 지수·뉴스 RSS 수집 중...")
    weather_raw = fetch_seoul_weather()
    market_raw = fetch_market_indices()

    politics_rss = filter_duplicates(fetch_google_news_rss("한국 정치 대통령 국회 외교", limit=50))
    if len(politics_rss) < 5:
        politics_rss = fetch_google_news_rss("한국 정치 대통령 국회 외교", limit=50)

    economy_rss = {}
    for k, q in econ_queries.items():
        economy_rss[k] = filter_non_politics(fetch_google_news_rss(q, limit=50))

    society_rss = filter_non_politics(
        fetch_google_news_rss("교육 복지 의료 환경", limit=50)
    )
    incidents_rss = filter_non_politics(
        fetch_google_news_rss("화재 추돌 붕괴 산재", limit=40)
        + fetch_google_news_rss("구속 징역 선고 경찰", limit=40),
        extra_banned=incidents_extra_banned,
    )

    print(
        f"수집 건수 -> 정치:{len(politics_rss)} / "
        f"경제:{sum(len(v) for v in economy_rss.values())} / "
        f"사회:{len(society_rss)} / 사건사고:{len(incidents_rss)}"
    )
    if sum(len(v) for v in economy_rss.values()) + len(society_rss) + len(incidents_rss) < 10:
        raise RuntimeError("비정치 RSS 수집량이 비정상적으로 적습니다. 가짜 뉴스 생성을 막기 위해 중단합니다.")

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=60000),
    )
    models_to_try = ["gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
    history_text = chr(10).join(recent_history) if recent_history else "없음"

    common_style_rule = f"""
[공통 작성 규칙]
- 기준 시각: {now_kst.strftime("%Y-%m-%d %H:%M")} (KST)
- 수치·팩트 환각 금지: 제공된 헤드라인 원문에 실제로 적힌 수치·사실만 사용. 없는 숫자를 추정하거나 지어내지 말 것.
- 최근 3일 중복 회피 대상 (동일 인물·사안 금지):
{history_text}
- 문체: 너무 짧은 단문으로 자르지 말고, 전체 120~180자 내외의 3문장으로 배경과 원인을 충분히 설명할 것.
  제목(title) 내용을 첫 문장에서 그대로 반복 금지.
  문장 끝은 깔끔하게 명사구(체언 종결)로 마무리하되, 문장 내부는 조사와 수식어를 자연스럽게 사용해 육하원칙이 잘 드러나게 쓸 것.
  "조사 착수", "수사 확대", "합동 감식 진행", "귀추가 주목됨", "대립이 지속될 전망임" 같은 상투어 및 URL·출처 표기 금지.
"""

    # Step A: 날씨 + 시장 지표
    print("[1/5] 날씨 및 시장 지표 생성 중...")
    wm_prompt = f"""
아래 기상 데이터와 시장 지표 데이터를 JSON으로 변환하라.
- weather.line1: '서울  날씨요약 (오전 날씨 / 오후 날씨)' 형식
- weather.line2: '최저 O° / 최고 O° (체감 O°~O°)' 형식
- 기상 코드(WMO): 0=맑음, 1~3=구름 많음, 45~48=안개, 51~67=비, 71~77=눈, 80~82=소나기, 85~86=눈보라, 95~99=천둥·비.
- market: 반드시 [원/달러, 코스피, 코스닥, 나스닥] 순서 4개 카드.
  원/달러 value는 '1,326.58원', change는 '+3.26원 (+0.25%)' 형식.
  나머지 value는 천단위 콤마 포함 소수점 둘째자리, change는 '+0.19%' 또는 '-1.18%' 형식.

[기상 데이터]
{weather_raw}

[시장 데이터]
{market_raw}
"""
    wm_data = call_gemini_with_fallback(client, wm_prompt, WeatherMarketData, models_to_try)

    # Step B: 정치 & 외교 (3건) — politics_rss만 전달
    print("[2/5] 정치 & 외교 생성 중...")
    pol_prompt = f"""
아래 [정치 & 외교 헤드라인] 안에서만 핵심 이슈 정확히 3건을 선별해 작성하라.
{common_style_rule}

[정치 & 외교 헤드라인]
{json.dumps(politics_rss, ensure_ascii=False)}
"""
    pol_data = call_gemini_with_fallback(client, pol_prompt, SectionNewsData, models_to_try)

    # Step C: 경제 (3건) — economy_rss만 전달
    print(f"[3/5] 경제({econ_group_name}) 생성 중...")
    econ_prompt = f"""
아래 [경제 헤드라인] 안에서만 핵심 이슈 정확히 3건을 선별해 작성하라.
- 오늘 경제 테마({econ_group_name}): {econ_rule}
- 개별 기업 단독 실적·신제품·인사 소식, 정치권 공방·국방·모병제·탄핵 기사는 절대 제외.
{common_style_rule}

[경제 헤드라인]
{json.dumps(economy_rss, ensure_ascii=False)}
"""
    econ_data = call_gemini_with_fallback(client, econ_prompt, SectionNewsData, models_to_try)

    # Step D: 사회 (3건) — society_rss만 전달
    print("[4/5] 사회 생성 중...")
    soc_prompt = f"""
아래 [사회 헤드라인] 안에서만 교육·복지·노동·환경·인구·교통·디지털·의료 등 순수 사회 현안·제도 변화 정확히 3건을 선별해 작성하라.
- 정치인·정당·청와대·대통령·탄핵 기사와 화재·범죄·수사 기사는 절대 제외.
{common_style_rule}

[사회 헤드라인]
{json.dumps(society_rss, ensure_ascii=False)}
"""
    soc_data = call_gemini_with_fallback(client, soc_prompt, SectionNewsData, models_to_try)

    # Step E: 사건·사고 (3건) — incidents_rss만 전달
    print("[5/5] 사건·사고 생성 중...")
    inc_prompt = f"""
아래 [사건·사고 헤드라인] 안에서만 실제 발생한 화재·교통사고·붕괴·폭발·산재·단수·정전 또는 범죄 구속·송치·주요 법원 판결·해킹 등 실제 사건 정확히 3건을 선별해 작성하라.
- 반드시 원문에 나온 실제 행정구역명(시·구·동) 또는 관할 법원·경찰청·소방서 명칭을 명시할 것.
- 전세사기·보증금 편취, 정치·정당 징계·인사 교체론·외교·청와대·집회·단순 안전점검 홍보는 절대 제외.
{common_style_rule}

[사건·사고 헤드라인]
{json.dumps(incidents_rss, ensure_ascii=False)}
"""
    inc_data = call_gemini_with_fallback(client, inc_prompt, SectionNewsData, models_to_try)

    # 최종 결합 및 저장
    all_data[today_key] = {
        "weather": wm_data["weather"],
        "market": wm_data["market"],
        "politics": pol_data["items"],
        "economy": econ_data["items"],
        "society": soc_data["items"],
        "incidents": inc_data["items"],
    }
    sorted_data = dict(sorted(all_data.items()))

    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(sorted_data, f, ensure_ascii=False, indent=2)

    print(f"[{today_key}] data.json 업데이트 완료 ({econ_group_name}, 4섹션×3건 분리 생성)")


if __name__ == "__main__":
    main()
