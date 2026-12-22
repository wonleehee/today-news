import os
import re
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
    title: str = Field(description="핵심 이슈 헤드라인 (25자 이내, 순수 명사구, 사건·사고는 반드시 실제 시·구·동 또는 도로명 포함)")
    text: str = Field(
        description=(
            "제목(title)을 첫 문장에서 그대로 반복하지 말고, 전체 120~180자 내외의 3문장으로 작성. "
            "① 사건·이슈의 배경·원인·일시·대상·기관명, "
            "② 핵심 사실·수치·쟁점·양측 입장(원문에 적힌 수치만 사용), "
            "③ 구체적인 결정·처분·시장 및 생활 영향. "
            "절대 'OO 보도에 따르면', 'OO에 따르면', 언론사 이름을 넣지 말 것. "
            "모든 문장(첫째·둘째·셋째)의 마침표(.) 앞 글자가 절대 '다', '요', '함', '임', '됨', '짐', '림'으로 끝나지 않게 하고, "
            "반드시 순수 명사 또는 명사구(예: '~발표.', '~확정.', '~기록.', '~하락 마감.', '~우려 심화.', '~시행 예정.')로만 끝맺을 것."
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
    economy: list[NewsItem] = Field(description="오늘의 지정된 3가지 테마별 경제 핵심 뉴스 정확히 3건", min_length=3, max_length=3)
    society: list[NewsItem] = Field(description="사회 현안·제도·생활 변화 뉴스 정확히 2건 (정치·사건사고 제외)", min_length=2, max_length=2)
    incidents: list[NewsItem] = Field(description="사건·사고·범죄·판결 뉴스 정확히 2건 (정치·집회·전세사기 제외)", min_length=2, max_length=2)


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


def fetch_google_news_rss(query: str, limit: int = 35) -> list[dict]:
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


def clean_article_text(text: str) -> str:
    # "OO 보도에 따르면", "OO에 따르면" 같은 출처 인용 멘트 강제 제거
    cleaned = re.sub(r"^\s*[^,.]{1,20}\s*(보도|기사|취재|매체|언론)에\s*따르면\s*,?\s*", "", text)
    cleaned = re.sub(r"\s*[^,.]{1,20}\s*(보도|기사|취재)에\s*따르면\s*,?\s*", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def has_forbidden_ending(parsed: dict) -> list[str]:
    bad = []
    for cat in ["politics", "economy", "society", "incidents"]:
        for item in parsed.get(cat, []):
            txt = item.get("text", "")
            # 마침표 앞이 다/요/함/임/됨 으로 끝나는 문장 탐지
            if re.search(r"(다|요|함|임|됨)\.", txt):
                bad.append(f"[{cat}] {item.get('title', '')}")
    return bad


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
                snippet = item.get("text", "")[:45]
                recent_history.append(f"[{d} / {cat}] {t} ({snippet}...)")
                for w in t.replace(",", " ").replace(".", " ").split():
                    if len(w) >= 2 and w not in common_words:
                        banned_words.add(w)

    # 2. 최근 3일치 핵심 단어가 2개 이상 겹치면 코드 단계에서 강제 삭제
    def filter_duplicates(rss_list: list[dict]) -> list[dict]:
        filtered = []
        for article in rss_list:
            title = article.get("title", "")
            hit = sum(1 for bw in banned_words if bw in title)
            if hit < 2:
                filtered.append(article)
        return filtered if len(filtered) >= 5 else rss_list

    # 3. 정치·집회·전세사기 단어 차단 필터 (사건·사고 전용)
    incidents_banned = {
        "청와대", "대통령", "야당", "여당", "국회", "정당", "시국선언", "기자회견", "탄핵", "트럼프", "외신",
        "전세사기", "보증금 편취", "빌라왕",
    }

    def filter_incidents(rss_list: list[dict]) -> list[dict]:
        clean = [a for a in rss_list if not any(bw in a.get("title", "") for bw in incidents_banned)]
        return filter_duplicates(clean if len(clean) >= 5 else rss_list)

    # 4. 요일별 경제 테마 로테이션 (월·수·금·일 = A조 / 화·목·토 = B조)
    weekday = now_kst.weekday()  # 0=월, 1=화, 2=수, 3=목, 4=금, 5=토, 6=일
    if weekday in (0, 2, 4, 6):
        econ_group_name = "A조"
        econ_queries = {
            "경제_글로벌거시": "미국 연준 기준금리 환율 관세 무역수지 국제유가 글로벌 경기",
            "경제_산업트렌드": "AI 반도체 에너지 모빌리티 조선 바이오 설비투자 공급망",
            "경제_생활물가세제": "소비자물가 공공요금 유류세 세제 지원금 연말정산",
        }
        econ_rule_text = """
     * 1번 기사 [글로벌 거시경제 & 통상]: 금리·환율·관세·유가·무역 등 글로벌 거시 흐름
     * 2번 기사 [산업 트렌드]: AI·반도체·에너지·모빌리티·바이오 등 산업 전반의 투자·수급 동향 (단, 개별 기업 단독 홍보·신제품·인사 제외)
     * 3번 기사 [생활물가 & 세금·지원금]: 물가·공공요금·유류세·세제 변화·정부 민생 지원금
"""
    else:
        econ_group_name = "B조"
        econ_queries = {
            "경제_금융자본": "국채 금리 채권 외환 원자재 금값 비트코인 자본 유출입",
            "경제_부동산주거": "아파트 청약 분양 전월세 주담대 스트레스DSR 공급 대책",
            "경제_소비고용": "내수 소비 유통 소매판매 고용지표 실업률 최저임금 노동",
        }
        econ_rule_text = """
     * 1번 기사 [금융시장 & 자본 흐름]: 채권·국채금리·외환·원자재·가상자산 등 자본시장 흐름
     * 2번 기사 [부동산 & 주거·청약]: 주요 청약·분양 일정, 전월세, 주담대·대출 규제, 공급 정책
     * 3번 기사 [소비·유통·고용 트렌드]: 내수 소비·유통·고용 지표·최저임금·노동 시장 변화
"""

    weather_raw = fetch_seoul_weather()
    market_raw = fetch_market_indices()
    news_raw = {
        "정치_외교": filter_duplicates(fetch_google_news_rss("한국 정치 대통령 국회 외교", limit=35)),
        "사회_현안제도": filter_duplicates(fetch_google_news_rss("교육 복지 의료 환경 교통 디지털 AI 인구 제도 개편", limit=35)),
        "사건사고_재난": filter_incidents(fetch_google_news_rss("화재 사망 추돌 붕괴 폭발 산재 단수 정전 대응1단계", limit=35)),
        "사건사고_수사판결": filter_incidents(fetch_google_news_rss("구속 송치 징역 선고 대법원 검찰 경찰 해킹 보이스피싱 마약", limit=35)),
    }
    for k, q in econ_queries.items():
        news_raw[k] = filter_duplicates(fetch_google_news_rss(q, limit=35))

    total_articles = sum(len(v) for v in news_raw.values())
    print(f"경제 테마 그룹: {econ_group_name} / 수집된 총 뉴스 헤드라인 수(필터 후): {total_articles}")
    if total_articles < 10:
        raise RuntimeError(f"Google 뉴스 RSS 수집량이 비정상적으로 적습니다 ({total_articles}건). 가짜 뉴스 생성을 막기 위해 중단합니다.")

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=60000),
    )

    prompt = f"""
기준 시각: {now_kst.strftime("%Y-%m-%d %H:%M")} (KST) / 오늘 경제 테마: {econ_group_name}

아래 제공된 서울 기상 데이터, 주요 시장 지표, 지난 24시간 한국 주요 언론사 뉴스 목록을 종합하여 오늘의 데일리 뉴스 JSON을 작성하라.

[엄격한 작성 규칙]
1. 구성:
   - weather: 서울 오늘 날씨 요약 (line1, line2)
   - market: 제공된 [주요 시장 지수·환율 데이터]를 바탕으로 반드시 [원/달러, 코스피, 코스닥, 나스닥] 순서의 4개 지표 카드 작성
     * 원/달러 value는 '1,326.58원', change는 '+3.26원 (+0.25%)' 형식
     * 코스피·코스닥·나스닥 value는 천단위 콤마 포함 소수점 둘째자리, change는 '+0.19%' 또는 '-1.18%' 형식
   - politics: 정치 & 외교 핵심 이슈 2건
   - economy: 경제 핵심 이슈 3건
   - society: 사회 현안·제도·생활 변화 2건
   - incidents: 사건·사고·범죄·판결 2건
1-1. 수치·팩트 환각 절대 금지 (최우선 준수):
   - 본문(text)과 제목(title)에 쓰는 모든 수치(가격, 유가, 금리, 환율, 수출액, 피해 규모 등)와 상승/하락 방향은 반드시 아래 [주요 시장 지수·환율 데이터] 또는 [최근 24시간 언론사별 헤드라인 데이터] 원문에 실제로 적힌 값만 사용할 것.
   - 제공된 데이터에 없는 숫자를 과거 기억이나 추측으로 절대 지어내지 말고, 수치가 없으면 사실관계만 담백하게 적을 것.
2. 최근 3일간 인물·사안 중복 절대 금지 (최우선 준수):
   - 아래 [최근 3일간 이미 다룬 기사 목록]과 동일한 사안, 같은 인물·지역·키워드는 제목을 바꿔서라도 절대 다시 뽑지 말 것.
   - 반드시 제공된 [최근 24시간 언론사별 헤드라인 데이터] 안에 실제로 존재하는 새로운 기사만 선별할 것.
3. 경제(economy) 3건 구성 규칙 (오늘 테마: {econ_group_name}):
   - 개별 특정 기업(삼성전자, 현대차 등)의 단독 실적·신제품·인사 소식은 제외할 것.
   - "수출입 동향 변화", "공급망 재편", "생활물가 변동 추이" 같은 포괄적·추상적 총론 요약은 금지하며, 반드시 원문에 나온 구체적 사건·발표·수치 1개만 특정해 작성할 것.
   - 아래 3개 축에서 반드시 1건씩 선별할 것:{econ_rule_text}
4. 사회(society) 2건 선별 기준 및 출처 제한:
   - 반드시 제공된 데이터 중 '사회_현안제도' 목록 안에 있는 기사에서만 선별할 것.
   - 교육·복지·의료·환경·대중교통·디지털/AI·인구 등 정치 공방과 무관한 사회 현안 및 제도 변화 2건을 선별할 것.
   - 정당·대통령·국회·탄핵·시국선언·기자회견·집회, 사건·사고, 연예인 가십은 제외할 것.
5. 사건·사고(incidents) 2건 선별 기준 및 출처 제한 (매우 중요):
   - 반드시 제공된 데이터 중 '사건사고_재난'과 '사건사고_수사판결' 목록 안에 있는 기사에서만 선별할 것. ('정치_외교' 등 다른 목록의 기사 절대 사용 금지)
   - 대형 화재·교통사고·붕괴·폭발·중대산업재해, 강력범죄·해킹·보이스피싱·마약 수사 및 법원 판결 등 실제 사건 2건을 선별할 것.
   - '도심', '수도권', '지방', '한 아파트' 같은 모호한 표현 대신 반드시 기사 원문에 나온 실제 행정구역명(시·구·동·도로명)이나 관할 법원·수사기관 명칭을 명시할 것.
   - 전세사기·보증금 편취, 정당·대통령·국회·탄핵·시국선언·기자회견·집회, 해외 정치인 가십, 정부 부처의 단순 안전 점검 홍보·예방 캠페인은 절대 넣지 말 것.
6. 날씨(weather) 작성 규칙:
   - line1: '서울  날씨요약 (오전 날씨 / 오후 날씨)' 형식
   - line2: '최저 O° / 최고 O° (체감 O°~O°)' 형식
   - 기상 코드(WMO): 0=맑음, 1~3=구름 많음, 45~48=안개, 51~67=비, 71~77=눈, 80~82=소나기, 85~86=눈보라, 95~99=천둥·비.
7. 뉴스(politics/economy/society/incidents) 문체 규칙 (최우선 강제):
   - 각 뉴스 항목의 text는 전체 120~180자 내외의 3문장으로 배경과 원인을 충실히 설명할 것.
   - 제목(title)에 쓴 내용을 본문 첫 문장에서 그대로 반복하지 말 것.
   - [출처 멘트 절대 금지] "시사저널 보도에 따르면", "한국일보 보도에 따르면", "자유일보 보도에 따르면", "OO 보도에 따르면" 등 언론사명과 인용 멘트를 절대 쓰지 말 것.
   - [순수 명사구 종결 필수] 본문(text)의 첫 번째, 두 번째, 세 번째 문장 모두 마침표(.) 바로 앞 글자가 절대 '다', '요', '함', '임', '됨', '짐', '림'으로 끝나지 않게 작성할 것.
     * 나쁜 예: "당원권 2년 정지가 최종 확정됐다. 최고위원직을 상실했다. 징계 후폭풍이 이어질 전망이다."
     * 좋은 예: "당원권 2년 정지 처분 최종 확정. 최고위원직 상실과 여당 공천 제한 결과. 당내 정치 지형 변화와 추가 징계 후폭풍 우려."
   - "조사 착수", "수사 확대", "합동 감식 진행", "귀추가 주목됨", "대립이 지속될 전망임" 같은 상투어 금지.
   - URL 링크, 줄바꿈(\\n) 금지.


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
    parsed = None
    last_err = None

    for model_name in models_to_try:
        try:
            print(f"모델 시도 중: {model_name}")
            for try_idx in range(2):
                extra_msg = ""
                if try_idx == 1:
                    extra_msg = "\n\n[재요청 경고] 직전 응답에 '~다.', '~요.', '~함.', '~임.'으로 끝난 문장이 포함됨. 모든 문장의 마침표 앞을 반드시 순수 명사(예: 확정, 기록, 전망, 우려, 발표)로 바꿀 것."

                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt + extra_msg,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=DailyNewsData,
                        temperature=0.2,
                    ),
                )
                candidate = json.loads(response.text)

                # 출처 인용 멘트 강제 제거
                for cat in ["politics", "economy", "society", "incidents"]:
                    for item in candidate.get(cat, []):
                        item["text"] = clean_article_text(item.get("text", ""))

                bad_items = has_forbidden_ending(candidate)
                parsed = candidate
                if not bad_items:
                    break
                print(f"[{model_name}] 금지 어미 감지(재시도): {bad_items}")
            if parsed is not None:
                break
        except Exception as e:
            print(f"[{model_name}] 실패: {e}")
            last_err = e

    if parsed is None:
        raise RuntimeError(f"모든 모델 호출 실패. 마지막 오류: {last_err}")

    all_data[today_key] = parsed
    sorted_data = dict(sorted(all_data.items()))

    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(sorted_data, f, ensure_ascii=False, indent=2)

    print(f"[{today_key}] data.json 업데이트 완료 ({econ_group_name})")


if __name__ == "__main__":
    main()
