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


class NewsItem(BaseModel):
    title: str = Field(description="핵심 이슈 헤드라인 (25자 이내, 순수 명사구)")
    text: str = Field(
        description=(
            "제목(title)을 첫 문장에서 그대로 반복하지 말고, "
            "① 사건·이슈의 사전 배경과 경위(일시·장소·대상·원인), "
            "② 핵심 수치·사실·양측 입장, "
            "③ 현재 진행 상황이나 후속 조치를 담은 3~4개의 짧은 단문. "
            "문장 끝뿐만 아니라 문장 내부에서도 '~하면서', '~불거지며', '~높였고', '~위해' 같은 동사·형용사 활용형을 최소화하고, "
            "각 문장을 서술어 없는 압축된 명사구(체언 종결)로 끊어서 작성할 것."
        )
    )


class DailyNewsData(BaseModel):
    weather: WeatherItem
    politics: list[NewsItem] = Field(description="정치 & 외교 핵심 뉴스 정확히 2건", min_length=2, max_length=2)
    economy: list[NewsItem] = Field(
        description="경제 핵심 뉴스 정확히 3건 (1: 증시·환율·금리, 2: 대출 금리·부동산 금융 규제, 3: 생활물가·금융·세금)",
        min_length=3,
        max_length=3,
    )
    society: list[NewsItem] = Field(description="사회 & 사건사고 핵심 뉴스 정확히 2건", min_length=2, max_length=2)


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

    # 오늘 날짜를 제외한 최근 2일치 기사 제목 추출 (중복 회피용)
    past_dates = sorted([d for d in all_data.keys() if d < today_key])[-2:]
    recent_titles = []
    for d in past_dates:
        day_obj = all_data[d]
        for cat in ["politics", "economy", "society"]:
            for item in day_obj.get(cat, []):
                recent_titles.append(f"[{d}] {item.get('title', '')}")

    weather_raw = fetch_seoul_weather()
    news_raw = {
        "정치_외교": fetch_google_news_rss("한국 정치 대통령 국회 외교", limit=25),
        "경제_증시금리": fetch_google_news_rss("코스피 환율 기준금리 한은 연준", limit=20),
        "경제_대출규제": fetch_google_news_rss("주택담보대출 주담대 전세대출 금리 DSR LTV 가계부채", limit=20),
        "경제_생활세금": fetch_google_news_rss("소비자물가 공공요금 유류세 예금금리 연말정산 세액공제", limit=20),
        "사회_사건사고": fetch_google_news_rss("한국 사건 사고 화재 추돌 폭발 붕괴 산재 경찰 체포", limit=25),
    }

    client = genai.Client(api_key=api_key)

    prompt = f"""
기준 시각: {now_kst.strftime("%Y-%m-%d %H:%M")} (KST)

아래 제공된 서울 기상 데이터와 지난 24시간 한국 주요 언론사 뉴스 목록을 종합하여 오늘의 데일리 뉴스 JSON을 작성하라.

[엄격한 작성 규칙]
1. 구성:
   - weather: 서울 오늘 날씨 요약 (line1, line2)
   - politics: 정치 & 외교 핵심 이슈 2건
   - economy: 경제 핵심 이슈 3건
   - society: 사회 & 사건사고 핵심 이슈 2건
2. 최근 이틀 중복 주제 금지 (매우 중요):
   - 아래 [최근 이틀간 이미 다룬 기사 목록]과 동일한 사안·주
