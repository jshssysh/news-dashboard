import os
import base64
import gzip
import json
import time
import re
import difflib
import itertools
from collections import defaultdict
import requests
import yaml
import pandas as pd

import paths  # 저장소 안 파일 경로(paths.py)
import collect_status  # 분야별 수집 성공·실패 기록
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

NAVER_CLIENT_ID = os.environ.get("NAVER_CLIENT_ID", "").strip().replace('"', '').replace("'", "")
NAVER_CLIENT_SECRET = os.environ.get("NAVER_CLIENT_SECRET", "").strip().replace('"', '').replace("'", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip().replace('"', '').replace("'", "")

# 개발/UI 테스트용: true면 Gemini 분석을 건너뛰고 수집만 해서 저장 (빠르고 무료)
SKIP_AI_ANALYSIS = os.environ.get("SKIP_AI_ANALYSIS", "").strip().lower() == "true"
# 지난 기사 다시 받기(워크플로 입력 news_backfill_since, 예: 2026-12-03). 값이 있으면 평소 24시간 수집 대신
# 상시 모니터링 주제(config/watch_topics.csv) 검색어만 그 날짜부터 다시 찾는다(main()의 다시 받기 주석).
NEWS_BACKFILL_SINCE = os.environ.get("NEWS_BACKFILL_SINCE", "").strip()

# GitHub Actions 러너는 UTC로 동작하므로, 날짜/시각은 항상 한국시간(KST) 기준으로 명시해서 사용한다
KST = timezone(timedelta(hours=9))

from gemini_client import (  # Gemini 호출 재시도·대체 모델·사용량 집계(공용, gemini_client.py 참고)
    GEMINI_USAGE, GEMINI_ERROR_SAMPLES, GEMINI_OVERLOAD, note_gemini_error, post_gemini_with_retry,
    gemini_daily_exhausted, workers_ai_summary,
)
GEMINI_USAGE_PATH = paths.GEMINI_USAGE
GEMINI_USAGE_RETENTION_DAYS = 60
RETRY_LAST_RESULT = {"text": ""}  # 이번 실행의 실패 기사 재분석 결과(load_failed_for_retry 참고)


def save_gemini_usage(script, articles, today_str):
    """이번 실행의 호출 수를 gemini_usage.csv에 한 줄 추가한다(실패해도 수집에는 영향 없음)."""
    try:
        row = pd.DataFrame([{"실행일시": today_str, "스크립트": script, "Gemini 호출": GEMINI_USAGE["calls"],
                             "429(한도 초과)": GEMINI_USAGE["rate_limited"], "기타 오류": GEMINI_USAGE["errors"],
                             "저장 기사 수": articles, "임베딩 묶기": EMBED_LAST_RESULT["text"],
                             "오류 예시": " | ".join(f"{t} ({n}회)" for t, n in GEMINI_ERROR_SAMPLES.items()),
                             "503 대처": ", ".join(s for s in [
                                 (f"대기 {GEMINI_OVERLOAD['waited']}초, 대체 모델 성공 {GEMINI_OVERLOAD['fallback_ok']}회"
                                  f"({', '.join(GEMINI_OVERLOAD['fallbacks'] or []) or '후보 없음'})"
                                  + (f", 하루 한도 소진: {', '.join(sorted(GEMINI_OVERLOAD['daily_exhausted']))}"
                                     if GEMINI_OVERLOAD["daily_exhausted"] else "")
                                  if GEMINI_OVERLOAD["fallbacks"] is not None or GEMINI_OVERLOAD["waited"] else ""),
                                 workers_ai_summary()] if s),
                             "실패 재분석": RETRY_LAST_RESULT["text"]}])
        if os.path.exists(GEMINI_USAGE_PATH):
            row = pd.concat([pd.read_csv(GEMINI_USAGE_PATH, encoding="utf-8-sig"), row], ignore_index=True)
        cutoff = (datetime.now(KST) - timedelta(days=GEMINI_USAGE_RETENTION_DAYS)).strftime("%Y-%m-%d")
        row = row[row["실행일시"].astype(str) >= cutoff]
        row.to_csv(GEMINI_USAGE_PATH, index=False, encoding="utf-8-sig")
        print(f"[Gemini 사용량] 호출 {GEMINI_USAGE['calls']}회, 429 {GEMINI_USAGE['rate_limited']}회, "
              f"기타 오류 {GEMINI_USAGE['errors']}회, 503 대기 {GEMINI_OVERLOAD['waited']}초, "
              f"대체 모델 성공 {GEMINI_OVERLOAD['fallback_ok']}회"
              + (f", {workers_ai_summary()}" if workers_ai_summary() else ""))
    except Exception as e:
        print(f"[Gemini 사용량 기록 예외 - 건너뜀] {e}")


# 임베딩(기사 내용을 숫자 벡터로 바꾼 것) - 이슈명 단어 겹침 대신 내용 유사도로 같은 사건을
# 묶기 위한 준비. 쓸 수 있는 모델 이름이 계정·시기마다 달라서
# 실행할 때 목록을 조회해 고른다. 앞에 있을수록 우선.
EMBED_MODEL_PREFERENCE = ["gemini-embedding-2", "gemini-embedding-001", "text-embedding-004"]
EMBED_DIMENSIONS = 256   # 저장 공간을 줄이려고 줄인 차원(모델이 지원하지 않으면 무시됨)
EMBED_BATCH_SIZE = 100   # batchEmbedContents 한 번에 보내는 개수


def pick_embedding_model():
    """이 키로 쓸 수 있는 임베딩 모델 이름을 고른다. 못 찾으면 None."""
    try:
        res = requests.get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                           headers={"x-goog-api-key": GEMINI_API_KEY}, timeout=30)
        if res.status_code != 200:
            print(f"[임베딩 모델 조회 실패] HTTP {res.status_code}")
            return None
        names = [m["name"].split("/", 1)[-1] for m in res.json().get("models", [])
                 if "embedContent" in m.get("supportedGenerationMethods", [])]
    except Exception as e:
        print(f"[임베딩 모델 조회 예외] {e}")
        return None
    for pref in EMBED_MODEL_PREFERENCE:
        for name in sorted(names):
            if name.startswith(pref):
                return name
    return names[0] if names else None


EMBED_RATE_LIMIT_WAITS = [30, 60]  # 429(분당 한도)면 이만큼 기다렸다 다시 시도(초)


def embed_texts(texts, model, task_type="CLUSTERING"):
    """texts를 임베딩한다. 끝내 실패한 묶음은 None으로 채운다(호출 수는 GEMINI_USAGE에 기록)."""
    vectors = []
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
    for start in range(0, len(texts), EMBED_BATCH_SIZE):
        chunk = texts[start:start + EMBED_BATCH_SIZE]
        payload = {"requests": [
            {"model": f"models/{model}", "content": {"parts": [{"text": t}]},
             "taskType": task_type, "outputDimensionality": EMBED_DIMENSIONS}
            for t in chunk
        ]}
        got = None
        for wait in [0] + EMBED_RATE_LIMIT_WAITS:
            time.sleep(wait)
            try:
                res = post_gemini_with_retry(url, payload, timeout=60)
            except Exception as e:
                print(f"[임베딩 예외] {e}")
                break
            if res.status_code == 200:
                got = [e.get("values") for e in res.json().get("embeddings", [])]
                if len(got) != len(chunk):
                    print(f"[임베딩 개수 불일치] 요청 {len(chunk)}건, 응답 {len(got)}건")
                    got = None
                break
            print(f"[임베딩 실패] HTTP {res.status_code} {res.text[:200]}")
            if res.status_code != 429:
                break
        vectors.extend(got if got else [None] * len(chunk))
        time.sleep(1)  # 무료 등급 분당 한도 여유
    return vectors

KEYWORDS_CONFIG_PATH = paths.KEYWORDS_CONFIG

def load_keywords(path=KEYWORDS_CONFIG_PATH):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)["keywords"]

KEYWORDS = load_keywords()

PRESS_DOMAINS = {
    "yna.co.kr": "연합뉴스", "chosun.com": "조선일보", "donga.com": "동아일보",
    "joongang.co.kr": "중앙일보", "hankyung.com": "한국경제", "mk.co.kr": "매일경제",
    "sedaily.com": "서울경제", "edaily.co.kr": "이데일리", "etnews.com": "전자신문",
    "mt.co.kr": "머니투데이", "moneytoday.co.kr": "머니투데이", "heraldcorp.com": "헤럴드경제",
    "fnnews.com": "파이낸셜뉴스", "khan.co.kr": "경향신문", "hani.co.kr": "한겨레",
    "seoul.co.kr": "서울신문", "sbs.co.kr": "SBS", "kbs.co.kr": "KBS",
    "mbc.co.kr": "MBC", "ytn.co.kr": "YTN", "jtbc.co.kr": "JTBC",
    "news1.kr": "뉴스1", "newsis.com": "뉴시스", "biz.chosun.com": "조선비즈",
    "ajunews.com": "아주경제", "asiatoday.co.kr": "아시아투데이",
    "intn.co.kr": "일간NTN"
}

NAVER_PRESS_CODES = {
    "001": "연합뉴스", "002": "프레시안", "003": "국민일보", "005": "국민일보",
    "008": "머니투데이", "009": "매일경제", "011": "서울경제", "014": "파이낸셜뉴스",
    "015": "한국경제", "016": "헤럴드경제", "018": "이데일리", "020": "동아일보",
    "021": "문화일보", "022": "세계일보", "023": "조선일보", "025": "중앙일보",
    "028": "한겨레", "032": "경향신문", "052": "YTN", "055": "SBS",
    "056": "KBS", "057": "MBN", "214": "MBC", "421": "뉴스1", "403": "뉴시스"
}

# 키워드 검색으로 붙는 분야는 임시 힌트일 뿐이며, Gemini가 기사 본문 기준으로 최종 확정한다
# (사용자가 정리한 감시 분류표 기준 - config/keywords.yaml 상단 주석 참고)
CATEGORY_LIST = [
    "공정거래", "내부거래", "지배구조", "상생", "하도급", "상법",
    "시민단체", "노동", "ESG", "기타", "인사", "공정위인사",
]

# 예전 특정 기업 전용 분류(2026-11-19 삭제). 누적 CSV에 남은 이 분류 기사는 다음 수집 때 지운다.
# 그 기업 기사도 위 일반 분류에 해당하면 다른 기업 기사처럼 그 분류로 수집된다.
# "그룹동향"·"삼성/이슈"는 이 분류의 옛 이름이다.
REMOVED_CATEGORIES = {"삼성그룹", "삼성물산", "그룹동향", "삼성/이슈"}


def drop_removed_categories(df, col):
    """REMOVED_CATEGORIES로 분류된 행을 뺀다(열이 없으면 그대로)."""
    if col not in df.columns:
        return df
    return df[~df[col].isin(REMOVED_CATEGORIES)]

# "인사" 카테고리에서만 인사 발령/부고를 다루는 8개 기관. Gemini 분류 프롬프트에서 relevance_score 게이트를
# 우회시킬 대상을 명시하는 데 쓴다.
PERSONNEL_NEWS_ORGS = [
    "공정거래위원회", "국토교통부", "환경부", "고용노동부", "중소벤처기업부",
    "대한상공회의소", "한국경제인협회", "한국경영자총협회",
]

# Gemini 분석이 실패했을 때 대표이슈 자리에 들어가는 플레이스홀더.
# 실제 이슈명이 아니므로, 다음 실행에서 "기존 이슈명"으로 재사용되거나 병합 기준이
# 되면 안 된다 (한 번 배치가 실패하면 이 문구가 빈도 1위가 되어 Gemini에게 재사용
# 대상으로 제시되는 오염이 실제로 발생했다).
ISSUE_TITLE_API_ERROR = "통신 예외 발생"
# Gemini 분석이 뽑은 기사별 언급 회사(2026-11-10). 분석 결과 튜플(점수·이슈·요약·논조·분야)은 여러 곳에서
# 풀어 쓰고 있어 칸을 늘리지 않고, 제목 -> 회사 목록으로 따로 모은다. news_list.csv "언급기업" 칸에 저장.
COMPANIES_BY_TITLE = {}
COMPANY_SEP = ";"
ISSUE_TITLE_PARSE_ERROR = "파싱 오류"
ERROR_ISSUE_TITLES = {ISSUE_TITLE_API_ERROR, ISSUE_TITLE_PARSE_ERROR}

def extract_press_from_link(link):
    # 예전엔 "domain in link"(URL 문자열 안에 그 조각이 있으면 매칭)로 짰는데,
    # 이러면 한 도메인이 다른 도메인의 부분 문자열이기만 해도 잘못 걸린다.
    # 실측된 사고: "smedaily.co.kr"(SME데일리 등 무관한 매체)이 "edaily.co.kr"
    # (이데일리)을 부분 문자열로 포함해 이데일리로 잘못 표시됨. "biz.chosun.com"
    # (조선비즈)도 "chosun.com"(조선일보)을 포함해서 309건이 전부 조선일보로
    # 잘못 표시돼 있었음 - 호스트명을 정확히 뽑아 완전히 같을 때만 매칭한다.
    try:
        host = urlparse(link).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
    except Exception:
        host = ""
    if host and host in PRESS_DOMAINS:
        return PRESS_DOMAINS[host]
    if "n.news.naver.com" in link or "news.naver.com" in link:
        parts = link.split("/")
        for i, part in enumerate(parts):
            if part == "article" and i + 1 < len(parts):
                if parts[i+1] in NAVER_PRESS_CODES: return NAVER_PRESS_CODES[parts[i+1]]
    return None

def press_display_name(known_press, link):
    """언론사명을 못 찾은 경우, "미상" 대신 링크의 도메인을 보여준다."""
    if known_press:
        return known_press
    try:
        return urlparse(link).netloc.replace("www.", "") or "미상"
    except Exception:
        return "미상"

NAVER_FETCH = {"keywords": 0, "failed": 0, "items": 0}  # 이번 실행의 검색어 수·실패한 검색어 수·받은 기사 수(수집 상태 기록용)


def get_naver_news_24h(keyword, since=None):
    """since(KST datetime)를 주면 24시간 대신 그 시각 이후 기사를 찾는다(지난 기사 다시 받기).
    네이버는 검색어 하나당 최신순 1,000건까지만 주므로 그보다 많으면 오래된 쪽이 빠진다."""
    valid_items = []
    headers = {"X-Naver-Client-Id": NAVER_CLIENT_ID, "X-Naver-Client-Secret": NAVER_CLIENT_SECRET}
    time_threshold = since or (datetime.now(KST) - timedelta(hours=24))
    start = 1
    failed = False

    while start <= 1000:
        url = f"https://openapi.naver.com/v1/search/news.json?query={keyword}&display=100&start={start}&sort=date"
        try:
            res = requests.get(url, headers=headers, timeout=10)
            if res.status_code == 200:
                items = res.json().get("items", [])
                if not items: break
                stop_fetching = False
                for item in items:
                    try:
                        if parsedate_to_datetime(item.get("pubDate", "")) >= time_threshold:
                            valid_items.append(item)
                        else:
                            stop_fetching = True
                            break
                    except Exception: valid_items.append(item)
                if stop_fetching: break
                start += 100
            else:
                print(f"[네이버 검색 실패] '{keyword}' {start}번째부터: HTTP {res.status_code}")
                failed = True
                break
        except Exception as e:
            print(f"[네이버 검색 예외] '{keyword}' {start}번째부터: {type(e).__name__}")
            failed = True
            break
    NAVER_FETCH["keywords"] += 1
    NAVER_FETCH["failed"] += failed
    NAVER_FETCH["items"] += len(valid_items)
    return valid_items

# 연합뉴스 포토(PYH)는 현장 사진 한 장마다 별도 기사 ID로 올라오고 제목(캡션)을 거의
# 그대로 재사용한다 - 기사링크로만 중복을 거르므로 같은 제목이 10건씩 쌓였다(실측
# 2026-10-14: 중점조사기획단 1호 사건 사진 11건). 같은 소식은 본기사(AKR)로 들어오므로 뺀다.
EXCLUDED_LINK_PATTERN = re.compile(r"yna\.co\.kr/view/PYH")

def is_excluded_link(link):
    return bool(EXCLUDED_LINK_PATTERN.search(link or ""))

def clean_text(text):
    return text.replace("<b>", "").replace("</b>", "").replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")

def normalize_title(text):
    text = re.sub(r'\[.*?\]|\(.*?\)|\<.*?\>', '', text)
    return " ".join(re.sub(r'[^\w\s]', '', text).split())

# 완전히 같은 제목이 아니어도(같은 사건, 다른 표현) 겹치는 기사는 대표 1건만 Gemini에 보내 비용을 아낀다
TITLE_SIMILARITY_THRESHOLD = 0.55  # 완화: 비용 절감 우선 (서로 다른 사건이 묶일 위험은 소폭 증가)
# 이 크기 이상인 묶음은 대표 외에 표본 1건을 더 보내 교차 확인한다(main()의 묶음 처리 주석 참고)
CLUSTER_SECOND_SAMPLE_MIN_SIZE = 3
# Gemini에 보내는 기사 설명 길이(글자)
ANALYZE_DESCRIPTION_CHARS = 200

# Gemini 분석이 실패한 기사의 요약 칸에 "분석 에러" 대신 넣을 네이버 설명(2026-11-06).
# 네이버 설명은 기사 첫머리가 아니라 검색어 주변 발췌라 "위한 공동 대응이다. 부산불꽃축제는..."처럼
# 문장 중간에서 시작하고 조각을 "..."로 잇는다. 이어 붙인 "..."만 "…"로 정리하고 길이를 줄인다.
# 다음 실행에서 분석에 성공하면 Gemini 요약으로 바뀌므로 저장 용량은 거의 늘지 않는다
# (모든 기사에 설명 칸을 따로 두면 news_list.csv가 약 41MB → 73MB로 커져 GitHub 50MB 경고를 넘는다).
FALLBACK_SUMMARY_CHARS = 160
FAILED_SUMMARY_PLACEHOLDERS = {"분석 에러", "데이터 구조 불일치"}


def naver_description_summary(desc, title):
    text = " ".join(str(desc or "").split())
    text = re.sub(r"\s*(?:\.{3,}|…)\s*", " … ", text).strip()
    cut_end = text.endswith("…")   # 원문이 중간에 끊긴 것이면 끝의 "…"는 남긴다
    text = text.strip(" …")
    # 앞의 짧은 문장 조각을 떼는 것도 시험했지만(탈락 기사 22,539건 중 13%가 해당), 떼어진 부분이
    # "관련 서비스 평가에서 5년 연속 최고상을 받았다."처럼 온전한 핵심 문장인 경우가 많아 그대로 둔다.
    if len(text) > FALLBACK_SUMMARY_CHARS:
        text, cut_end = text[:FALLBACK_SUMMARY_CHARS].rstrip(), True
    if text and cut_end:
        text += "…"
    return text or title

def cluster_similar_titles(norm_titles_by_category, threshold=TITLE_SIMILARITY_THRESHOLD):
    """분야별로, 제목이 비슷한 기사들을 그룹으로 묶는다. (다른 분야끼리는 비교하지 않음)
    반환값: {원본 norm_t: 그룹 대표 norm_t}"""
    mapping = {}
    for norm_titles in norm_titles_by_category.values():
        leaders = []
        for nt in norm_titles:
            # SequenceMatcher는 seq2 정보를 캐싱하므로 nt를 seq2에 고정하고 leader만 바꿔가며 비교.
            # ratio()는 비싸므로 real_quick_ratio → quick_ratio 로 싸게 걸러낸 뒤에만 호출한다.
            sm = difflib.SequenceMatcher()
            sm.set_seq2(nt)
            leader = None
            for l in leaders:
                sm.set_seq1(l)
                if sm.real_quick_ratio() >= threshold and sm.quick_ratio() >= threshold and sm.ratio() >= threshold:
                    leader = l
                    break
            if leader is None:
                leaders.append(nt)
                leader = nt
            mapping[nt] = leader
    return mapping

PERSONNEL_PATH = paths.PERSONNEL

def extract_personnel_appointments(candidates):
    """'공정위인사' 카테고리로 잡힌 기사에서 (부서, 직책, 담당자, 발령일)을 추출한다.
    실제 과장급 이상 인사 발령 기사가 아니면 결과에서 제외된다."""
    if not GEMINI_API_KEY or not candidates:
        return []
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    input_data = [{"idx": i, "title": c["title"], "description": c["description"]} for i, c in enumerate(candidates)]
    prompt = f"""당신은 공정거래위원회 인사 발령 기사를 정리하는 담당자입니다.
입력 기사 목록: {json.dumps(input_data, ensure_ascii=False)}

각 기사에 대해, 공정거래위원회(본부 및 서울/부산/광주/대구/대전사무소 등 소속기관 포함) 소속
"과장급 이상"(과장, 팀장, 심의관, 국장, 처장, 사무소장, 관리관, 대변인, 사무처장, 위원장, 부위원장 등)
공무원의 인사 발령(임명·승진·전보)을 구체적인 이름과 함께 다루는 기사인지 판단하세요.

해당되면 다음 필드로 응답:
- is_appointment: true
- dept: 소속 부서명 (기사 원문 표현 그대로, 예: "사무처", "조사처", "서울사무소")
- role: 직책명 (예: "카르텔조사국장")
- name: 담당자 실명
- start_date: 발령일(YYYY-MM-DD), 기사에 날짜가 없으면 null

해당 안 되면(단순 동정 기사, 과장급 미만, 공정위 소속 아님, 이름이 불명확한 경우 등):
- is_appointment: false (다른 필드는 생략)

응답은 입력 기사 개수만큼, 각 항목에 idx를 포함해 아래 형식의 JSON 배열로만 출력하세요:
[
  {{"idx": 0, "is_appointment": true, "dept": "...", "role": "...", "name": "...", "start_date": "2026-08-20"}},
  {{"idx": 1, "is_appointment": false}}
]
"""
    # 하루 몇 건 안 되는 기사만 처리하는 호출이라 thinkingLevel을 low로 둬도 비용 부담이 적다
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"response_mime_type": "application/json", "thinkingConfig": {"thinkingLevel": "low"}}}
    try:
        res = post_gemini_with_retry(url, payload)
        if res.status_code == 200:
            res_json = res.json()
            log_gemini_usage(res_json, "공정위인사감지")
            raw_text = res_json['candidates'][0]['content']['parts'][0]['text'].strip()
            if raw_text.startswith("```json"): raw_text = raw_text[7:]
            if raw_text.startswith("```"): raw_text = raw_text[3:]
            if raw_text.endswith("```"): raw_text = raw_text[:-3]
            parsed_list = json.loads(raw_text.strip())
            results = []
            for item in parsed_list:
                if not isinstance(item, dict) or not item.get("is_appointment"):
                    continue
                i = item.get("idx")
                if i is None or not (0 <= i < len(candidates)):
                    continue
                dept = (item.get("dept") or "").strip()
                role = (item.get("role") or "").strip()
                name = (item.get("name") or "").strip()
                if not (dept and role and name):
                    continue
                results.append({
                    "dept": dept, "role": role, "name": name,
                    "start_date": item.get("start_date") or "",
                    "link": candidates[i]["link"],
                })
            return results
        else:
            print(f"[공정위 인사감지 오류] status={res.status_code} body={res.text[:300]}")
    except Exception as e:
        print(f"[공정위 인사감지 예외] {e}")
    return []

def update_personnel_csv(detected):
    """감지된 인사 발령을 config/personnel.csv에 추가한다.
    이미 같은 (부서, 직책, 담당자) 조합이 있으면 건너뛴다 - 사람이 검토 후
    확인상태를 "확인됨"으로 바꾸고 필요하면 이전 재임자의 종료일도 채워야 한다."""
    if not detected:
        return
    try:
        with open(PERSONNEL_PATH, "r", encoding="utf-8") as f:
            original_lines = f.readlines()
        df = pd.read_csv(PERSONNEL_PATH, comment="#")
    except Exception as e:
        print(f"[personnel.csv 로드 실패] {e}")
        return

    existing = set(zip(df["부서"], df["직책"], df["담당자"]))
    new_rows = []
    for d in detected:
        key = (d["dept"], d["role"], d["name"])
        if key in existing:
            continue
        new_rows.append({
            "부서": d["dept"], "직책": d["role"], "담당자": d["name"],
            "시작일": d["start_date"], "종료일": "",
            "출처링크": d["link"], "확인상태": "자동감지",
        })
        existing.add(key)

    if not new_rows:
        return

    updated = pd.concat([df, pd.DataFrame(new_rows)], ignore_index=True)
    comment_lines = [line for line in original_lines if line.startswith("#")]
    with open(PERSONNEL_PATH, "w", encoding="utf-8", newline="") as f:
        f.writelines(comment_lines)
        updated.to_csv(f, index=False)
    print(f"[공정위 인사 자동 감지] {len(new_rows)}건 personnel.csv에 추가 (확인상태=자동감지, 검토 필요)")

def log_gemini_usage(res_json, label):
    """비용 확인용: 호출마다 입력/출력/thinking 토큰 수를 GitHub Actions 로그에 남긴다."""
    usage = res_json.get("usageMetadata", {})
    prompt_t = usage.get("promptTokenCount", 0)
    output_t = usage.get("candidatesTokenCount", 0)
    thoughts_t = usage.get("thoughtsTokenCount", 0)
    total_t = usage.get("totalTokenCount", 0)
    print(f"[Gemini 토큰 사용량:{label}] 입력={prompt_t} 출력={output_t} thinking={thoughts_t} 합계={total_t}")

# 관련도 채점 기준(analyze_batch_with_gemini 지시문의 2번 항목). 평가(eval/run_eval.py)에서
# 다른 기준으로 바꿔 끼워 같은 기사로 비교할 수 있게 상수로 뺐다.
# 2026-11-17 개정: 정답 데이터 389건 평가에서 정답 일치율 77% → 84%(잡음 75→47건, 놓침 15→14건,
# eval/results/latest.md 11/17 15:22). Gemini가 자주 잘못 높게 매기던 유형을 예시로 더하고,
# 사용자가 보려던 지배구조·기업 구조 변화를 6~7점에 넣었다(경위는 eval/scoring_variants.py 주석).
SCORING_RULES = """2. relevance_score: 공정거래·기업지배구조 감시 담당자가 꼭 봐야 하는 기사인지 1~10점 평가.
   대기업이나 '상생'·'ESG'·'지배구조' 같은 단어가 등장한다는 것만으로 높게 주지 말고,
   기사의 주제 자체가 아래 중 무엇인지로 판단할 것. 화면에는 6점 이상만 나온다.
   - 8~10점: 공정위 제재·심의·현장조사·기업결합 심사, 담합·부당지원·일감몰아주기·
     표시광고 위반, 대기업집단의 승계·지분 이동·이사회 개편, 공정거래·상법 관련 입법과
     그 쟁점, 정무위 국감에서 나온 공정위 관련 질타
   - 6~7점: 상생·하도급·가맹·납품대금 제도, 대기업·플랫폼이 협력사·중소기업·소상공인에게
     교육·기술·스마트공장·디지털 전환·자금을 실제로 지원하는 사업(업무협약 형식이어도
     지원 내용이 구체적이면 해당), 동반성장위원회의 동반성장지수 전체 평가 결과 발표(개별
     기업의 등급 획득 홍보는 아래 5점), 대기업의 사업부 매각·
     인수·통합과 민영화, 회생·구조조정 중인 대형 유통사의 납품·거래 정상화, 금융회사
     지배구조·내부통제·임원추천, 시민단체·행동주의펀드의 지배구조 요구, 오너 일가 승계,
     파업·정년·원청 사용자성 같은 노동 현안, 그리고 아래 지배구조·기업 구조 변화:
       · 대기업·금융그룹의 지주사·해외법인 설립과 재편, 인적분할·합병 같은 사업구조 재편
       · 오너 일가·2세의 경영 참여와 지분, 자진 상장폐지·공개매수에서 오너 일가 이익 논란
       · 경영권 인수·최대주주 변경과 그 자금 구조(인수용 CB·주식 담보 대출 등)
       · 정무위 국감에서 대기업·플랫폼의 책임을 따진 질의(개인정보 유출 등)
       · 중대재해처벌법 처벌·처벌 사업장 공표
       · 산재·직업병: 건설사(시공사)·대기업과 그 협력사 사업장의 사망사고·중대재해, 산재·직업병(백혈병 등)
         인정과 은폐 논란, 노동부 특별감독·작업중지·영업정지, 중대재해 수사·기소·판결. 대형 건설사이거나
         같은 회사에서 사고가 잇따르거나 영업정지까지 간 경우는 7점. 이런 기사의 category는 "노동"
       · 회생 중인 대형 유통사, 항공사 통합처럼 이미 진행 중인 큰 사건의 경영·영업 후속
       · 여러 소식을 묶은 브리핑 기사 안에 위 6점 이상에 해당하는 소식이 들어 있는 경우
   - 5점 이하(화면에 안 나옴): 전시회·박람회·포럼·세미나·행사 참가/개최 홍보,
     신제품·서비스·제휴카드 출시, 수주·실적·주가 전망, CSR·봉사·기부·캠페인·수상·인증
     홍보, 지원 내용 없이 협약 체결만 알리는 업무협약(MOU) 홍보, 공공기관·지자체 홍보,
     공공기관·정책금융기관(신보 등)의 손실·통합, 공정위와 무관한 기관의 국감
     (식약처·국세청·복지부·코레일·국민연금 등), 정무위 국감이라도 공정위가 아닌 금융·보험
     질의(보험 GA 등), 금융권 내부고발·포상 제도, 인물 소개·CEO 선임 일정·일정 안내,
     계열사 자금조달(유상증자 등), 중소기업의 사업 인수·재편, 일반 칼럼·업계 동향,
     산재 통계·제도 해설·보험료 신고 안내, 시공사·회사 이름이 없는 지역 사고 단신,
     정부·발주기관의 건설현장 안전관리 평가 결과 발표(기관·회사 등급 나열),
     지자체·공기업의 동절기 공사중지·현장 안전점검 안내, 안전 솔루션·장비 제품 홍보
   아래는 자주 잘못 높게 매기는 유형이다. 이런 기사는 단어가 겹쳐도 2~4점으로 줄 것.
     · 공공기관·공기업의 노사 무분규·인증, 지방의회·지자체·시민단체의 지역 현안(축제 예산,
       개발 반대, 행정통합, 의원 윤리 문제) → 2~3점
     · 프랜차이즈·유통사의 라이브커머스 협업, 오픈마켓 셀러 컨퍼런스·쿠폰 정책, 지역화폐·
       상품권 복권 이벤트, 관광공사의 상권 성과 홍보 → 3~4점
     · 대기업의 해외 공장 준공·투자, 실적 반등 예고·목표가, 신사업·AI 전략 소개 → 2~3점
     · 노동법·인사관리 해설 칼럼, 사내 징계·교섭 절차 설명 → 3점
     · 준법경영·ISO 인증 취득, 브랜드평판 순위 → 3~4점
     · 기업이 스스로 알리는 공정거래 자율준수(CP) 선포식·임직원 준법교육·공정거래법 교육·CP 전용
       페이지 개설 → 3~4점. 단 공정위의 CP 등급평가 결과·제도 개편, CP 실효성을 따진 분석
       (예: "담합 제재 기업이 준법 인증 더 많아")은 6점 이상
     · 개별 기업이 동반성장지수 등급·우수기업 선정을 알리는 기사, 협력사 감사패·동반성장데이 같은
       자체 행사 → 5점(저장은 하되 화면에는 안 나오게). 등급이 떨어지거나 미흡 판정을 받은
       기업처럼 문제가 된 경우는 6점
     · 소비자중심경영(CCM)·부패방지 인증, PR·IR·윤리경영 대상 수상, ESG 등급 획득 홍보 → 3점
     · 공정위와 무관한 기관(국세청·식약처 등)의 광고·표시 기준 → 3점
   기사 일부에 상생·동반성장 같은 말이 섞여 있어도 주제가 위 5점 이하 유형이면 5점 이하로
   줄 것(예: "삼성전자, 반도체대전서 HBM4E 공개…상생협력 비전"은 기술 전시 홍보라 4점,
   "롯데멤버스, 외국인 관광객 대상 '상생 영수증' 행사"는 마케팅 행사라 4점).
   6점과 5점 사이에서 애매하면, 기사 주제가 공정거래·지배구조·상생과 직접 관련되면 6점,
   위 5점 이하 유형에 가까우면 5점으로 줄 것. 4점 이하는 저장조차 되지 않으므로, 관련
   가능성이 조금이라도 있는 기사는 4점 이하가 아니라 5점으로 줄 것.
"""


def analyze_batch_with_gemini(batch_items):
    """기사 배치를 Gemini에 보내 (idx, 관련도, 대표이슈명, 요약, 논조, 분야)를 한 번에 판정받는다."""
    if not GEMINI_API_KEY:
        return [(item["idx"], 0, "API 키 오류", "분석 에러", "판단 실패", None) for item in batch_items]

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    input_data = [{"idx": item["idx"], "title": item["title"], "description": item["description"], "original_category": item["category"]} for item in batch_items]

    # '기자의 서술 태도'가 아닌 '기업 호재/악재' 기준으로 논조를 강제 평가하도록 지시
    prompt = f"""당신은 기업 지배구조 및 공정거래위원회 정책 전문 애널리스트입니다.
입력 기사 목록: {json.dumps(input_data, ensure_ascii=False)}

분석 지침:
1. idx: 번호 유지
{SCORING_RULES}3. group_title: (relevance_score 5점 이상일 때만) 표준 대표 이슈명 (10자 이내 명사형).
   반드시 그 기사의 실제 당사자인 구체적 기업/기관/인물명이 들어가야 함 - "설탕 담합"처럼
   제품/업종명만 넣지 말 것(예: 삼양사가 당사자면 "설탕 담합"이 아니라 "삼양사 담합"류로 지을 것).
   같은 사건을 다루는 다른 기사와 표현이 갈리면 나중에 병합이 안 되므로, 이름 형식은 항상
   "당사자명 + 사건" 순서로 통일할 것.
   단, 기사가 특정 기업 하나의 개별 사건이 아니라 국정감사·보도자료 등에서 나온 여러
   기업의 집계·통계·현황을 다루는 것이면(예: "대기업 5년간 제재 763건" 같은 전체 현황
   기사), 언급 비중이 가장 큰 기업 하나를 당사자로 뽑아 쓰지 말고 "발표 주체(의원명·
   기관명 등) + 사건" 형식으로 지을 것(예: "박성훈의원 대기업제재") - 실제로는 특정
   기업 하나의 사건이 아닌데 이름만 봐서는 그 기업 얘기처럼 보이는 걸 막기 위함.
4. summary: (relevance_score 5점 이상일 때만) 1문장 핵심 요약.
   description은 기사 본문 전체가 아니라 검색어 근처를 잘라 온 발췌문이라, 기사의 곁가지
   내용만 담겨 있을 수 있다. 요약은 반드시 title이 말하는 핵심 사건(누가 무엇을 했는지)을
   중심으로 쓰고, description은 그 사건을 보충하는 데만 쓸 것. (예: 제목이 "세무사들, 회계사법
   철회 촉구 1인 시위"인데 발췌문이 "공정위도 반대해 왔다"는 문장이면, 요약은 "세무사 단체가
   회계사법 개정안 철회를 촉구하며 1인 시위에 나섬"이어야 하고 공정위 반대가 주가 되면 안 됨)
   문장 종결은 "~합니다/~했습니다" 같은 정중체 대신 "~함/~했음/~임"처럼 간결한
   개조식으로 끝낼 것. 예(좋음): "리니언시 적용 두고 형평성 논란 제기됨".
   예(나쁨): "리니언시 적용을 두고 형평성 논란이 제기되고 있습니다".
5. sentiment: (relevance_score 5점 이상일 때만) '기자의 서술 태도'가 아닌 '해당 사건이 기업에 미치는 사업적/재무적 영향(호재/악재)'을 기준으로 판별할 것.
   - 긍정: 신사업, M&A, 조직 신설, 실적 개선, 투자 등 호재
   - 부정: 공정위 제재, 과징금, 법적 분쟁, 갑질 논란, 하도급 위반 등 악재
   - 중립: 단순 시황, 영향 미미한 인사 동정
   반드시 긍정, 중립, 부정 중 하나로만 출력.
6. category: relevance_score와 무관하게 모든 기사에 대해 판정. 아래 후보 중 기사 내용에 가장 적합한 것 정확히 하나만 선택.
   후보: {", ".join(CATEGORY_LIST)}
   original_category는 검색 키워드로 임시 배정된 힌트일 뿐이므로, 실제 기사 내용과 맞지 않으면 반드시 올바른 값으로 교정할 것.
   "인사"는 다음 8개 기관({", ".join(PERSONNEL_NEWS_ORGS)})의 임원급 이상 인사 발령 또는
   부고(별세) 안내 기사에만 쓸 것. 아래는 인사가 아니다(2026-12-04, 인사 탭에 이런 기사가 계속 섞였다):
   - '인사말'·'인사혁신처'·'균형인사'·'국내외 인사 참석'처럼 "인사"라는 단어만 든 기사
   - 금융회사(은행장·카드 대표·지주 회장 후보 추천 등)와 일반 기업의 CEO·임원 선임·연임은 지배구조로
     분류하고 2~5번 규칙대로 채점할 것(임원추천은 6~7점 대상)
   - 오너 일가의 경영 참여·승계, 회장의 갑질·논란 기사도 지배구조
   - 위 8개 기관 밖의 기관·단체·기업 인사 동정은 인사가 아니라 내용에 맞는 분야(없으면 기타)
7. category가 "인사"로 판정된 기사는 위 2~5번 규칙 대신 다음을 그대로 따를 것(인사 동정은
   업황과 무관해 위 규칙으로 평가할 대상이 아님):
   - relevance_score: 항상 5 (대시보드에 노출은 되지만, 각종 "중요도순" 정렬·"오늘 주요
     내용" 하이라이트에서는 일반 이슈 기사보다 낮게 밀리도록 일부러 낮게 고정하는 값임 -
     8 등 높은 값을 쓰지 말 것)
   - sentiment: 항상 "중립"
   - group_title: 인물명을 반드시 포함해 "{{인물명}} 인사" 또는 "{{인물명}} 부고" 형식
   - summary: 인사 발령이면 소속·직책 변경 내용을, 부고면 고인과의 관계(본인/부친상/모친상 등)를
     1문장으로 정리

8. companies: (relevance_score 5점 이상일 때만) 기사에 당사자로 나오는 회사·그룹·기업 단체 이름 목록
   (최대 5개, 기사에 많이 나오는 순). 정식 이름에 가까운 흔한 표기로 쓸 것(예: "배민"이 아니라
   "배달의민족", "한화M&S"는 그대로). 공정위·금융위·국회·법원 같은 정부·공공 기관과 언론사는 넣지
   말 것. 회사가 없으면 빈 배열.

주의: relevance_score가 4점 이하인 기사는 group_title, summary, sentiment, companies 생성 제외 (category는 항상 생성).
"""
    # thinkingBudget=0: 단순 분류/추출 작업이라 긴 추론이 불필요한데, 기본값(동적 사고)으로 두면
    # 눈에 안 보이는 "thinking" 토큰이 출력 토큰 요금(입력의 8배 이상)으로 과금되어 비용이 커진다
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"response_mime_type": "application/json", "thinkingConfig": {"thinkingLevel": "low"}}}

    try:
        res = post_gemini_with_retry(url, payload)
        if res.status_code == 200:
            res_json = res.json()
            log_gemini_usage(res_json, "batch분석")
            raw_text = res_json['candidates'][0]['content']['parts'][0]['text'].strip()
            if raw_text.startswith("```json"): raw_text = raw_text[7:]
            if raw_text.startswith("```"): raw_text = raw_text[3:]
            if raw_text.endswith("```"): raw_text = raw_text[:-3]

            parsed_list = json.loads(raw_text.strip())
            result_map = {}
            for r in parsed_list:
                if not isinstance(r, dict):
                    # 배열 항목이 간혹 객체 대신 문자열 등으로 오는 이상치가 있음 - 이 항목 하나만
                    # 건너뛰고, 배치 나머지 19건의 정상 결과까지 통째로 날아가는 걸 방지한다.
                    print(f"[Gemini 응답 이상치] 배열 항목이 객체가 아님: {r!r}")
                    continue
                r_idx = r.get("idx")
                score = r.get("relevance_score") or 0
                # 관련도가 낮은 기사는 group_title/summary를 아예 생략하는 대신 JSON null로 주는 경우가 있어,
                # get()의 기본값이 안 먹힌다 (키는 있고 값이 None). "or" 로 한 번 더 방어해서
                # 기사 1건의 null 값 때문에 배치 20건 전체가 예외로 날아가는 걸 방지한다.
                g_title = normalize_title(r.get("group_title") or "")
                summary = r.get("summary") or ""

                sentiment = r.get("sentiment")
                if sentiment not in ["긍정", "중립", "부정"]:
                    # score>=5인데 sentiment가 없으면 진짜 이상치(기술적 문제) → "판단 실패"로 표시해 노출
                    # score<5는 프롬프트 지침상 정상적으로 sentiment를 생성하지 않은 것 → None으로 구분해 필터링 대상으로 남김
                    sentiment = "판단 실패" if score >= 5 else None

                category = r.get("category")
                if category not in CATEGORY_LIST:
                    category = None

                result_map[r_idx] = (score, g_title, summary, sentiment, category)
                companies = r.get("companies")
                if isinstance(companies, list):
                    names = list(dict.fromkeys(str(c).strip() for c in companies if str(c).strip()))[:5]
                    item = next((b for b in batch_items if b["idx"] == r_idx), None)
                    if item is not None and names:
                        COMPANIES_BY_TITLE[item["title"]] = names

            return [(item["idx"], *result_map.get(item["idx"], (0, ISSUE_TITLE_PARSE_ERROR, "데이터 구조 불일치", "판단 실패", None))) for item in batch_items]
        else:
            print(f"[Gemini API 오류] status={res.status_code} body={res.text[:300]}")
    except Exception as e:
        print(f"[Gemini API 예외] {e}")
        if not isinstance(e, requests.exceptions.RequestException):  # 통신 예외는 post_gemini_with_retry가 이미 적음
            note_gemini_error(f"응답 처리 예외 {type(e).__name__} {e}")
    return [(item["idx"], 0, ISSUE_TITLE_API_ERROR, "분석 에러", "판단 실패", None) for item in batch_items]

def load_analyzed_links(file_name=paths.NEWS_LIST):
    """이미 정상적으로 분석이 끝난 기사링크 집합을 돌려준다.
    네이버는 매 실행마다 '최근 24시간'을 통째로 주기 때문에, 하루에 여러 번 돌리면
    같은 기사를 반복해서 Gemini에 보내게 된다. 이 목록에 있는 기사는 건너뛴다.

    단, 아래는 일부러 제외해서 '다시 시도'되게 한다:
      - 논조 "판단 실패": Gemini 호출이 실패했던 기사
      - 논조 "미분석":    skip_ai 개발 모드가 남긴 더미
      - 대표이슈가 오류 플레이스홀더인 기사
    """
    if not os.path.exists(file_name):
        return set()
    try:
        df = pd.read_csv(file_name, usecols=["기사링크", "논조", "대표이슈"])
        ok = df[
            df["논조"].notna()
            & ~df["논조"].isin(["판단 실패", "미분석"])
            # 대표이슈가 비어 있거나 오류 플레이스홀더면 분석이 온전하지 않은 것이다.
            # (분석은 멀쩡한데 대표이슈만 "통신 예외 발생"으로 오염된 행이 실제로 있었다)
            & df["대표이슈"].notna()
            & ~df["대표이슈"].isin(ERROR_ISSUE_TITLES)
        ]
        links = set(ok["기사링크"].dropna().astype(str))
    except Exception as e:
        print(f"[기분석 링크 로드 예외 - 이번엔 전체 분석] {e}")
        return set()
    # 관련도가 낮아 저장하지 않은 기사도 이미 분석한 기사다. 예전엔 이 기록이 없어서 같은
    # 기사가 네이버 24시간 창에 남아 있는 동안 실행마다(하루 최대 3번) 다시 분석됐다.
    if os.path.exists(REJECTED_NEWS_PATH):
        try:
            links |= set(pd.read_csv(REJECTED_NEWS_PATH, usecols=["기사링크"], encoding="utf-8-sig")["기사링크"].dropna().astype(str))
        except Exception as e:
            print(f"[탈락 기사 기록 로드 예외 - 탈락 기사도 다시 분석] {e}")
    return links


# 분석 실패 기사 다시 분석(2026-11-17). 실패한 기사는 네이버 검색(최근 24시간)에 다시 걸려야만
# 재분석됐다. 11/16 18:01 Gemini 503 장애로 1,282건이 실패했는데 다음 실행에 다시 걸린 건 660건뿐이라
# 622건은 그대로 '판단 실패'(화면에서 숨김)로 남았다. 최근 며칠 실패 기사 중 이번 수집에 다시
# 걸리지 않은 것을 저장된 제목·설명으로 새 기사 뒤에 붙여 함께 분석한다. 새 기사를 먼저 분석하므로
# 한도가 모자라면 재분석 몫부터 밀린다(analyze_norm_titles의 하루 한도 확인).
RETRY_FAILED_DAYS = 3      # 이 기간에 수집된 실패 기사만(화면 '최근' 범위)
RETRY_FAILED_MAX = 300     # 한 실행에 다시 보내는 상한(유사 제목 묶기 뒤 Gemini 호출은 대략 이 수의 1/20~1/40)


def load_failed_for_retry(skip_links, max_items=RETRY_FAILED_MAX, file_name=paths.NEWS_LIST, only_links=None):
    """다시 분석할 실패 기사를 main()의 기사 dict 모양으로 돌려준다(최근 수집분부터).
    수집일자·언론사는 처음 저장된 값을 그대로 쓴다 - 재분석돼도 원래 수집한 날 기사로 남는다.
    only_links를 주면 기간·상한 없이 그 기사들만 돌려준다(수동 판정 반영용)."""
    if not os.path.exists(file_name):
        return []
    try:
        df = pd.read_csv(file_name, encoding="utf-8-sig", dtype=str)
        df = df[(df["논조"] == "판단 실패") & df["기사링크"].notna() & ~df["기사링크"].isin(skip_links)]
        if only_links is not None:
            df = df[df["기사링크"].isin(only_links)]
        else:
            cutoff = (datetime.now(KST) - timedelta(days=RETRY_FAILED_DAYS)).strftime("%Y-%m-%d")
            df = df[df["수집일자"].fillna("") >= cutoff].sort_values("수집일자", ascending=False).head(max_items)
        desc = {}
        if os.path.exists(NEWS_DESCRIPTIONS_PATH):
            d = pd.read_csv(NEWS_DESCRIPTIONS_PATH, encoding="utf-8-sig", dtype=str)
            desc = dict(zip(d["기사링크"], d["설명"].fillna("")))
    except Exception as e:
        print(f"[실패 기사 재분석 - 목록 읽기 예외, 이번엔 건너뜀] {e}")
        return []
    items = []
    for _, r in df.iterrows():
        title = str(r["제목"] or "")
        if not title:
            continue
        summary = r["AI요약"] if isinstance(r["AI요약"], str) else ""
        items.append({
            "category": r["분야"] if isinstance(r["분야"], str) and r["분야"] else "기타",
            "title": title, "norm_t": normalize_title(title),
            # 처음 수집 때 저장한 네이버 설명. 없으면(7일 보관) 실패 행 요약 칸의 설명 발췌를 쓴다
            "description": desc.get(r["기사링크"]) or summary,
            "link": r["기사링크"], "known_press": r["언론사"] if isinstance(r["언론사"], str) else None,
            "today_str": r["수집일자"], "pub_date": r["발행일시"] if isinstance(r["발행일시"], str) else "",
            "retry": True,
        })
    return items


# 분석 실패 기사 수동 판정(2026-11-18). Gemini 503 장애로 실패해 화면에서 숨겨진 기사를 Claude가 제목·
# 네이버 설명으로 판정해 config/news_manual_analysis.csv에 적는다(데이터 파일은 수집 봇만 고치는 규칙).
# 실행마다 아직 '판단 실패'로 남은 해당 기사를 이 값으로 채운다 - Gemini 분석은 건너뛰고, 그 뒤 임베딩
# 묶기·이슈 자동 합치기는 새 기사와 똑같이 거친다(대표이슈 칸은 새 묶음이 될 때의 이름으로만 쓰인다).
# 중요도 4점 이하는 탈락 기록으로 옮기고 실패 행을 지운다. 한 번 채워지면 다음 실행부터는 대상이 아니다.
NEWS_MANUAL_ANALYSIS_PATH = paths.NEWS_MANUAL_ANALYSIS


def load_manual_analysis():
    """{기사링크: (중요도, 대표이슈, 논조, 분야)}. 파일이 없거나 못 읽으면 {}."""
    if not os.path.exists(NEWS_MANUAL_ANALYSIS_PATH):
        return {}
    try:
        m = pd.read_csv(NEWS_MANUAL_ANALYSIS_PATH, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception as e:
        print(f"[수동 판정 읽기 예외 - 이번엔 건너뜀] {e}")
        return {}
    out = {}
    for _, r in m.iterrows():
        try:
            score = int(r["중요도"])
        except (TypeError, ValueError):
            continue
        out[r["기사링크"]] = (score, r["대표이슈"].strip(), r["논조"].strip() or "중립", r["분야"].strip())
    return out


# 관련도 4점 이하로 저장하지 않은 기사 기록. 두 가지 용도다:
#   1) 다음 실행에서 같은 기사를 다시 분석하지 않기(load_analyzed_links)
#   2) 정답 데이터를 만들 때 "놓친 기사"(나와야 하는데 버려진 기사)를 셀 수 있게 하기
#      - 이 기록이 없으면 버려진 기사는 어디에도 남지 않아 놓침을 잴 수 없었다.
# 네이버 수집 창(24시간)보다 넉넉히, 평가용으로 2주만 보관한다.
REJECTED_NEWS_PATH = paths.REJECTED_NEWS
REJECTED_NEWS_RETENTION_DAYS = 14


def load_watch_pattern():
    """config/watch_topics.csv(상시 모니터링 주제)의 패턴을 하나로 합친다. 맞는 기사는 관련도가
    5점 미만이어도 버리지 않는다(2026-12-21: 자대위 위원 발언 기사는 무조건 올려 달라는 요청).
    화면에서 칩으로 모으는 것은 generate_html.apply_watch_topics가 한다."""
    try:
        wdf = pd.read_csv(paths.WATCH_TOPICS, dtype=str, keep_default_na=False, encoding='utf-8-sig')
    except Exception:
        return None
    parts = []
    for pat in wdf.get('패턴', []):
        try:
            if pat:
                re.compile(pat)
                parts.append(f"(?:{pat})")
        except re.error as e:
            print(f"[모니터링 주제 패턴 오류 - 건너뜀] {e}")
    return re.compile('|'.join(parts)) if parts else None


WATCH_PATTERN = load_watch_pattern()


def is_watch_topic(item):
    if WATCH_PATTERN is None:
        return False
    return bool(WATCH_PATTERN.search(f"{item.get('title', '')} {item.get('description', '')}"))


def save_rejected_news(rejected):
    try:
        new_df = pd.DataFrame(rejected, columns=["수집일자", "분야", "제목", "설명", "관련도", "기사링크", "발행일시", "검색어"])
        if os.path.exists(REJECTED_NEWS_PATH):
            new_df = pd.concat([pd.read_csv(REJECTED_NEWS_PATH, encoding="utf-8-sig"), new_df], ignore_index=True)
        new_df = drop_removed_categories(new_df, "분야")
        new_df = new_df.drop_duplicates(subset=["기사링크"], keep="last")
        cutoff = (datetime.now(KST) - timedelta(days=REJECTED_NEWS_RETENTION_DAYS)).strftime("%Y-%m-%d")
        new_df = new_df[new_df["수집일자"].astype(str) >= cutoff]
        new_df.to_csv(REJECTED_NEWS_PATH, index=False, encoding="utf-8-sig")
        print(f"[탈락 기사 기록] 이번 실행 {len(rejected)}건, 보관 {len(new_df)}건")
    except Exception as e:
        print(f"[탈락 기사 기록 예외 - 건너뜀] {e}")


# 검색어별 성과 기록(2026-11-24). 어떤 검색어가 관련 없는 기사를 많이 끌어와 Gemini 한도를 쓰는지
# 보려고 둔다. 실행마다 검색어 한 줄: 새로 분석한 기사 수와 그중 저장·6점 이상·탈락·분석 실패 건수.
# 한 기사가 여러 검색어에 걸리면 먼저 돈 검색어(keywords.yaml 순서)에만 센다. 정리할 때는
# "새로 분석"이 많고 "6점 이상"이 거의 없는 검색어부터 본다.
KEYWORD_STATS_PATH = paths.KEYWORD_STATS
KEYWORD_STATS_RETENTION_DAYS = 30


def save_keyword_stats(all_articles, rows, rejected, kw_seen, today_str):
    try:
        by_link = {a["link"]: a.get("keyword", "") for a in all_articles if not a.get("retry") and not a.get("manual")}
        stat = {}

        def bump(kw, col, n=1):
            if kw:
                stat.setdefault(kw, {"이미 분석": 0, "새로 분석": 0, "저장": 0, "6점 이상": 0, "탈락": 0, "분석 실패": 0})[col] += n

        for kw, n in kw_seen.items():
            bump(kw, "이미 분석", n)
        for kw in by_link.values():
            bump(kw, "새로 분석")
        for r in rows:
            kw = by_link.get(r[8])
            if r[6] == "판단 실패":
                bump(kw, "분석 실패")
            else:
                bump(kw, "저장")
                if r[7] >= 6:
                    bump(kw, "6점 이상")
        for r in rejected:
            bump(by_link.get(r["기사링크"]), "탈락")
        new = pd.DataFrame([{"수집일자": today_str, "검색어": kw, "키워드 분야": KEYWORDS.get(kw, ""), **v}
                            for kw, v in stat.items()])
        if new.empty:
            return
        if os.path.exists(KEYWORD_STATS_PATH):
            new = pd.concat([pd.read_csv(KEYWORD_STATS_PATH, encoding="utf-8-sig"), new], ignore_index=True)
        new = new.drop_duplicates(subset=["수집일자", "검색어"], keep="last")
        cutoff = (datetime.now(KST) - timedelta(days=KEYWORD_STATS_RETENTION_DAYS)).strftime("%Y-%m-%d")
        new[new["수집일자"].astype(str) >= cutoff].to_csv(KEYWORD_STATS_PATH, index=False, encoding="utf-8-sig")
        print(f"[검색어별 기록] 검색어 {len(stat)}개")
    except Exception as e:
        print(f"[검색어별 기록 예외 - 건너뜀] {e}")


# 저장한 기사의 네이버 설명(검색어 근처 2~3줄 발췌). .md 내보내기 등에서 요약보다 긴 내용을 보여 주려고
# 따로 둔다(2026-11-12). news_list.csv에 칸을 더하면 약 41MB → 73MB로 커져 GitHub 50MB 경고를
# 넘으므로(위 FALLBACK_SUMMARY_CHARS 주석) 기사링크로 잇는 작은 파일에 최근 며칠치만 남긴다.
# Gemini 입력에 이미 쓰는 값을 적기만 하므로 Gemini 사용량은 늘지 않는다.
NEWS_DESCRIPTIONS_PATH = paths.NEWS_DESCRIPTIONS
NEWS_DESCRIPTIONS_RETENTION_DAYS = 7


def save_news_descriptions(rows, desc_by_link):
    try:
        new_df = pd.DataFrame(
            [(r[0], r[8], desc_by_link.get(r[8], "")) for r in rows if desc_by_link.get(r[8])],
            columns=["수집일자", "기사링크", "설명"])
        added = len(new_df)
        if os.path.exists(NEWS_DESCRIPTIONS_PATH):
            new_df = pd.concat([pd.read_csv(NEWS_DESCRIPTIONS_PATH, encoding="utf-8-sig", dtype=str), new_df], ignore_index=True)
        new_df = new_df.drop_duplicates(subset=["기사링크"], keep="first")  # 처음 수집했을 때 설명을 남긴다
        cutoff = (datetime.now(KST) - timedelta(days=NEWS_DESCRIPTIONS_RETENTION_DAYS)).strftime("%Y-%m-%d")
        new_df = new_df[new_df["수집일자"].astype(str) >= cutoff]
        new_df.to_csv(NEWS_DESCRIPTIONS_PATH, index=False, encoding="utf-8-sig")
        print(f"[기사 설명 기록] 이번 실행 {added}건, 보관 {len(new_df)}건")
    except Exception as e:
        print(f"[기사 설명 기록 예외 - 건너뜀] {e}")


# 예전에 클러스터링이 나쁘게 돌아간 날 생겨서 이미 수백 건씩 쌓인, 특정 기업/기관명이
# 없는 포괄적 이슈명이다. 이런 이름은 "최근 자주 쓰였다"는 이유로 계속 재사용 후보 1순위로
# 추천되면 관련 없는 기사들이 계속 여기로 흡수되는 자기 강화 루프가 생긴다 - 그래서 재사용
# 후보에서 아예 빼서 루프를 끊는다(프롬프트에도 만들지/재사용하지 말라고 별도로 지시해뒀다).
GENERIC_ISSUE_TITLES_BLOCKLIST = {
    "기업동향", "지배구조 개편", "지배구조개편",
    "기업 실적", "상생금융", "금융지주 지배구조",
    # Opus 리뷰(2026-09-18)로 찾은 오염 비율이 매우 높은(90%대) 포괄 바구니 -
    # "상생협력"·"동반성장 지원"·"M&A·인수합병" 한 단어짜리 이슈명이 서로 완전히
    # 무관한 기업의 기사를 계속 재사용해온 것으로 확인됨. "공정위조사"도 마찬가지로
    # 회사명 없이 사건유형만 있어 재사용 후보에서 빼야 함.
    "상생협력", "공정위조사", "동반성장 지원", "M&A·인수합병",
}


def load_recent_issue_titles(file_name=paths.NEWS_LIST, days=14, limit=80):
    """최근 N일간 이미 저장된 대표이슈명을 반환한다 (등장 빈도 높은 순으로 최대 limit개).
    여러 날에 걸쳐 보도되는 사건이 매일 실행되는 클러스터링에서 서로 다른 이슈명으로
    쪼개지는 것을 막기 위해, master_cluster_with_gemini가 '기존 이슈명'을 참고할 수 있게 한다."""
    if not os.path.exists(file_name):
        return []
    try:
        df = pd.read_csv(file_name)
        cutoff = datetime.now(KST).replace(tzinfo=None) - timedelta(days=days)
        dt = pd.to_datetime(df["수집일자"], format="%Y-%m-%d %H:%M", errors="coerce")
        recent = df.loc[dt >= cutoff, "대표이슈"].dropna()
        recent = recent[~recent.isin(ERROR_ISSUE_TITLES)]  # 분석 실패 플레이스홀더는 재사용 대상에서 제외
        recent = recent[~recent.isin(GENERIC_ISSUE_TITLES_BLOCKLIST)]  # 포괄적 바구니도 재사용 후보에서 제외
        return recent.value_counts().head(limit).index.tolist()
    except Exception as e:
        print(f"[최근 이슈명 로드 예외] {e}")
        return []

def master_cluster_with_gemini(new_titles, existing_titles=None, title_samples=None):
    existing_titles = existing_titles or []
    title_samples = title_samples or {}
    if not GEMINI_API_KEY or not new_titles: return {title: title for title in new_titles}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    # 이슈명만 10자 안팎으로 압축돼 있으면 "인쇄용지 제조사 담합"과 "제지 6사 농민신문
    # 입찰 담합"처럼 같은 사건인데 겹치는 단어가 하나도 없어 보일 수 있다(실측:
    # 2026-09-09, 같은 배치 안에서 이 둘을 서로 다른 사건으로 오인해 안 합침). 실제
    # 기사 제목 예시를 같이 보여주면 그 안에 공통 근거(예: "농민신문", "제지 6곳")가
    # 남아있어 판단 재료가 늘어난다 - 호출 횟수는 그대로고(실행당 1회) 이 프롬프트
    # 텍스트만 조금 길어지는 정도라 무료 사용량에는 영향이 미미하다.
    new_titles_block = "\n".join(
        f'- "{t}"' + (f" (실제 기사 제목 예: {' / '.join(title_samples[t][:2])})" if title_samples.get(t) else "")
        for t in new_titles
    )
    prompt = f"""당신은 뉴스 이슈 클러스터링 전문가입니다.
[오늘 새로 발견된 이슈명] (괄호 안은 그 이슈로 묶인 실제 기사 제목 예시입니다 - 이슈명만
보면 서로 달라 보여도, 예시 기사 제목에 공통된 회사/기관/사건 근거가 있으면 같은
사건이니 반드시 하나로 병합하세요)
{new_titles_block}
[최근 14일간 이미 사용 중인 기존 이슈명] (참고용)
{json.dumps(existing_titles, ensure_ascii=False)}

병합 기준: 등장하는 기업명/기관명이 "같고" 다루는 사건(예: 같은 소송, 같은 제재 처분, 같은 정책 발표)이
사실상 동일하면, 이슈명의 표현(예: "확정" vs "패소" vs "규제" vs "전가")이 서로 달라도 같은 사건으로 보고 병합하세요.
예: "GS리테일 과징금 확정", "GS리테일 판촉비 전가", "GS리테일 과징금 패소", "공정위 규제"가 모두 같은 대법원 판결을
다루고 있다면 전부 하나의 이슈로 병합해야 합니다.

같은 사건이 며칠에 걸쳐 국면만 바뀌며 진행되는 경우(예: "조사" -> "조사 거부/철수" -> "제재 착수" -> "과징금
부과" -> "행정소송")도 전부 하나의 이슈입니다. 사건의 진행 단계가 달라졌다고 새 이슈로 취급하지 마세요.
예: "쿠팡 공정위 조사"와 "쿠팡 공정위 조사 거부"는 같은 기업(쿠팡)의 같은 조사 사건이 다음 단계로 전개된
것이므로 반드시 하나로 병합해야 합니다.

주의: "담합", "과징금", "제재" 같은 사건 유형(카테고리)이 같다는 이유만으로 병합하면 안 됩니다.
반드시 등장하는 기업/기관명이 일치해야 병합 대상입니다. 예: "정유사 담합"과 "삼겹살 카르텔"은 둘 다
담합 사건이지만 서로 다른 업종·기업의 별개 사건이므로 병합하지 마세요.

주의: '기업동향', '지배구조 개편', '상생협력', 'ESG 경영'처럼 특정 기업/기관명이 없는 포괄적
이름은 절대 만들거나 재사용하지 마세요 - 서로 무관한 여러 기업의 기사가 한 이슈로 잘못
뭉쳐지는 주된 원인입니다. 이슈명에는 반드시 구체적인 기업/기관/인물명이 들어가야 합니다
(예: "GS리테일 과징금 확정", "쿠팡 공정위 조사"). '기존 이슈명' 후보 중에 이런 포괄적 이름이
있어도 재사용하지 말고, 그 기사에 맞는 구체적인 새 이슈명을 만드세요.

작업 순서:
1. 먼저 '오늘 새로 발견된 이슈명' 안에서 서로 같은 사건을 다루는 항목들을 하나로 묶으세요.
2. 그렇게 묶인(또는 단독인) 각 사건에 대해, '기존 이슈명' 중 같은 사건을 다루는 것이 있다면
   반드시 새 이름을 만들지 말고 그 기존 이슈명을 merged 값으로 그대로 재사용하세요.
   (여러 날에 걸쳐 보도되는 사건이 매일 다른 이슈명으로 쪼개지는 것을 막기 위함입니다.)
3. 일치하는 기존 이슈명이 없을 때만 새로운 '통합 대표 이슈명(10자 이내 명사형)'을 만드세요.

응답은 '오늘 새로 발견된 이슈명' 각 항목에 대해서만, 아래 형식의 JSON 배열로 출력하세요:
[
  {{"original": "오늘이슈명1", "merged": "재사용된 기존 이슈명 또는 새 이슈명"}}
]
"""
    # 이 호출은 하루 1번, 짧은 이슈명 목록만 처리하므로 thinkingLevel을 올려도 비용 영향이 미미하다.
    # (반면 analyze_batch_with_gemini는 배치마다 반복 호출되므로 low를 유지해 비용을 억제한다.)
    # "같은 사건, 다른 표현"을 알아보는 의미적 추론이 필요한 단계라 low로는 병합 누락이 잦았다.
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"response_mime_type": "application/json", "thinkingConfig": {"thinkingLevel": "medium"}}}
    try:
        res = post_gemini_with_retry(url, payload)
        if res.status_code == 200:
            res_json = res.json()
            log_gemini_usage(res_json, "이슈통합")
            raw_text = res_json['candidates'][0]['content']['parts'][0]['text'].strip()
            if raw_text.startswith("```json"): raw_text = raw_text[7:]
            if raw_text.startswith("```"): raw_text = raw_text[3:]
            if raw_text.endswith("```"): raw_text = raw_text[:-3]
            parsed_list = json.loads(raw_text.strip())
            mapping = {item.get("original", ""): item.get("merged", "") for item in parsed_list if isinstance(item, dict)}
            # 응답에서 빠진 항목은 원래 이름을 그대로 유지 (부분 실패가 전체를 깨지 않도록)
            for t in new_titles:
                mapping.setdefault(t, t)
            return mapping
        else:
            print(f"[Gemini 클러스터링 오류] status={res.status_code} body={res.text[:300]}")
    except Exception as e:
        print(f"[Gemini 클러스터링 예외] {e}")
    return {title: title for title in new_titles}

# master_cluster_with_gemini 프롬프트에 "기업/기관명이 일치해야 병합"이라고 명시해도
# Gemini가 "담합"/"과징금" 같은 사건 유형 단어만 보고 완전히 무관한 기존 이슈를
# 재사용해버리는 사고가 실측됐다(예: 삼양사·CJ제일제당 관련 신규 기사가 전혀 무관한
# 기존 이슈 "정유사 담합"에 계속 재사용되어, 그 이슈가 한솔그룹·한국철강·우리금융처럼
# 담합과도 무관한 기사까지 끌어들이는 거대 오염 바구니가 됨). 지침만으로는 못 막으니
# 코드에서 한 번 더 검증한다.
CASE_TYPE_GENERIC_WORDS = {
    "담합", "과징금", "제재", "조사", "소송", "규제", "논란", "의혹", "재판", "혐의",
    "위반", "처분", "면제", "인수", "매각", "확정", "패소", "승소", "고발", "기소",
    # 입법 관련 이슈명도 같은 문제가 실측됨(2026-09-18): "이언주 의원 법안 발의"라는
    # 기존 이슈가 "의원"·"법안"·"발의"만 겹친다는 이유로 이강일·오기형·강준현·송옥주
    # 등 서로 완전히 무관한 의원의 개별 법안 발의 기사를 전부 흡수해버림 - 위
    # 사건유형어처럼 이런 입법 절차 boilerplate 단어도 "구체적으로 겹치는 단어"로
    # 치면 안 된다.
    "의원", "법안", "발의", "대표발의", "개정안", "법률안", "제정",
    # "조사"의 한 형태일 뿐 어떤 사건인지 지목하지 못한다(실측 2026-10-14, 아래
    # REGULATOR_AGENCY_WORDS 주석 참고).
    "현장조사",
}

# 사건을 특정하지 못하는 조사/연결어 - 이슈명 토큰에 그대로 남아 "겹치는 구체
# 단어"로 잘못 계산된다(실측 2026-09-18: "HD현대 파업 및 투자 지연"이 "및"+"투자"
# 두 개만 겹친 SKC 유리기판 투자 기사를 흡수. 전체 코퍼스에서 "및"과 "투자"를
# 동시에 가진 이슈명이 이것 하나뿐이라 고유 흡수점이 돼 있었음).
ISSUE_FILLER_WORDS = {
    "및", "등", "첫", "관련", "위해", "통해", "이후", "이번", "올해", "내년", "연내",
}

# 특정 기업/사건을 지목하지 못하는 포괄 토픽어. 사건유형어와 같은 이유로 제외한다.
# 실측 2026-09-18: "지배구조" 하나 겹친다는 이유로 세아제강지주·롯데지주·BNK금융·
# 더코디·한미약품 기사가 전부 "고려아연 지배구조"로 재사용돼 241건 중 173건(72%)이
# 고려아연과 무관한 기사인 오염 바구니가 됐다.
TOPIC_GENERIC_WORDS = {
    "지배구조", "투자", "실적", "사업", "정책", "시장", "기업", "대기업", "중소기업",
    "글로벌", "개편", "개선", "강화", "확대", "축소", "추진", "도입", "전환", "통합",
    "지원", "협력", "상생", "상생협력", "대응", "점검", "공개", "출시", "선정",
    "진출", "경쟁", "계획", "전망",
}

# 조사·제재를 하는 쪽의 기관명. 이 대시보드 기사 대부분에 등장하므로 사건을 지목하는
# 단어가 아니다. 실측 2026-10-14: 중점조사기획단의 식품업계(대상·오뚜기·CJ) 담합 조사
# 기사 99건에 Gemini가 "공정위 식품업계 현장조사"라고 붙였는데, "공정위"+"현장조사"
# 두 단어가 겹친다는 이유로 8월 쿠팡 사건 이슈 "공정위 현장조사 거부 파장"에 통째로
# 병합됐다. GENERIC_ISSUE_ROOTS는 뿌리(첫 토큰) 판정용이라 여기에 쓰이지 않았다.
REGULATOR_AGENCY_WORDS = {
    "공정위", "공정거래위원회", "공정거래위", "당정", "정부", "국회", "대법원", "법원",
    "검찰", "금융위", "금감원", "국세청", "중기부", "산업부",
}

# 두 이슈명이 "같은 사건"인지 판정할 때 근거로 쓰면 안 되는 단어 전체.
NON_SPECIFIC_ISSUE_WORDS = (CASE_TYPE_GENERIC_WORDS | ISSUE_FILLER_WORDS
                            | TOPIC_GENERIC_WORDS | REGULATOR_AGENCY_WORDS)


def _validate_master_mapping(mapping, existing_titles):
    """merged가 existing_titles(기존 이슈) 중 하나를 재사용한 경우, 사건 유형
    단어를 뺀 나머지 단어가 original과 하나도 안 겹치면 재사용을 거부하고
    original(이번에 새로 나온 이름)을 그대로 쓴다."""
    existing_set = set(existing_titles)
    validated = {}
    for original, merged in mapping.items():
        if merged == original or merged not in existing_set:
            validated[original] = merged
            continue
        orig_tokens, merged_tokens = _issue_tokens(original), _issue_tokens(merged)
        # 이슈명은 "당사자명 + 사건" 순서라 첫 토큰이 당사자다. 당사자가 같으면
        # 사건 단계가 달라도(쿠팡 조사 -> 쿠팡 조사 거부) 같은 사건으로 본다.
        same_actor = (
            bool(orig_tokens) and bool(merged_tokens)
            and (orig_tokens[0] == merged_tokens[0]
                 or orig_tokens[0] in set(merged_tokens)
                 or merged_tokens[0] in set(orig_tokens))
            and orig_tokens[0] not in GENERIC_ISSUE_ROOTS
            and orig_tokens[0] not in NON_SPECIFIC_ISSUE_WORDS
        )
        # 당사자가 다르면 사건을 구체적으로 지목하는 단어가 2개 이상 겹칠 때만
        # 재사용을 허용한다 - 뿌리가 다른 병합과 같은 문턱("제지사"/"제지 6사" 사례).
        orig_core = set(orig_tokens) - NON_SPECIFIC_ISSUE_WORDS
        merged_core = set(merged_tokens) - NON_SPECIFIC_ISSUE_WORDS
        if same_actor or len(orig_core & merged_core) >= CROSS_ROOT_MIN_SHARED_SPECIFIC:
            validated[original] = merged
        else:
            print(f"[이슈 재사용 거부] '{original}' -> '{merged}' 재사용 취소 "
                  f"(사건 유형 단어 말고는 안 겹침 - 다른 회사/사건으로 의심)")
            validated[original] = original
    return validated

# 이슈명은 "기업명 + 사건" 형태(예: "쿠팡 공정위 조사")로 만들어지므로, 첫 단어를
# 그 이슈의 "뿌리"(기업/기관)로 보고 같은 뿌리끼리만 병합 후보로 삼는다.
# 뿌리가 같아도 사건이 다르면 안 되므로, 뿌리 외 토큰이 실제로 겹칠 때만 병합한다.
ISSUE_ROOT_SIM_THRESHOLD = 0.75

# 뿌리가 기업/인물명이 아니라 일반 토픽어인 경우 - 같은 뿌리라도 서로 완전히 다른
# 사건인 경우가 많아서(예: "AI 산업" vs "AI 시대 시험인증 포럼 출범") 더 엄격하게 본다.
# 실제 수집 데이터로 검증했을 때 이 목록 없이는 짧은 일반 이슈명이 긴 특정 기사에
# 통째로 흡수되는 과잉 병합이 발생했다.
GENERIC_ISSUE_ROOTS = {
    "AI", "ESG", "증시", "상생", "공정위", "배달앱", "공공기관", "코스닥", "코스피",
    "납품대금", "합병가액", "스마트링", "정부", "국회", "대법원", "법원", "검찰",
    "금융위", "중기부", "산업부", "하도급", "가맹", "유통", "플랫폼", "반도체",
    "배터리", "건설", "은행", "보험", "카드", "증권", "경북", "경기", "서울", "부산",
    "대구", "인천", "광주", "대전", "울산", "제주", "기업", "중소기업", "대기업", "소상공인",
}
GENERIC_ROOT_SIM_THRESHOLD = 0.85
GENERIC_ROOT_MIN_TOKENS = 3

# 정책을 발표하는 "주체"가 당정(정부·여당 합동)/공정위처럼 문맥에 따라 다르게 대표되는
# 경우가 있다 - 특히 공정위와 여당이 공동으로 정책을 발표하면 기사마다 앞세우는 주체가
# 달라 이슈명 뿌리(첫 토큰) 자체가 갈린다(실측 2026-09-29: "당정 담합 제재 강화"와
# "공정위 담합 제재강화"가 같은 공동 발표 건인데 뿌리가 달라 서로 다른 이슈로 쪼개짐 -
# 교차 뿌리 검사(_should_merge_issue_cross_root)도 겹치는 단어가 "담합" 하나뿐이고
# 그 단어가 CASE_TYPE_GENERIC_WORDS라 구체 증거로 안 잡혀 병합이 막혔다).
# 아주 좁게, 실제로 확인된 정책 발표 주체 쌍만 넣는다 - 일반적인 유의어 처리로
# 확장하지 말 것(과거 사고 재발 위험). dry-run으로 "정부"까지 넣어봤더니 날짜/맥락이
# 다른 모호한 병합 후보("정부 담합 제재" -> "공정위 민생 담합 제재")가 하나 나와서
# 이번엔 제외했다 - 필요해지면 그때 별도로 실측 검증 후 추가한다.
POLICY_ACTOR_ROOT_SYNONYMS = {
    "당정": "공정위",
}


def _canonical_root(root):
    """이슈명 뿌리(첫 토큰)를 병합 판정용 대표 표기로 정규화한다. 위 동의어 집합에
    없는 뿌리는 그대로 반환한다. 이 함수는 "같은 뿌리 취급 로직과 GENERIC_ISSUE_ROOTS의
    엄격한 문턱"을 동의어 뿌리 쌍에도 그대로 적용하기 위한 것뿐이다 - 병합을 쉽게 만드는
    새 경로가 아니라, 기존 경로에 태우기 위한 열쇠 변환이다."""
    return POLICY_ACTOR_ROOT_SYNONYMS.get(root, root)


def _issue_tokens(title):
    return [t for t in re.split(r"\s+", str(title).strip()) if t]


def _should_merge_issue(tokens_a, tokens_b):
    """같은 뿌리를 가진 두 이슈명이 사실상 같은 사건인지 기계적으로 판정한다.
    (1) 한쪽 토큰이 다른 쪽에 통째로 포함되면 사건이 이어진 것으로 본다
        예: "쿠팡 공정위 조사" ⊂ "쿠팡 공정위 조사 거부" -> 병합
    (1-1) 포함관계는 아니어도 서로 다른 토큰이 딱 하나씩뿐이고(그 외는 전부 겹침)
        나머지 겹치는 토큰이 2개 이상이면, 같은 사건을 다른 표현으로 부른 것으로 본다
        예: "삼양사 리니언시 면제" vs "삼양사 과징금 면제" (겹침: 삼양사·면제 / 다름: 리니언시·과징금뿐) -> 병합
        ("리니언시 면제"↔"과징금 면제"처럼 사건을 부르는 단어 하나만 바뀐 경우를 잡기 위함 -
        문자열 유사도(SequenceMatcher)만으로는 이 정도 차이가 근소하게 임계값 밑으로 빠지는 경우가 실측됨)
    (2) 포함관계가 아니어도 문자열이 매우 비슷하고 뿌리 외 토큰이 겹치면 병합한다.
    뿌리(첫 토큰)만 같은 경우는 병합하지 않는다 - 같은 기업의 별개 사건일 수 있음
    (예: "쿠팡 공정위 조사" vs "쿠팡 배송비 인상").
    뿌리가 일반 토픽어면(GENERIC_ISSUE_ROOTS) 기준을 더 높인다.
    뿌리가 문자 그대로 다르지만 POLICY_ACTOR_ROOT_SYNONYMS 상 동의어면(예: 당정/공정위),
    같은 뿌리인 것처럼 취급해서 이 함수를 그대로 통과시킨다 - 엄격도는 그대로 유지된다
    (공정위는 이미 GENERIC_ISSUE_ROOTS라 어차피 더 높은 문턱이 적용된다)."""
    set_a, set_b = set(tokens_a), set(tokens_b)
    root_a, root_b = _canonical_root(tokens_a[0]), _canonical_root(tokens_b[0])
    shared_beyond_root = (set_a & set_b) - {tokens_a[0], tokens_b[0]}
    if not shared_beyond_root:
        return False
    is_generic = root_a in GENERIC_ISSUE_ROOTS or root_b in GENERIC_ISSUE_ROOTS
    if not is_generic:
        diff_a, diff_b = set_a - set_b, set_b - set_a
        # 뿌리(공통) 포함 전체 겹치는 토큰 수 기준 - 뿌리 하나만 같고 나머지가 다 다르면
        # (예: "쿠팡 A" vs "쿠팡 B") 오탐이므로 뿌리 포함 2개 이상 겹칠 때만 인정한다.
        if len(diff_a) <= 1 and len(diff_b) <= 1 and len(set_a & set_b) >= 2:
            return True
    min_tokens = GENERIC_ROOT_MIN_TOKENS if is_generic else 2
    threshold = GENERIC_ROOT_SIM_THRESHOLD if is_generic else ISSUE_ROOT_SIM_THRESHOLD
    smaller = set_a if len(set_a) <= len(set_b) else set_b
    larger = set_b if smaller is set_a else set_a
    if len(smaller) >= min_tokens and smaller <= larger:
        return True
    # 문자열 유사도 비교는 뿌리를 대표 표기로 맞춰서 비교한다 - 안 그러면 "당정"과
    # "공정위"처럼 뿌리 표기 자체가 다른 글자수 차이 때문에 나머지 내용이 사실상
    # 같아도 비율이 근소하게 문턱 밑으로 빠진다(실측: 0.818 -> 대표 표기로 맞추면 0.957).
    joined_a = " ".join([root_a] + tokens_a[1:])
    joined_b = " ".join([root_b] + tokens_b[1:])
    return difflib.SequenceMatcher(None, joined_a, joined_b).ratio() >= threshold



# 뿌리(첫 단어)가 달라도, 사건을 구체적으로 지목하는 단어("농민신문", "6사" 등 -
# 사건 유형어 제외)가 2개 이상 겹치면 같은 사건으로 본다. "제지사 농민신문 입찰
# 담합"과 "제지 6사 농민신문 입찰 담합"처럼, 같은 대상을 "제지사"/"제지 6사"로
# 다르게 불러 뿌리 자체가 갈리는 경우를 잡기 위함(실측: 2026-09-10, 인쇄용지
# 제조사 담합 건이 뿌리 3개로 쪼개져 유사 이슈 카드가 따로 떴다). 뿌리가 같은
# 경우(_should_merge_issue)보다 문턱을 낮추면 안 되므로, 유형어만 겹치는 건
# 인정하지 않고 반드시 "겹치는 구체 단어 2개 이상"을 요구한다.
CROSS_ROOT_MIN_SHARED_SPECIFIC = 2


def _should_merge_issue_cross_root(tokens_a, tokens_b):
    shared_specific = (set(tokens_a) & set(tokens_b)) - NON_SPECIFIC_ISSUE_WORDS
    return len(shared_specific) >= CROSS_ROOT_MIN_SHARED_SPECIFIC


def build_issue_merge_mapping(titles_oldest_first, allow_cross_root=True):
    """이슈명 목록(먼저 등장한 순)을 받아 {이슈명: 통합 이슈명} 매핑을 만든다.
    Gemini 호출 없이 파이썬만으로 처리하므로 무료 등급 호출 한도에 영향이 없다.
    통합 이름은 "가장 먼저 등장한 이름"으로 고정해서, 같은 사건 이름이 날마다
    바뀌지 않게 한다. allow_cross_root=False면 뿌리(당사자)가 다른 이슈끼리는 묶지 않는다."""
    canonical = {}  # 뿌리(동의어는 대표 표기로 정규화) -> [(대표이름, 토큰)]
    all_canonical = []  # 뿌리 무관 전체 목록 (교차 뿌리 검사용)
    mapping = {}
    for title in titles_oldest_first:
        tokens = _issue_tokens(title)
        if not tokens:
            mapping[title] = title
            continue
        # POLICY_ACTOR_ROOT_SYNONYMS에 있는 뿌리(예: "당정")는 대표 표기("공정위")로
        # 묶어서, 뿌리 표기만 다른 같은 사건도 같은 뿌리 버킷 안에서 비교되게 한다.
        root = _canonical_root(tokens[0])
        merged_into = None
        for existing_title, existing_tokens in canonical.get(root, []):
            if _should_merge_issue(existing_tokens, tokens):
                merged_into = existing_title
                break
        if merged_into is None and allow_cross_root:
            for existing_title, existing_tokens in all_canonical:
                if _should_merge_issue_cross_root(existing_tokens, tokens):
                    merged_into = existing_title
                    break
        if merged_into is None:
            canonical.setdefault(root, []).append((title, tokens))
            all_canonical.append((title, tokens))
            mapping[title] = title
        else:
            mapping[title] = merged_into
    return mapping


# build_issue_merge_mapping은 이슈명(10자 안팎) 토큰만 보기 때문에, 같은 회사인데
# 기자마다 완전히 다른 단어로 헤드라인을 뽑으면(뿌리 외 공유 토큰이 0개) 못 잡는다
# - 실사례: "대한항공 조사방해 고발"/"대한항공 시정명령 변경 요청"/"대한항공 공급좌석
# 의무 완화"가 전부 같은 사건(공정위가 대한항공 좌석완화 요청 기각+자료삭제로 고발)
# 인데 이슈명끼리 겹치는 단어가 하나도 없어 3개로 쪼개짐(2026-09-10 실측, OPUS/FABLE
# 검토로 원인 확정 - 상세: load_recent_issue_titles가 등장빈도 상위 80개만 후보로
# 삼는데 14일간 고유 이슈가 6000개가 넘어 신생 이슈는 후보에 들 수가 없었음).
# 그래서 이슈명이 아니라 "그 이슈에 실제로 걸린 기사 제목들"의 핵심 어휘가 겹치는지
# 를 보는 2차 결정론적 병합을 추가한다 - Gemini의 80개 제한과 무관하게 히스토리
# 전체에 적용된다. dry-run으로 실측 검증(9865개 이슈 중 130여 개 병합 후보, 육안
# 검토 결과 오탐 1건 - "김덕현 연천군수"처럼 사람이름+직함만 겹치는 극소수 경우뿐이라
# 감수하기로 함).
ARTICLE_CORE_MIN_RATIO = 0.30   # 이슈 소속 기사 제목 중 이 비율 이상 등장해야 "핵심 어휘"
ARTICLE_CORE_MIN_SHARED = 2     # 핵심 어휘가 이만큼 겹치면 병합
ARTICLE_MERGE_DATE_WINDOW_DAYS = 1
ARTICLE_MERGE_MIN_ARTICLES = 2   # 1건짜리는 "30% 이상 등장" 필터가 통계적으로 무의미
# "넘어/핵심/올해" 같은 흔한 연결어 - 기사 1~2건짜리 이슈는 우연히 겹치기 쉬움.
ARTICLE_MERGE_EXTRA_GENERIC_WORDS = {"넘어", "핵심", "올해", "위해", "통해", "관련", "이후", "이번"}
# "[지배구조 리포트]", "[금융권 이모저모]" 같은 신문사 코너 태그가 제목 앞에 붙어있으면
# 그 자체가 겹쳐서 무관한 기사끼리 합쳐진다(실측) - 토큰화 전에 제거.
_LEADING_BRACKET_TAG = re.compile(r"^(?:\[[^\]]*\]\s*)+")
# 같은 단어가 앞뒤에 붙은 따옴표/쉼표 때문에("공정위," vs "공정위") 다른 토큰으로
# 갈라져 빈도가 문턱 밑으로 쪼개지는 것 방지.
_STRIP_TOKEN_PUNCT = re.compile(r"^[\'\"“”‘’.,:;·…\[\]()]+|[\'\"“”‘’.,:;·…\[\]()]+$")
_HAS_CONTENT_CHAR = re.compile(r"[가-힣A-Za-z0-9]")


def build_article_vocab_merge_mapping(df):
    """같은 뿌리(이슈명 첫 토큰) + 날짜 ±1일 안에서, 두 이슈에 각각 걸린 기사
    제목들의 "핵심 어휘"(그 이슈 기사의 30% 이상에 등장하는 단어)가 2개 이상
    겹치면 병합한다. 이미 같은 회사(뿌리)로 확인된 그룹 내부 비교라, 사건유형
    일반어(공정위/고발/조사 등)까지 포함해서 비교해도 오탐 위험이 낮다 - 실제로
    이걸 빼면 "대한항공 조사방해 고발"처럼 기사 문구가 다양한 이슈는 핵심어휘가
    1개로 쪼그라들어 나머지와 못 이어졌다(뿌리가 다른 이슈끼리 비교하는
    build_issue_merge_mapping의 CROSS_ROOT_MIN_SHARED_SPECIFIC과는 다른 이유로
    다른 차단목록을 쓰는 것)."""
    if "대표이슈" not in df.columns or "제목" not in df.columns or df.empty:
        return {}
    issues = {}
    for issue, group in df.groupby("대표이슈"):
        if not isinstance(issue, str) or not issue.strip():
            continue
        if issue in ERROR_ISSUE_TITLES or issue in GENERIC_ISSUE_TITLES_BLOCKLIST:
            continue
        tokens = _issue_tokens(issue)
        if not tokens:
            continue
        root = tokens[0]
        titles = group["제목"].dropna().tolist()
        n = len(titles)
        if n < ARTICLE_MERGE_MIN_ARTICLES:
            continue
        token_counts = defaultdict(int)
        for t in titles:
            cleaned_title = _LEADING_BRACKET_TAG.sub("", str(t)).strip()
            cleaned_toks = {_STRIP_TOKEN_PUNCT.sub("", tok) for tok in _issue_tokens(cleaned_title)}
            for tok in cleaned_toks:
                if tok and _HAS_CONTENT_CHAR.search(tok):
                    token_counts[tok] += 1
        core = {
            tok for tok, cnt in token_counts.items()
            if cnt / n >= ARTICLE_CORE_MIN_RATIO and tok != root
            and tok not in ARTICLE_MERGE_EXTRA_GENERIC_WORDS
        }
        dts = pd.to_datetime(group["수집일자"], format="%Y-%m-%d %H:%M", errors="coerce")
        first_seen = dts.min()
        if pd.isna(first_seen):
            continue
        issues[issue] = {"root": root, "core": core, "first_seen": first_seen}

    by_root = defaultdict(list)
    for name, info in issues.items():
        by_root[info["root"]].append(name)

    # 전이적으로 묶는다(A-B, B-C가 각각 병합 조건을 만족하면 A-B-C 한 그룹) - Union-Find.
    parent = {name: name for name in issues}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for root, names in by_root.items():
        if len(names) < 2:
            continue
        for a, b in itertools.combinations(names, 2):
            ia, ib = issues[a], issues[b]
            delta = abs((ia["first_seen"] - ib["first_seen"]).total_seconds()) / 86400
            if delta > ARTICLE_MERGE_DATE_WINDOW_DAYS:
                continue
            if len(ia["core"] & ib["core"]) >= ARTICLE_CORE_MIN_SHARED:
                union(a, b)

    groups = defaultdict(list)
    for name in issues:
        groups[find(name)].append(name)
    # 그룹 안에서 가장 먼저 등장한 이름을 대표로 고정(다른 병합 로직과 같은 관례).
    mapping = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        canonical = min(members, key=lambda m: issues[m]["first_seen"])
        for m in members:
            mapping[m] = canonical
    return mapping


# 임베딩 유사도로 새 기사를 이슈에 붙인다(2026-10-15 도입). 위의 이슈명 단어 겹침 병합은
# 같은 사건도 이름이 달라 갈리고(정답 데이터 기준 같은 사건 기사 쌍의 63%가 다른 이슈),
# 그걸 막으려 예외 단어 목록을 계속 늘려야 했다. 기사 제목+설명 임베딩으로 같은 데이터를
# 시험했더니 유사도 0.85 이상이면 갈림 20%, 섞임 0%였다(eval/results, 10/15 14:31).
#
# 벡터는 GitHub Actions 캐시(.cache/, 저장소에 커밋 안 함)에 기사링크별로 보관한다. 처음엔
# 최근 이슈 대표 기사를 실행마다 다시 임베딩했는데, 수집 1회에 약 1,900건이라 무료 한도
# (429)에 걸려 10/15 18:01·10/16 06:01 두 번 모두 임베딩 없이 처리됐다. 이제 새 기사와
# 캐시에 없는 최근 이슈 대표 기사만 임베딩한다(캐시가 비어 있는 첫 실행만 많음).
# 0.85에서 낮춤(2026-11-03): 한 달치 정답 쌍 160개(eval/merge_pairs_20261103.csv) 평가에서
# 0.85는 같은 사건의 69%만 묶었고, 0.80은 93%를 묶으면서 다른 사건은 46쌍 중 1쌍(2%)만
# 묶었다 - Gemini에 직접 물어본 결과(96%·2%)와 거의 같다(eval/results/merge_latest.md).
EMBED_GROUP_THRESHOLD = 0.80
# 번짐 방지: 기사가 붙을수록 이슈 중심이 넓어져 주제 전체를 끌어들이는 일이 있었다(10월
# '김남근의원 주계약자 공동도급 발의'에 건설협회 행사 기사가 붙음). 이슈의 처음 기사(출발점)와도
# 이만큼은 비슷해야 붙인다.
EMBED_ANCHOR_MIN = 0.75
# 출발점은 처음 기사 하나만이 아니라 최근에 붙은 기사 몇 건도 함께 본다(2026-11-26). 며칠 이어지는
# 사건은 첫 기사와 각도가 달라진다 - 11/25 고려아연 분쟁(첫 기사는 주주대표소송)에 주총 판결 분석·
# 원아시아 펀드 손실 기사가 중심 유사도 0.86~0.90인데도 첫 기사와 멀어 막혀 1~3건짜리 카드 약
# 10개로 갈라졌다. 최근 기사도 이 검사를 통과해 붙은 것이라, 전혀 다른 주제가 들어올 길은 그대로 막힌다.
EMBED_ANCHOR_RECENT = 5
# 글자 겹침 확인: 기사 제목의 글자 2-gram 중 붙일 이슈의 기사 제목들에도 있는 비율이 이 값 이상이어야
# 붙인다. 11/03 12:01 남양유업 장학금 기사 11건이 '신세계 친족 독립경영 지분 조정'에 붙었는데
# (그날 임베딩 일부 실패, 원인 미확정) 두 쪽 제목 겹침은 0.00~0.04였다. 한 달치 정답 쌍에서
# 0.10 기준은 같은 사건 기사의 4%만 막았다.
EMBED_TITLE_OVERLAP_MIN = 0.10
# 겹치는 2-gram이 한 개뿐이면 우연으로 본다. 11/06 12:01 독과점 시행령 개정 기사가 '정비' 한 글자쌍
# ('정비사업' 기사에서 옴)만 겹쳐 '공정위 공공공사 입찰담합 조사'에 붙었다. 지난 2주 붙은 기사 약
# 1,490건 중 이 기준으로 막히는 37건은 국채시장·ESG·원전 칼럼처럼 대부분 잘못 붙은 기사였다.
EMBED_TITLE_OVERLAP_MIN_GRAMS = 2
# 유사도가 기준선(0.80) 근처면 제목 글자도 더 많이 겹쳐야 붙인다(2026-11-10). 지난 2주 붙은 기사
# 2,973건 중 유사도 0.83 미만·겹침 0.35 미만 192건, 0.83~0.86·겹침 0.25 미만 136건을 표본으로 보니
# 거의 다 다른 사건이었다(쿠팡 끼워팔기 재심사 -> '독과점 가격남용 규율 정비', 중국 회사 하도급법
# 판결 -> '삼성물산 하도급 분쟁 합의', 국감 총평 -> '두산그룹 공시대상기업집단' 등).
# [(이 유사도 미만이면, 겹침이 이 값 이상이어야)] - 위에서부터 처음 맞는 줄을 쓴다.
EMBED_BORDERLINE_OVERLAP = [(0.83, 0.35), (0.86, 0.25)]
# 다른 회사 막기(2026-12-02): 기사 대부분(절반 이상)이 한 회사 이야기인 이슈에, 그 회사가 안 나오는 기사는
# 유사도가 이 값 이상일 때만 붙인다. 12/01 'CJ프레시웨이 공정위제재'(기부금 리베이트)에 CJ제일제당 담합·
# TRS 기사가 0.862로 붙어 카드 제목·요약·기사가 어긋났다. 11/18~12/02 붙은 6,334건 중 이 조건(0.90 미만)에
# 걸리는 190건 표본은 한전 유출→미래에셋생명, 파리바게뜨→매일유업처럼 대부분 잘못 붙은 기사였다.
# 같은 그룹의 짧은 표기(한진/한진칼, 삼성/삼성전자, BGF/BGF리테일)는 앞부분이 같으면 같은 회사로 본다.
# 여러 회사가 섞인 이슈(동반성장지수 등)는 대표 회사가 없어 이 검사를 받지 않는다.
EMBED_OTHER_COMPANY_MIN = 0.90
EMBED_DOMINANT_COMPANY_SHARE = 0.5


def _dominant_company(company_lists):
    """[[회사, ...], ...] 중 회사가 있는 기사의 절반 이상에 나오는 회사. 없으면 ""."""
    lists = [set(l) for l in company_lists if l]
    if not lists:
        return ""
    from collections import Counter
    top, n = Counter(c for l in lists for c in l).most_common(1)[0]
    return top if n / len(lists) >= EMBED_DOMINANT_COMPANY_SHARE else ""


# 그룹을 가리키는 끝말. 떼고 남은 이름(하나, BNK, 메리츠)을 그룹 이름으로 보고 계열사와 같은 회사로 친다.
# 계열사끼리(CJ제일제당/CJ프레시웨이, 현대위아/현대모비스)는 다른 회사로 본다 - 다른 사건인 경우가 많았다.
_GROUP_SUFFIXES = ("금융그룹", "금융지주", "그룹", "지주", "홀딩스")


def _load_company_alias_map():
    try:
        adf = pd.read_csv(paths.COMPANY_ALIASES, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        return {r["별칭"].strip(): r["대표이름"].strip() for _, r in adf.iterrows() if r["별칭"].strip()}
    except Exception:
        return {}


_COMPANY_ALIAS_MAP = _load_company_alias_map()


def _company_root(name):
    name = _COMPANY_ALIAS_MAP.get(name, name)
    for suf in _GROUP_SUFFIXES:
        if name.endswith(suf) and len(name) > len(suf):
            return name[: -len(suf)], True
    return name, False


def _same_company(a, b):
    (ra, ga), (rb, gb) = _company_root(a), _company_root(b)
    if ra == rb:
        return True
    # 한쪽이 그룹 이름이거나 짧은 표기(한진/한진칼, 삼성/삼성전자)면 앞부분이 같을 때 같은 회사로 본다
    return (ga or len(ra) <= 2 or ra in rb) and rb.startswith(ra) or (gb or len(rb) <= 2 or rb in ra) and ra.startswith(rb)


def _company_mismatch(dominant, companies, title):
    """이슈 대표 회사가 있고, 기사에 회사가 적혀 있는데 그 회사가 기사 회사·제목 어디에도 없으면 True."""
    if not dominant or not companies:
        return False
    if dominant in (title or ""):
        return False
    return not any(_same_company(dominant, c) for c in companies)


def _split_companies(raw):
    return [c.strip() for c in str(raw).split(COMPANY_SEP) if c.strip()] if isinstance(raw, str) else []
EMBED_TITLE_GRAM_TITLES = 10  # 이슈 제목 글자를 모으는 제목 수(처음 수집된 것부터)
EMBED_ATTACH_LOG_PATH = paths.EMBED_ATTACH_LOG  # 어떤 기사가 어느 이슈에 어떤 근거로 붙었는지(2주 보관)
EMBED_ATTACH_LOG_DAYS = 14


# 제목 겹침을 셀 때 빼는 흔한 말. 이슈명 병합에서 쓰는 NON_SPECIFIC_ISSUE_WORDS(공정위·위반·제재·
# 인수 등)에 기사 제목에 자주 붙는 말을 더했다. 실측 2026-11-05: '대한항공 기내식 인수 승인'에
# 네이버파이낸셜·두나무 기업결합 기사가 "기업결합·공정위·심사"만 겹쳐 붙었고, 11/03에는 대기업
# 공시의무 과태료 가중 기사 약 60건이 "공정위·위반·과태료"로 '공정위 과징금 패소 논란'에 붙었다.
# 이 말들을 빼고 다시 재 보니 지난 2주 붙은 기사 532건 중 35건이 0.10 아래로 떨어졌는데 거의 다
# 잘못 붙은 기사였다(금융지주 지배구조에 붙은 개별 금융사 인사 기사 등).
TITLE_OVERLAP_STOPWORDS = (NON_SPECIFIC_ISSUE_WORDS | {
    "기업결합", "결합", "심사", "승인", "전원회의", "단독", "속보", "종합", "만에", "최대", "최초",
    "결론", "신고", "과태료", "부과", "기준", "가중", "반복", "시행", "개정", "발표", "이달", "오늘",
})
_TITLE_STOPWORD_RE = re.compile("|".join(sorted(map(re.escape, TITLE_OVERLAP_STOPWORDS), key=len, reverse=True)))


def _title_bigrams(title):
    """제목 글자 2-gram. 흔한 말(TITLE_OVERLAP_STOPWORDS)을 지운 뒤 남은 조각 안에서만 만든다
    (지운 자리를 건너 이어 붙이면 없던 2-gram이 생긴다)."""
    t = _TITLE_STOPWORD_RE.sub(" ", re.sub(r"\[[^\]]*\]", "", str(title)))
    return {p[i:i + 2] for p in re.split(r"[^가-힣A-Za-z0-9]+", t) for i in range(len(p) - 1)}


def _save_attach_log(rows):
    try:
        new = pd.DataFrame(rows, columns=["수집일자", "기사링크", "제목", "이슈", "결과", "중심 유사도", "출발점 유사도", "제목 겹침"])
        if os.path.exists(EMBED_ATTACH_LOG_PATH):
            new = pd.concat([pd.read_csv(EMBED_ATTACH_LOG_PATH, encoding="utf-8-sig"), new], ignore_index=True)
        cutoff = (datetime.now(KST) - timedelta(days=EMBED_ATTACH_LOG_DAYS)).strftime("%Y-%m-%d")
        new[new["수집일자"].astype(str) >= cutoff].to_csv(EMBED_ATTACH_LOG_PATH, index=False, encoding="utf-8-sig")
    except Exception as e:
        print(f"[임베딩 묶기 기록 예외 - 건너뜀] {e}")
EMBED_RECENT_ISSUE_DAYS = 3
EMBED_MIN_SCORE = 6
# 캐시에 없는 최근 이슈 대표 기사를 한 번에 채우는 상한. 300이었는데 11/12 12:01 임베딩 실패 뒤
# 18:01 실행이 빠진 이슈를 채우느라 909건을 써서 다음 날 아침 몫까지 먹었다. 7점 이상 이슈만 채운다.
EMBED_MAX_REPS_PER_RUN = 50
EMBED_CACHE_PATH = paths.EMBED_CACHE
EMBED_CACHE_DAYS = 4
EMBED_LAST_RESULT = {"text": "실행 안 함"}  # gemini_usage.csv에 남기는 이번 실행 결과

# 임베딩 하루 한도 나눠 쓰기(2026-11-13). 무료 등급 임베딩은 하루 1,000건이고 미국 서부 자정
# (한국 16~17시)에 초기화돼, 한 '한도 하루'를 18:01과 다음 날 06:01·12:01 세 실행이 같이 쓴다.
# 11/11 18:01이 547건, 11/12 18:01이 909건을 써서 다음 실행(11/12 12:01 442건, 11/13 06:01 192건 전부)이
# 실패했고, 그 기사들은 이슈 이름 비교로 묶여 같은 사건이 카드 여러 개로 흩어졌다(엔비디아·LCC 3사·배민).
# 이번 한도 하루에 이미 쓴 양은 gemini_usage.csv(커밋되는 파일)의 "새로 임베딩 N건 중 실패 M건"을 더해
# 구하고, 한도가 풀리기 전에 남은 정기 실행 몫은 떼어 둔다. 예산 안에서는 7점 이상 새 기사 → 빠진
# 이슈 대표 벡터 → 6점 새 기사 순서로 임베딩하고, 예산 밖 기사는 이슈 이름 비교로 묶는다.
# 11/9~11/12 임베딩 대상의 59%가 6점(대부분 ESG 등급·행사 기사)이고, 7점 이상은 하루 400~550건이다.
EMBED_DAILY_LIMIT = 950  # 하루 1,000건에서 여유를 둔 값. 유료 등급으로 바꾸면 None(예산 없이 전부 임베딩)
EMBED_PRIORITY_SCORE = 7  # 이 점수 이상인 기사·이슈를 먼저 임베딩한다
# (정기 실행 시각(한국 시·분), 그 실행 몫). 지금 실행 뒤, 한도가 풀리기 전에 돌 실행의 몫만 떼어 둔다.
# 18:01 실행은 06:01·12:01 몫 550건을 남기고 400건까지, 06:01은 12:01 몫 300건을 남기고 쓴다.
EMBED_RUN_RESERVES = [((18, 1), 400), ((6, 1), 250), ((12, 1), 300)]


def _embed_quota_day_start(now_kst):
    """임베딩 하루 한도가 마지막으로 초기화된 시각(미국 서부 자정)을 한국 시각으로 돌려준다."""
    from zoneinfo import ZoneInfo
    pt = now_kst.astimezone(ZoneInfo("America/Los_Angeles"))
    return pt.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(KST)


def embed_budget_for_run(now_kst=None, usage_path=GEMINI_USAGE_PATH):
    """(이번 실행에 쓸 수 있는 임베딩 건수, 이번 한도 하루에 이미 쓴 건수). 예산이 없으면 (None, 0)."""
    if not EMBED_DAILY_LIMIT:
        return None, 0
    now_kst = now_kst or datetime.now(KST)
    start = _embed_quota_day_start(now_kst)
    reset = (start.astimezone(timezone.utc) + timedelta(days=1)).astimezone(KST)  # 근사: 서머타임 바뀌는 날은 1시간 어긋남
    used = 0
    try:
        if os.path.exists(usage_path):
            u = pd.read_csv(usage_path, encoding="utf-8-sig", dtype=str)
            u = u[u["실행일시"].fillna("") >= start.strftime("%Y-%m-%d %H:%M")]
            for text in u.get("임베딩 묶기", pd.Series(dtype=str)).fillna(""):
                m = re.search(r"새로 임베딩 (\d+)건 중 실패 (\d+)건", text)
                if m:
                    used += int(m.group(1)) - int(m.group(2))
    except Exception as e:
        print(f"[임베딩 예산 - 사용 기록 읽기 예외, 사용량 0으로 봄] {e}")
    reserve = 0
    for (h, mi), amount in EMBED_RUN_RESERVES:
        nxt = now_kst.replace(hour=h, minute=mi, second=0, microsecond=0)
        if nxt <= now_kst:
            nxt += timedelta(days=1)
        if nxt < reset:
            reserve += amount
    return max(0, EMBED_DAILY_LIMIT - used - reserve), used


def _load_embed_cache():
    import numpy as np
    if not os.path.exists(EMBED_CACHE_PATH):
        return {}
    try:
        with gzip.open(EMBED_CACHE_PATH, "rb") as f:
            raw = json.loads(f.read().decode("utf-8"))
        return {k: (np.frombuffer(base64.b64decode(v["v"]), dtype=np.float16).astype(float), v["t"])
                for k, v in raw.items()}
    except Exception as e:
        print(f"[임베딩 캐시 읽기 예외 - 빈 캐시로 시작] {e}")
        return {}


def _save_embed_cache(cache):
    import numpy as np
    try:
        cutoff = (datetime.now(KST) - timedelta(days=EMBED_CACHE_DAYS)).strftime("%Y-%m-%d")
        raw = {k: {"v": base64.b64encode(np.asarray(v, dtype=np.float16).tobytes()).decode("ascii"), "t": ts}
               for k, (v, ts) in cache.items() if ts >= cutoff}
        os.makedirs(os.path.dirname(EMBED_CACHE_PATH), exist_ok=True)
        with gzip.open(EMBED_CACHE_PATH, "wb") as f:
            f.write(json.dumps(raw).encode("utf-8"))
        print(f"[임베딩 캐시] {len(raw)}건 보관")
    except Exception as e:
        print(f"[임베딩 캐시 저장 예외 - 건너뜀] {e}")


# 이슈끼리 합칠 후보 기록(2026-11-16, 아직 합치지는 않음). 지금은 기사를 이슈에 붙이기만 하고, 한 번
# 갈라진 이슈를 나중에 합치는 단계가 없다. 11/11 18:01 국고채 담합 1.6조 과징금 발표 기사들이
# 아침에 생긴 '국고채 담합 제재'(출발점이 "발표 임박" 기사)에 번짐 방지로 막혀 같은 실행 안에서
# 새 묶음 6개로 갈라졌고, 주말 내내 새 기사가 그 6개에 나눠 붙었다. 이슈 중심끼리 얼마나 비슷한지
# 실제 값을 며칠 모은 뒤 합치는 기준을 정한다. 실행마다 중심 유사도 상위 쌍만 남긴다(7일 보관).
ISSUE_MERGE_CANDIDATES_PATH = paths.ISSUE_MERGE_CANDIDATES
ISSUE_MERGE_LOG_MIN_SIM = 0.85
ISSUE_MERGE_LOG_TOP = 60
ISSUE_MERGE_LOG_DAYS = 7


def _save_issue_merge_candidates(names, cents, anchors, grams, counts):
    import numpy as np
    try:
        if len(cents) < 2:
            return
        C = np.vstack(cents)
        A = np.vstack(anchors)
        sim = C @ C.T
        iu = np.triu_indices(len(names), 1)
        order = np.argsort(-sim[iu])[:ISSUE_MERGE_LOG_TOP * 3]
        now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
        rows, seen = [], set()
        for k in order:
            i, j = int(iu[0][k]), int(iu[1][k])
            s = float(sim[i, j])
            if s < ISSUE_MERGE_LOG_MIN_SIM or len(rows) >= ISSUE_MERGE_LOG_TOP:
                break
            if names[i] == names[j] or (names[i], names[j]) in seen:
                continue
            seen.add((names[i], names[j]))
            gi, gj = grams[i], grams[j]
            rows.append((now, names[i], names[j], round(s, 3), round(float(A[i] @ A[j]), 3),
                         round(float(C[i] @ A[j]), 3), round(float(C[j] @ A[i]), 3),
                         round(len(gi & gj) / max(min(len(gi), len(gj)), 1), 3),
                         counts.get(names[i], 0), counts.get(names[j], 0)))
        new = pd.DataFrame(rows, columns=["실행일시", "이슈A", "이슈B", "중심 유사도", "출발점 유사도",
                                          "A중심-B출발점", "B중심-A출발점", "제목 겹침", "A기사수", "B기사수"])
        if os.path.exists(ISSUE_MERGE_CANDIDATES_PATH):
            new = pd.concat([pd.read_csv(ISSUE_MERGE_CANDIDATES_PATH, encoding="utf-8-sig"), new], ignore_index=True)
        cutoff = (datetime.now(KST) - timedelta(days=ISSUE_MERGE_LOG_DAYS)).strftime("%Y-%m-%d")
        new[new["실행일시"].astype(str) >= cutoff].to_csv(ISSUE_MERGE_CANDIDATES_PATH, index=False, encoding="utf-8-sig")
        print(f"[이슈 합칠 후보] 중심 유사도 {ISSUE_MERGE_LOG_MIN_SIM} 이상 {len(rows)}쌍 기록")
    except Exception as e:
        print(f"[이슈 합칠 후보 기록 예외 - 건너뜀] {e}")


# 이슈 자동 합치기(2026-11-17). 기사는 이슈에 붙기만 하고 갈라진 이슈끼리 합치는 단계가 없어,
# 국고채 담합·대통령 자본시장 간담회·반도체 설계SW 담합·배민쿠팡 과징금 등이 카드 여러 개로 남아
# 손으로 정정해 왔다. 11/16~17 후보 기록(113쌍)을 보면 중심 유사도만으로는 못 가른다 - 같은 사건이
# 0.90~0.97인데, 다른 사건도 0.92 안팎이었다('KB라이프 ESG평가'↔'매일유업 공정거래협약' 0.924,
# '대통령 주주보호 지배구조'↔'상속세법 개정' 0.925, 쿠팡 조사 거부↔쿠팡 과징금 0.905).
# 그래서 유사도로 후보만 고르고, 두 이슈의 기사 제목을 Gemini에 보여 같은 사건인지 확인한 쌍만 합친다
# (11/03 평가에서 Gemini 판정은 같은 사건 96%를 묶고 다른 사건은 2%만 묶었다).
# 기사 분석이 끝난 뒤에 돌고, 하루 한도를 다 썼거나 503 장애로 오래 기다린 실행에선 건너뛴다.
ISSUE_AUTO_MERGE_MIN_SIM = 0.90
ISSUE_AUTO_MERGE_MAX_PAIRS = 40       # 실행당 Gemini에 묻는 쌍 수(20쌍씩 묶어 최대 2회 호출)
ISSUE_AUTO_MERGE_PAIRS_PER_CALL = 20
ISSUE_AUTO_MERGE_TITLES = 5           # 쌍마다 이슈별로 보여 주는 기사 제목 수
ISSUE_AUTO_MERGE_SKIP_WAITED = 300    # 이번 실행에서 503으로 이만큼(초) 넘게 기다렸으면 건너뜀
ISSUE_AUTO_MERGE_APPLY_DAYS = 7       # 합친 이름으로 바꾸는 기존 기사 범위(수집일 기준)
ISSUE_AUTO_MERGE_LOG_PATH = paths.ISSUE_AUTO_MERGES
ISSUE_AUTO_MERGE_LOG_DAYS = 30
# 판정 캐시: 같은 판정 기준(아래 버전)으로 최근 며칠 안에 "다른 사건"이라 답한 쌍은, 양쪽 기사 수가
# 크게 늘지 않았으면 다시 묻지 않는다(11/17~18 실행 4번에서 89번 물은 '다른 사건' 중 고유 쌍은 42개였다).
# 비워 둔 자리는 다음으로 비슷한 쌍이 채운다. 판정 프롬프트를 바꾸면 버전을 올려 옛 판정을 버린다.
ISSUE_AUTO_MERGE_JUDGE_VERSION = "2026-12-31 거래단계"
ISSUE_AUTO_MERGE_RECHECK_DAYS = 3
ISSUE_AUTO_MERGE_RECHECK_GROWTH = (5, 0.5)   # 한쪽이라도 max(5건, 50%) 넘게 늘면 다시 묻는다
ISSUE_MERGES = {}  # 이번 실행에 합친 {없앤 이슈: 남긴 이슈} - save_and_merge_data가 기존 행에도 반영


def judge_same_event_with_gemini(pairs):
    """pairs: [{"id", "a", "b", "a_titles", "b_titles"}]. 같은 사건이라고 답한 id 집합. 실패하면 빈 집합."""
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    data = [{"id": p["id"], "A": p["a_titles"], "B": p["b_titles"]} for p in pairs]
    prompt = f"""당신은 뉴스 대시보드에서 같은 사건을 다룬 카드를 하나로 합치는 편집자입니다.
각 항목(id)은 카드 A와 카드 B에 묶인 기사 제목들입니다. 두 카드가 같은 사건인지 판정하세요.
판단 기준은 "무슨 일인가"입니다. 기사에 나오는 회사 이름이 같은지 다른지가 기준이 아닙니다.
입력: {json.dumps(data, ensure_ascii=False)}

같은 사건(true):
- 같은 당사자의 같은 일(같은 제재·소송·발표·거래·행사)과 그에 대한 후속·반응·해설·영향 기사
  (예: 담합 과징금 처분 ↔ 그 과징금 때문에 실적이 나빠졌다는 기사, 업계 반발, 불복 예고)
- 한 기관이 한 번 낸 발표·평가·처분을 회사마다 따로 쓴 기사. 회사 이름이 달라도 true
  (예: 동반성장지수 결과 "A사 최우수" ↔ "B사 최우수", 한국ESG기준원 ESG 등급 "A사 통합 A+" ↔ "B사 A등급",
   한 번의 담합 제재에서 "A증권 과징금" ↔ "B증권 과징금")
- 같은 회사들 사이의 같은 거래(기업결합·인수합병·주식교환)는 진행 단계가 달라도 true
  (예: 결합 신고·심사 지연·관련 규제 논란·임원 사의·승인 또는 불허 결정·주가 반응·불복 소송)
- 길게 이어지는 한 사건(경영권 분쟁, 한 회사의 연속 제재 절차)의 단계별 기사도 true
다른 사건(false):
- 같은 회사라도 다른 일(예: 과징금 처분 ↔ 조사 거부 소송, 실적 발표 ↔ 제재, 지배구조 ↔ 상생 활동)
- 서로 다른 주체가 각자 따로 한 일(예: 각 회사가 따로 연 협력사 행사·협약, 서로 다른 지자체의 비슷한 정책)
- 같은 분야라도 다른 발표·다른 법안·다른 처분(예: 기업결합 승인 ↔ 경영권 분쟁)
- 카드에 섞인 한두 개 제목이 아니라 대부분의 제목을 보고 판단할 것
- 헷갈리면 false

JSON 배열로만 답할 것: [{{"id": 1, "same": true}}]
"""
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"response_mime_type": "application/json", "thinkingConfig": {"thinkingLevel": "low"}}}
    try:
        res = post_gemini_with_retry(url, payload)
        if res.status_code != 200:
            print(f"[이슈 자동 합치기 - Gemini 오류] {res.status_code}")
            return set()
        raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip().strip("`")
        if raw.startswith("json"):
            raw = raw[4:]
        valid = {p["id"] for p in pairs}
        return {r["id"] for r in json.loads(raw)
                if isinstance(r, dict) and r.get("id") in valid and r.get("same") is True}
    except Exception as e:
        print(f"[이슈 자동 합치기 - 예외, 이번엔 건너뜀] {e}")
        return set()


def _load_rejected_pairs():
    """{(이슈1, 이슈2) 정렬: {이슈: 그때 기사 수}} - 같은 판정 기준으로 최근에 '다른 사건'이라 답한 쌍."""
    if not os.path.exists(ISSUE_AUTO_MERGE_LOG_PATH):
        return {}
    try:
        d = pd.read_csv(ISSUE_AUTO_MERGE_LOG_PATH, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception as e:
        print(f"[이슈 자동 합치기 - 판정 기록 읽기 예외, 캐시 없이 진행] {e}")
        return {}
    if "판정기준" not in d.columns:
        return {}
    cutoff = (datetime.now(KST) - timedelta(days=ISSUE_AUTO_MERGE_RECHECK_DAYS)).strftime("%Y-%m-%d %H:%M")
    d = d[(d["판정기준"] == ISSUE_AUTO_MERGE_JUDGE_VERSION) & (d["Gemini 판정"] == "다른 사건")
          & (d["실행일시"] >= cutoff)].sort_values("실행일시")
    out = {}
    for _, r in d.iterrows():  # 뒤(최근) 판정이 앞을 덮는다
        try:
            na, nb = int(float(r["A기사수"] or 0)), int(float(r["B기사수"] or 0))
        except ValueError:
            continue
        out[tuple(sorted((r["이슈A"], r["이슈B"])))] = {r["이슈A"]: na, r["이슈B"]: nb}
    return out


def _grew_since(prev, a, b, counts):
    add, ratio = ISSUE_AUTO_MERGE_RECHECK_GROWTH
    for x in (a, b):
        before, now = prev.get(x, 0), counts.get(x, 0)
        if now - before > max(add, before * ratio):
            return True
    return False


ISSUE_DEAL_WORDS = re.compile(r"결합|인수|합병|빅딜|주식교환|M&A")
ISSUE_DEAL_STRIP = re.compile(r"및|기업결합|인수합병|결합심사|결합|인수|합병|빅딜|주식교환|심사|승인|추진|논란|연기|지연|불허|무산|M&A")
ISSUE_DEAL_SUFFIX = re.compile(r"파이낸셜|홀딩스|지주|그룹|주식회사")
ISSUE_DEAL_KEY_MIN = 5   # "삼성전자 인수합병"처럼 당사자 하나뿐인 이름은 묶지 않는다


def issue_name_key(name):
    """이름만 보고 같은 이슈로 볼 열쇠(2026-12-31). Gemini가 띄어쓰기·회사 표기만 다르게 지은 이름
    ("네이버두나무 기업결합"·"네이버파이낸셜 두나무 결합"·"네이버 두나무 인수")이 따로 카드가 되고,
    자동 합치기도 '다른 사건'으로 판정해 네이버·두나무 기사가 15개 카드로 흩어졌다.
    - 기업결합·인수·합병 이름: 거래 단어·진행 단어(심사·지연·논란 등)와 회사 꼬리(파이낸셜·홀딩스 등)를 빼고
      남은 당사자 글자가 같으면 같은 거래로 본다.
    - 그 밖의 이름: 띄어쓰기·문장부호만 다를 때만 같다("한미약품 경영권분쟁" = "한미약품 경영권 분쟁").
    빈 문자열이면 이름으로는 묶지 않는다."""
    k = re.sub(r"[^가-힣A-Za-z0-9&]", "", str(name or ""))
    if ISSUE_DEAL_WORDS.search(k):
        k = ISSUE_DEAL_SUFFIX.sub("", ISSUE_DEAL_STRIP.sub("", k))
        return "거래:" + k if len(k) >= ISSUE_DEAL_KEY_MIN else ""
    return k if len(k) >= 4 else ""


def plan_issue_merges(names, cents, titles_by_issue, counts, protected):
    """같은 사건으로 확인된 이슈 쌍을 합칠 계획 {없앨 이슈: 남길 이슈}과 기록 행을 돌려준다.
    protected: 사람이 정정(config/news_overrides.csv)에 쓴 이슈 이름. 정정은 실행마다 다시 적용되므로
    그 이름을 없애면 정정 대상 기사가 매번 도로 갈라진다 - 그런 이름은 남기는 쪽으로만 쓰고,
    둘 다 정정 이름이면 합치지 않는다.
    이름 열쇠(issue_name_key)가 같은 이슈는 Gemini에 묻지 않고 먼저 합친다(한도가 없어도 돈다)."""
    import numpy as np
    parent = {}

    def find(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    def keep_rank(x):  # 정정 이름 > 기사 많은 쪽
        return (x in protected, counts.get(x, 0))

    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    log = []
    by_key = {}
    for n in names:
        k = issue_name_key(n)
        if k:
            by_key.setdefault(k, []).append(n)
    for k, group in by_key.items():
        group = sorted(set(group), key=keep_rank, reverse=True)
        for other in group[1:]:
            ra, rb = find(group[0]), find(other)
            if ra == rb:
                continue
            if ra in protected and rb in protected:
                merged = "건너뜀(둘 다 정정 이름)"
            else:
                keep, drop = (ra, rb) if keep_rank(ra) >= keep_rank(rb) else (rb, ra)
                parent[drop] = keep
                merged = f"합침 → {keep}"
            log.append((now, group[0], other, "", counts.get(group[0], 0), counts.get(other, 0), "이름 같음", merged,
                        " / ".join((titles_by_issue.get(group[0]) or [])[:2]),
                        " / ".join((titles_by_issue.get(other) or [])[:2]), ISSUE_AUTO_MERGE_JUDGE_VERSION))
    if log:
        print(f"[이슈 자동 합치기] 이름만 다른 이슈 {len(log)}쌍을 Gemini 없이 합침")

    if not GEMINI_API_KEY or len(cents) < 2:
        return {x: find(x) for x in parent}, log
    if gemini_daily_exhausted() or GEMINI_OVERLOAD["waited"] >= ISSUE_AUTO_MERGE_SKIP_WAITED:
        print(f"[이슈 자동 합치기] Gemini 한도 소진·장애(503 대기 {GEMINI_OVERLOAD['waited']}초)로 이번엔 건너뜀")
        return {x: find(x) for x in parent}, log
    C = np.vstack(cents)
    sim = C @ C.T
    iu = np.triu_indices(len(names), 1)
    order = np.argsort(-sim[iu])
    rejected = _load_rejected_pairs()
    pairs, seen, reused = [], set(), 0
    for k in order:
        i, j = int(iu[0][k]), int(iu[1][k])
        s = float(sim[i, j])
        if s < ISSUE_AUTO_MERGE_MIN_SIM or len(pairs) >= ISSUE_AUTO_MERGE_MAX_PAIRS:
            break
        a, b = names[i], names[j]
        if a == b or (a, b) in seen or (a in protected and b in protected) or find(a) == find(b):
            continue
        if not titles_by_issue.get(a) or not titles_by_issue.get(b):
            continue
        prev = rejected.get(tuple(sorted((a, b))))
        if prev is not None and not _grew_since(prev, a, b, counts):
            reused += 1
            continue
        seen.add((a, b))
        pairs.append({"id": len(pairs) + 1, "a": a, "b": b, "sim": round(s, 3),
                      "a_titles": titles_by_issue[a][:ISSUE_AUTO_MERGE_TITLES],
                      "b_titles": titles_by_issue[b][:ISSUE_AUTO_MERGE_TITLES]})
    if reused:
        print(f"[이슈 자동 합치기] 최근 '다른 사건' 판정 재사용 {reused}쌍(다시 안 물음), 새로 물을 쌍 {len(pairs)}개")
    if not pairs:
        return {x: find(x) for x in parent}, log
    same = set()
    for start in range(0, len(pairs), ISSUE_AUTO_MERGE_PAIRS_PER_CALL):
        same |= judge_same_event_with_gemini(pairs[start:start + ISSUE_AUTO_MERGE_PAIRS_PER_CALL])

    for p in pairs:
        ra, rb = find(p["a"]), find(p["b"])
        verdict = p["id"] in same
        merged = ""
        if verdict and ra != rb:
            if ra in protected and rb in protected:
                merged = "건너뜀(둘 다 정정 이름)"
            else:
                keep, drop = (ra, rb) if keep_rank(ra) >= keep_rank(rb) else (rb, ra)
                parent[drop] = keep
                merged = f"합침 → {keep}"
        log.append((now, p["a"], p["b"], p["sim"], counts.get(p["a"], 0), counts.get(p["b"], 0),
                    "같은 사건" if verdict else "다른 사건", merged,
                    " / ".join(p["a_titles"][:2]), " / ".join(p["b_titles"][:2]), ISSUE_AUTO_MERGE_JUDGE_VERSION))
    plan = {x: find(x) for x in parent}
    return plan, log


def _save_issue_auto_merge_log(log):
    try:
        new = pd.DataFrame(log, columns=["실행일시", "이슈A", "이슈B", "중심 유사도", "A기사수", "B기사수",
                                         "Gemini 판정", "결과", "A제목 예시", "B제목 예시", "판정기준"])
        if os.path.exists(ISSUE_AUTO_MERGE_LOG_PATH):
            new = pd.concat([pd.read_csv(ISSUE_AUTO_MERGE_LOG_PATH, encoding="utf-8-sig"), new], ignore_index=True)
        cutoff = (datetime.now(KST) - timedelta(days=ISSUE_AUTO_MERGE_LOG_DAYS)).strftime("%Y-%m-%d")
        new[new["실행일시"].astype(str) >= cutoff].to_csv(ISSUE_AUTO_MERGE_LOG_PATH, index=False, encoding="utf-8-sig")
    except Exception as e:
        print(f"[이슈 자동 합치기 기록 예외 - 건너뜀] {e}")


def assign_issues_by_embedding(new_items, model, history_file=paths.NEWS_LIST):
    """new_items: [{"link", "title", "description", "group_title", "score", "ts"}].
    {기사링크: 이슈명}을 돌려준다. 임베딩을 못 쓰면 None(호출한 쪽이 기존 방식으로 처리).

    점수가 높은 기사부터 차례로, 최근 이슈(그 이슈 기사 벡터들의 평균)나 이번에 먼저 붙은
    묶음 중 가장 비슷한 것과 유사도가 기준 이상이면 그 이슈명을 쓰고, 아니면 Gemini가 붙인
    이름으로 새 묶음을 만든다. 점수 순이라 새 묶음 이름은 그 사건에서 가장 관련도 높은 기사 것이 된다."""
    import numpy as np
    if not new_items or not model:
        EMBED_LAST_RESULT["text"] = "대상 없음"
        return None
    cache = _load_embed_cache()

    hist = pd.DataFrame()
    if os.path.exists(history_file):
        try:
            hist = pd.read_csv(history_file, usecols=lambda c: c in {"수집일자", "대표이슈", "제목", "AI요약", "중요도",
                                                                         "논조", "기사링크", "언급기업"},
                               encoding="utf-8-sig")
            cutoff = (datetime.now(KST) - timedelta(days=EMBED_RECENT_ISSUE_DAYS)).strftime("%Y-%m-%d")
            hist = hist[(hist["수집일자"].astype(str) >= cutoff) & hist["대표이슈"].notna()
                        & ~hist["대표이슈"].isin(ERROR_ISSUE_TITLES) & (hist["논조"] != "판단 실패")]
            hist["중요도"] = pd.to_numeric(hist["중요도"], errors="coerce").fillna(0)
            # 화면에 나오는 이슈(최고점 6점 이상)만 후보로 삼는다
            hist = hist[hist.groupby("대표이슈")["중요도"].transform("max") >= 6]
        except Exception as e:
            print(f"[임베딩 묶기 - 최근 이슈 읽기 예외, 이번 기사끼리만 묶음] {e}")
            hist = pd.DataFrame()

    # (기사링크, 텍스트, 수집일자). 예산이 모자라면 앞에서부터 쓰도록
    # 7점 이상 새 기사 → 빠진 이슈 대표 벡터 → 6점 새 기사 순으로 놓는다(embed_budget_for_run 참고).
    new_hi, new_lo, rep_embed = [], [], []
    items = sorted(new_items, key=lambda x: -x["score"])
    # 같은 유사 제목 묶음(group_key)에서는 점수가 가장 높은 기사 한 건만 임베딩한다
    seen_keys, group_rep = set(), {}
    for x in items:
        key = x.get("group_key", x["link"])
        if key in group_rep:
            continue
        group_rep[key] = x["link"]
        if x["link"] not in cache and key not in seen_keys:
            (new_hi if x["score"] >= EMBED_PRIORITY_SCORE else new_lo).append(
                (x["link"], f"{x['title']} {x['description']}".strip(), x["ts"]))
        seen_keys.add(key)

    # 캐시에 벡터가 하나도 없는 최근 이슈(최고점 7점 이상)는 대표 기사(최고점·최신) 하나만 임베딩해 채운다.
    if not hist.empty:
        cached_issue = hist[hist["기사링크"].isin(cache)]["대표이슈"].unique()
        missing = hist[~hist["대표이슈"].isin(cached_issue)]
        missing = missing[missing.groupby("대표이슈")["중요도"].transform("max") >= EMBED_PRIORITY_SCORE]
        reps = missing.sort_values(["중요도", "수집일자"]).groupby("대표이슈").tail(1)
        for _, r in reps.sort_values("수집일자", ascending=False).head(EMBED_MAX_REPS_PER_RUN).iterrows():
            summary = r["AI요약"] if isinstance(r["AI요약"], str) else ""
            rep_embed.append((r["기사링크"], f"{r['제목']} {summary}".strip(), str(r["수집일자"])))

    to_embed = new_hi + rep_embed + new_lo
    budget, used_today = embed_budget_for_run()
    deferred = 0
    if budget is not None and len(to_embed) > budget:
        deferred = len(to_embed) - budget
        to_embed = to_embed[:budget]
    budget_text = "" if budget is None else f"예산 {budget}건(이번 한도 하루 앞서 {used_today}건 사용), 예산 밖으로 미룸 {deferred}건, "
    print(f"[임베딩 예산] {budget_text or '예산 없음'} 7점 이상 {len(new_hi)}건, 대표 벡터 {len(rep_embed)}건, 6점 {len(new_lo)}건")

    vectors = embed_texts([t for _, t, _ in to_embed], model) if to_embed else []
    failed = sum(v is None for v in vectors)
    for (link, _, ts), v in zip(to_embed, vectors):
        if v is not None:
            vec = np.asarray(v, dtype=float)
            cache[link] = (vec / np.linalg.norm(vec), ts)
    for x in items:  # 대표 기사의 벡터를 같은 묶음 기사에 나눠 준다
        rep_link = group_rep.get(x.get("group_key", x["link"]), x["link"])
        if x["link"] not in cache and rep_link in cache:
            cache[x["link"]] = (cache[rep_link][0], x["ts"])
    _save_embed_cache(cache)
    # 벡터가 없는 기사(임베딩 실패)는 빼고 진행한다 - 그 기사들만 이슈명 병합으로 처리된다
    skipped = [x for x in items if x["link"] not in cache]
    items = [x for x in items if x["link"] in cache]
    if not items:
        EMBED_LAST_RESULT["text"] = f"실패({budget_text}임베딩 {failed}/{len(to_embed)}건 실패) -> 기존 방식"
        print(f"[임베딩 묶기 실패 - 기존 이슈명 병합으로 처리] {EMBED_LAST_RESULT['text']}")
        return None

    names, sums, anchors, grams, gram_n, dominants = [], [], [], [], [], []
    if not hist.empty:
        for issue, g in hist[hist["기사링크"].isin(cache)].sort_values("수집일자").groupby("대표이슈"):
            names.append(issue)
            sums.append(np.sum([cache[l][0] for l in g["기사링크"]], axis=0))
            # 가장 먼저 수집된 기사 + 가장 최근에 붙은 기사 EMBED_ANCHOR_RECENT건(EMBED_ANCHOR_RECENT 주석)
            anchor_links = [g["기사링크"].iloc[0]] + [l for l in g["기사링크"].iloc[1:].tail(EMBED_ANCHOR_RECENT)]
            anchors.append([cache[l][0] for l in dict.fromkeys(anchor_links)])
            first = g["제목"].drop_duplicates().head(EMBED_TITLE_GRAM_TITLES)
            grams.append(set().union(*[_title_bigrams(x) for x in first]))
            gram_n.append(len(first))
            dominants.append(_dominant_company([_split_companies(c) for c in g.get("언급기업", pd.Series(dtype=str))]))
    n_recent = len(names)
    cents = [s / np.linalg.norm(s) for s in sums]
    mapping, attached, created, blocked, blocked_text, log = {}, 0, 0, 0, 0, []
    blocked_company = 0
    for x in items:
        v = cache[x["link"]][0]
        xg = _title_bigrams(x["title"])
        best_i, best_sim, best_anchor, best_overlap, near_miss, text_miss = -1, -1.0, 0.0, 0.0, False, False
        company_miss = False
        x_companies = x.get("companies") or []
        for i, c in enumerate(cents):
            sim = float(np.dot(v, c))
            if sim < EMBED_GROUP_THRESHOLD or sim <= best_sim:
                continue
            anchor_sim = max(float(np.dot(v, a)) for a in anchors[i])
            if anchor_sim < EMBED_ANCHOR_MIN:
                near_miss = True  # 중심과는 가깝지만 출발점과 너무 다름 - 번짐으로 보고 막는다
                continue
            shared = len(xg & grams[i])
            overlap = shared / max(len(xg), 1)
            need = next((o for lim, o in EMBED_BORDERLINE_OVERLAP if sim < lim), EMBED_TITLE_OVERLAP_MIN)
            if overlap < need or shared < EMBED_TITLE_OVERLAP_MIN_GRAMS:
                text_miss = True  # 벡터는 가깝다는데 제목 글자가 거의 안 겹침 - 다른 사건으로 보고 막는다
                continue
            if sim < EMBED_OTHER_COMPANY_MIN and _company_mismatch(dominants[i], x_companies, x["title"]):
                company_miss = True  # 한 회사 이슈에 다른 회사 기사 - 유사도가 아주 높을 때만 붙인다
                continue
            best_i, best_sim, best_anchor, best_overlap = i, sim, anchor_sim, overlap
        if best_i >= 0:
            mapping[x["link"]] = names[best_i]
            sums[best_i] = sums[best_i] + v
            cents[best_i] = sums[best_i] / np.linalg.norm(sums[best_i])
            # 이슈의 비교용 제목 글자는 처음 EMBED_TITLE_GRAM_TITLES개 제목까지만 늘린다. 붙는 기사마다
            # 늘리면 한 번 잘못 붙은 기사의 글자로 다음 기사가 또 붙어, 다른 사건이 줄줄이 따라 들어온다
            # (11/03 공시 과태료 기사 약 60건이 이렇게 '공정위 과징금 패소 논란'에 붙었다).
            # 기존 이슈는 아예 늘리지 않는다. 최근 3일 제목이 10개 미만인 이슈는 위 상한이 안 걸려서,
            # 11/06 12:01 독과점 기사 24건이 첫 기사의 글자를 타고 '공공공사 입찰담합'에 줄줄이 붙었다.
            if best_i >= n_recent and gram_n[best_i] < EMBED_TITLE_GRAM_TITLES:
                grams[best_i] |= xg
                gram_n[best_i] += 1
            attached += best_i < n_recent
            log.append((x["ts"], x["link"], x["title"], names[best_i],
                        "기존 이슈에 붙음" if best_i < n_recent else "이번 묶음에 붙음",
                        round(best_sim, 3), round(best_anchor, 3), round(best_overlap, 3)))
        else:
            blocked += near_miss
            blocked_text += text_miss and not near_miss
            blocked_company += company_miss  # 다른 막음 이유와 겹쳐도 센다(기록의 "(다른 회사)" 표시와 같은 기준)
            names.append(x["group_title"])
            sums.append(v.copy())
            cents.append(v.copy())
            anchors.append([v.copy()])
            grams.append(set(xg))
            gram_n.append(1)
            dominants.append(x_companies[0] if len(x_companies) == 1 else "")
            mapping[x["link"]] = x["group_title"]
            created += 1
            log.append((x["ts"], x["link"], x["title"], x["group_title"],
                        "새 묶음" + (" (번짐 방지)" if near_miss else "") + (" (제목 겹침 부족)" if text_miss else "")
                        + (" (다른 회사)" if company_miss else ""),
                        "", "", ""))
    _save_attach_log(log)
    counts = hist["대표이슈"].value_counts().to_dict() if not hist.empty else {}
    for issue in mapping.values():
        counts[issue] = counts.get(issue, 0) + 1
    _save_issue_merge_candidates(names, cents, [a[0] for a in anchors], grams, counts)

    # 이슈 자동 합치기 - 이슈별 제목(이번에 붙은 기사 먼저, 그다음 최근 기사)으로 Gemini가 같은 사건인지 확인
    titles_by_issue = defaultdict(list)
    for x in items:
        if x["link"] in mapping and x["title"] not in titles_by_issue[mapping[x["link"]]]:
            titles_by_issue[mapping[x["link"]]].append(x["title"])
    if not hist.empty:
        for _, r in hist.sort_values("수집일자", ascending=False).iterrows():
            t = titles_by_issue[r["대표이슈"]]
            if len(t) < ISSUE_AUTO_MERGE_TITLES and isinstance(r["제목"], str) and r["제목"] not in t:
                t.append(r["제목"])
    relabel, _ = load_news_overrides()
    plan, merge_log = plan_issue_merges(names, cents, titles_by_issue, counts, set(relabel.values()))
    if merge_log:
        _save_issue_auto_merge_log(merge_log)
    if plan:
        ISSUE_MERGES.update(plan)
        mapping = {link: plan.get(issue, issue) for link, issue in mapping.items()}
        for drop, keep in plan.items():
            print(f"[이슈 자동 합치기] '{drop}' → '{keep}'")
    if merge_log:
        print(f"[이슈 자동 합치기] 후보 {len(merge_log)}쌍 확인, {len(plan)}개 이슈 합침")
    EMBED_LAST_RESULT["text"] = (f"{'일부 성공' if skipped else '성공'}(대상 {len(items) + len(skipped)}건, {budget_text}"
                                 f"새로 임베딩 {len(to_embed)}건 중 실패 {failed}건, 최근 이슈 {n_recent}개와 비교, "
                                 f"기존 이슈에 붙음 {attached}건, 새 묶음 {created}개, 번짐 방지로 막음 {blocked}건, "
                                 f"제목 겹침 부족으로 막음 {blocked_text}건, 다른 회사로 막음 {blocked_company}건(다른 이유와 겹침 포함), "
                                 f"기존 방식으로 넘김 {len(skipped)}건)")
    print(f"[임베딩 묶기] 모델 {model} - {EMBED_LAST_RESULT['text']}")
    return mapping


def apply_issue_merge(df, new_links=None):
    """저장 직전에 대표이슈를 한 번 더 병합한다. 병합 판정은 전체 데이터(과거 행 포함)를
    보고 하지만, 이름을 바꾸는 건 이번 실행에 새로 들어온 기사(new_links)만이다.
    통합 이름은 항상 먼저 등장한 이름이라, 어제 "쿠팡 공정위 조사"로 저장된 기사에
    오늘 "쿠팡 공정위 조사 거부"로 잡힌 기사가 붙는 방식으로 합쳐진다.

    과거 행은 고정한다(2026-10-15): 예전엔 과거 행까지 다시 묶다 보니, 규칙이 바뀌거나
    새 기사가 들어올 때마다 며칠 전 기사의 이슈명이 바뀌었다(실측: 10/14 기사 99건이
    8월 쿠팡 이슈로 끌려감, 10/12 '우아한형제들 국정감사'가 다른 이슈로 바뀜). 과거 기사를
    고쳐야 하면 config/news_overrides.csv로만 고친다. new_links가 None이면 전체에 적용한다."""
    if "대표이슈" not in df.columns or df.empty:
        return df
    target = df["기사링크"].isin(new_links) if new_links is not None else pd.Series(True, index=df.index)

    def relabel(mapping):
        df.loc[target, "대표이슈"] = df.loc[target, "대표이슈"].map(lambda t: mapping.get(t, t))

    try:
        order = pd.to_datetime(df["수집일자"], format="%Y-%m-%d %H:%M", errors="coerce")
        dated = df.assign(_dt=order)
        first_seen = dated.groupby("대표이슈")["_dt"].min().sort_values()
        # 새 기사는 최근 며칠 안에 기사가 있었던 이슈에만 붙인다. 이 제한이 없어서 10/20
        # 세라젬 승계 기사가 '지분 승계'·'경영권 승계' 단어만 겹친 8월 '원림 지분 승계 재편',
        # '가족기업 경영권 승계' 이슈에 붙었다(임베딩이 하루 한도로 실패해 이 방식으로 처리된 날).
        last_seen = dated.groupby("대표이슈")["_dt"].max()
        recent_cutoff = order.max() - pd.Timedelta(days=EMBED_RECENT_ISSUE_DAYS)
        recent = set(last_seen[last_seen >= recent_cutoff].index)
        # 당사자(첫 단어)가 다른 이슈끼리 붙이는 교차 뿌리 병합도 끈다 - 같은 사건이 갈리는
        # 것보다, 다른 회사 이슈에 붙어 버리는 쪽이 훨씬 해롭다(원림·강덕영·현장조사 사례).
        # 표현이 다른 같은 사건은 임베딩 묶기가 맡는다.
        mapping = build_issue_merge_mapping([
            t for t in first_seen.index
            if isinstance(t, str) and t.strip() and t not in ERROR_ISSUE_TITLES and t in recent
        ], allow_cross_root=False)
        new_issues = set(df.loc[target, "대표이슈"].dropna())
        changed = {k: v for k, v in mapping.items() if k != v and k in new_issues}
        if changed:
            print(f"[이슈 자동 병합] {len(changed)}건: " + ", ".join(f"{k} -> {v}" for k, v in list(changed.items())[:10]))
            relabel(changed)

        # 이슈명 토큰만으로 못 잡는 "같은 회사, 완전히 다른 어휘로 쓰인 같은 사건"을
        # 소속 기사들의 핵심 어휘 겹침으로 한 번 더 병합한다(대한항공 5분할 실사례로 검증).
        article_mapping = build_article_vocab_merge_mapping(df)
        new_issues = set(df.loc[target, "대표이슈"].dropna())
        article_changed = {k: v for k, v in article_mapping.items() if k != v and k in new_issues}
        if article_changed:
            print(f"[이슈 자동 병합 - 기사어휘] {len(article_changed)}건: "
                  + ", ".join(f"{k} -> {v}" for k, v in list(article_changed.items())[:10]))
            relabel(article_changed)
    except Exception as e:
        print(f"[이슈 자동 병합 예외] {e}")
    return df


# 클러스터링 품질 안전장치.
# Gemini가 컨디션이 나쁜 날 관련 없는 기사들을 "기업동향"/"지배구조 개편" 같은 거대 일반
# 바구니에 쓸어담는 사고가 반복됐다(정상 이슈는 하루 2~3건인데 이런 바구니는 수십~수백 건).
#
# [2026-09-01] 처음엔 이 기준(하루 15건 초과)에 걸리면 그 이슈의 기사를 이번 실행에서
# 저장하지 않았는데, "고려아연 분쟁"/"한화 KAI 인수"처럼 실제로 언론이 크게 다룬
# 진짜 대형 이슈도 하루 60~100건씩 나올 수 있어서 이 기준에 계속 걸려 며칠째
# 데이터가 빠지는 문제가 생겼다. 건수만으로는 "가짜 포괄 바구니"와 "진짜 초대형
# 이슈"를 구분할 수 없으므로, 이제는 건수로 저장을 막지 않는다 - 대신 계속 감지해서
# cluster_warnings.csv에 남기고 화면에 "!" 표시로만 알린다(데이터는 그대로 저장).
# 실제 포괄 바구니로 확인되면 위 GENERIC_ISSUE_TITLES_BLOCKLIST에 이름을 추가해
# 재사용을 막는 방식으로 대응한다.
CLUSTER_WARNINGS_PATH = paths.CLUSTER_WARNINGS
CLUSTER_WARNINGS_RETENTION_DAYS = 35  # 화면의 "최근 30일" 조회 범위보다 넉넉하게 보관
PER_ISSUE_MAX_ROWS_PER_DAY = 15   # 하루에 이슈 하나에 이만큼 몰리면 의심(정상 관측치는 2~3건)

# news_list.csv 보관 기간. 화면(generate_html.py)은 이거와 별개로 35일치만 잘라서
# 쓰므로, 이 값을 늘려도 사이트 속도/용량엔 영향이 없다 - 나중에 옛 기사를 찾아볼
# 수 있게 원본만 더 오래 갖고 있는 것. 다만 GitHub는 파일 하나에 100MB 제한이
# 있어서 무한정 늘리면 안 된다. 처음엔 30일=12.3MB로 보고 183일=74MB로 잡았지만,
# 2026-10-01 실측은 44일=25.5MB(하루 약 0.58MB)라 183일이면 약 106MB로 한도를 넘는다.
# 그래서 90일(약 52MB)로 줄였다 - 하루 분량이 1.5배로 늘어도 약 78MB라 여유가 있다.
# 이보다 오래된 기사는 아래 월별 아카이브로 넘어가 사라지지 않는다.
NEWS_LIST_RETENTION_DAYS = 90
# 화면 news.json의 최근 창(generate_html.py의 RECENT_DAYS_WINDOW)과 같아야 한다.
# 이 일수가 지난 기사는 보관 기간과 상관없이 바로 월별 아카이브에도 담는다.
ARCHIVE_AFTER_DAYS = 35

# news_list.csv에서 보관 기간(NEWS_LIST_RETENTION_DAYS)이 지나 빠지는 기사를 그냥 버리지 않고, 옛 기사 검색 기능이
# 쓸 수 있게 월별 JSON으로 영구 보관한다. 파일을 월 단위로 쪼개서 GitHub의 파일당
# 100MB 제한과 무관하게(한 달치는 15MB 안팎) 계속 쌓을 수 있다. 화면은 평소엔 이
# 파일들을 전혀 안 읽고, 사용자가 "옛 기사 검색"에서 그 달을 조회할 때만 해당
# 파일 하나를 불러온다.
NEWS_ARCHIVE_DIR = paths.NEWS_ARCHIVE_DIR


ARCHIVE_EXT = ".json.gz"


def _archive_path(month):
    return os.path.join(NEWS_ARCHIVE_DIR, f"{month}{ARCHIVE_EXT}")


def _read_archive_month(month):
    """월 파일을 읽는다. .json.gz가 기준이고, 예전 방식의 .json만 남아 있으면 그걸 읽는다.
    읽다가 실패하면 빈 목록으로 덮어써 버리지 않도록 예외를 그대로 올린다."""
    gz_path = _archive_path(month)
    legacy = os.path.join(NEWS_ARCHIVE_DIR, f"{month}.json")
    if os.path.exists(gz_path):
        with gzip.open(gz_path, "rb") as f:
            return json.loads(f.read().decode("utf-8"))
    if os.path.exists(legacy):
        with open(legacy, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def _is_nan(v):
    return isinstance(v, float) and v != v


def _clean_archive_rows(rows):
    """빈 칸이 NaN(float)으로 남은 값을 ""로 바꾼다. json.dumps는 NaN을 그대로 `NaN`으로
    적는데 이건 JSON 표준이 아니라 브라우저가 월 파일 전체를 못 읽는다(실측 2026-11-11:
    2026-08 498곳, 2026-09 9곳 - 9월 아카이브 검색이 "불러오지 못했습니다"로 실패).
    바뀐 값이 있으면 True를 돌려준다."""
    changed = False
    for item in rows:
        for k, v in item.items():
            if _is_nan(v):
                item[k] = ""
                changed = True
    return changed


def _write_archive_month(month, rows):
    """월별 아카이브를 .json.gz 하나로만 저장한다(화면도 이걸 그대로 받아 브라우저에서 푼다).
    mtime=0으로 고정해 같은 내용이면 같은 바이트가 되게 한다(불필요한 git diff 방지)."""
    _clean_archive_rows(rows)
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    with open(_archive_path(month), "wb") as f:
        f.write(gzip.compress(payload, compresslevel=9, mtime=0))
    legacy = os.path.join(NEWS_ARCHIVE_DIR, f"{month}.json")
    if os.path.exists(legacy):
        os.remove(legacy)


def archive_expiring_news(expiring_df):
    """ARCHIVE_AFTER_DAYS보다 오래된 행들을 월별
    docs/archive/YYYY-MM.json.gz에 합쳐 저장한다(기사링크 기준 중복 제거).
    여러 번 실행해도 안전하도록(멱등) 기존 파일과 항상 합쳐쓴다."""
    os.makedirs(NEWS_ARCHIVE_DIR, exist_ok=True)
    # 예전에 NaN이 섞여 저장된 월 파일을 고쳐 쓴다(새 행이 안 붙는 지난달 파일도 고쳐지도록
    # 매 실행 확인한다 - 고칠 게 없으면 다시 쓰지 않는다).
    for fname in sorted(os.listdir(NEWS_ARCHIVE_DIR)):
        if fname.endswith(ARCHIVE_EXT):
            month = fname[:-len(ARCHIVE_EXT)]
            rows = _read_archive_month(month)
            if _clean_archive_rows(rows):
                _write_archive_month(month, rows)
                print(f"[뉴스 아카이브] {month}{ARCHIVE_EXT}의 NaN 값을 빈 칸으로 고쳐 저장")
    if expiring_df.empty:
        return
    df = expiring_df.copy()
    pub_dt = pd.to_datetime(df.get("발행일시"), format="%Y-%m-%d %H:%M", errors="coerce")
    collect_dt = pd.to_datetime(df["수집일자"], format="%Y-%m-%d %H:%M", errors="coerce")
    month_dt = pub_dt.fillna(collect_dt)
    df["_month"] = month_dt.dt.strftime("%Y-%m")
    df["_dt"] = collect_dt
    df["_pub_dt"] = pub_dt

    for month, group in df.groupby("_month"):
        if not month or month == "NaT":
            continue
        existing = _read_archive_month(month)
        existing_links = {item.get("link") for item in existing}
        # 이미 아카이브된 행은 미리 걸러 낸다(매 실행 35~90일치 전체를 다시 훑지 않도록)
        group = group[~group["기사링크"].fillna("").isin(existing_links)]
        added = 0
        for _, row in group.iterrows():
            link = row.get("기사링크", "") or ""
            if link in existing_links:
                continue
            existing_links.add(link)
            existing.append({
                "date": row["_dt"].strftime("%Y/%m/%d") if pd.notna(row["_dt"]) else "",
                "ts": row["_dt"].strftime("%Y-%m-%dT%H:%M:%S") if pd.notna(row["_dt"]) else None,
                "pub_ts": row["_pub_dt"].strftime("%Y-%m-%dT%H:%M:%S") if pd.notna(row["_pub_dt"]) else None,
                "category": row.get("분야", "") or "",
                "issue": row.get("대표이슈", "") or "",
                "title": row.get("제목", "") or "",
                "press": row.get("언론사", "") or "",
                "summary": row.get("AI요약", "") or "",
                "sentiment": row.get("논조", "") or "",
                "importance": int(row["중요도"]) if pd.notna(row.get("중요도")) else 5,
                "link": link,
            })
            added += 1
        if added == 0:
            continue
        existing.sort(key=lambda x: x.get("ts") or "")
        _write_archive_month(month, existing)
        print(f"[뉴스 아카이브] {month}{ARCHIVE_EXT}에 {added}건 추가 (누적 {len(existing)}건)")

    # 예전 방식(.json)으로만 남은 달은 .json.gz로 옮기고 .json은 지운다
    for fname in os.listdir(NEWS_ARCHIVE_DIR):
        if fname.endswith(".json") and fname != "index.json":
            month = fname[:-5]
            if os.path.exists(_archive_path(month)):
                os.remove(os.path.join(NEWS_ARCHIVE_DIR, fname))
            else:
                _write_archive_month(month, _read_archive_month(month))

    months = sorted(f[:-len(ARCHIVE_EXT)] for f in os.listdir(NEWS_ARCHIVE_DIR) if f.endswith(ARCHIVE_EXT))
    with open(os.path.join(NEWS_ARCHIVE_DIR, "index.json"), "w", encoding="utf-8") as f:
        json.dump(months, f)


# 사람이 확인한 기사별 정정(이슈명 변경·삭제). news_list.csv·아카이브는 수집 봇이 계속 고쳐 쓰므로
# 직접 고치지 않고, 정정 내역만 이 작은 파일에 적어 두고 GitHub Actions가 매 실행마다 반영한다. 한 번 반영돼도 지우지 않는다 -
# 지운 기사가 네이버 24시간 창에서 다시 수집되거나, 정정한 기사가 다시 분석돼도 계속 적용된다.
#   기사링크: 대상 기사 / 조치: "이슈변경" 또는 "삭제" / 새이슈: 이슈변경일 때 바꿀 이슈명
NEWS_OVERRIDES_PATH = paths.NEWS_OVERRIDES


def load_news_overrides():
    """{기사링크: 새이슈} (이슈변경)와 {삭제할 기사링크} 집합을 돌려준다."""
    if not os.path.exists(NEWS_OVERRIDES_PATH):
        return {}, set()
    try:
        odf = pd.read_csv(NEWS_OVERRIDES_PATH, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception as e:
        print(f"[기사 정정 목록 읽기 예외 - 이번엔 건너뜀] {e}")
        return {}, set()
    relabel = {r["기사링크"]: r["새이슈"] for _, r in odf.iterrows() if r["조치"] == "이슈변경" and r["새이슈"]}
    delete = {r["기사링크"] for _, r in odf.iterrows() if r["조치"] == "삭제"}
    return relabel, delete


def load_news_score_overrides():
    """{기사링크: 중요도}. 조치 "중요도"인 줄의 새이슈 칸에 숫자를 적는다(2026-11-18, 이미 저장된
    홍보성 기사의 점수를 내려 화면에서 빼되 검색에는 남기려고)."""
    if not os.path.exists(NEWS_OVERRIDES_PATH):
        return {}
    try:
        odf = pd.read_csv(NEWS_OVERRIDES_PATH, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception:
        return {}
    out = {}
    for _, r in odf.iterrows():
        if r["조치"] == "중요도" and r["새이슈"].strip().isdigit():
            out[r["기사링크"]] = int(r["새이슈"])
    return out


def load_news_summary_overrides():
    """{기사링크: 요약}. 조치 "요약"인 줄의 새이슈 칸에 카드 요약 문장을 적는다(2026-12-10, Gemini가 발췌문을 섞어
    틀리게 쓴 요약을 손으로 바로잡으려고). 요약에 쉼표가 있으면 따옴표로 감싼다."""
    if not os.path.exists(NEWS_OVERRIDES_PATH):
        return {}
    try:
        odf = pd.read_csv(NEWS_OVERRIDES_PATH, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception:
        return {}
    return {r["기사링크"]: r["새이슈"].strip() for _, r in odf.iterrows() if r["조치"] == "요약" and r["새이슈"].strip()}


def apply_news_overrides(df):
    relabel, delete = load_news_overrides()
    scores = load_news_score_overrides()
    summaries = load_news_summary_overrides()
    if not relabel and not delete and not scores and not summaries:
        return df
    links = df["기사링크"].fillna("")
    removed = links.isin(delete)
    df = df[~removed].copy()
    hit = df["기사링크"].isin(relabel)
    changed = hit & (df["대표이슈"] != df["기사링크"].map(relabel))
    df.loc[hit, "대표이슈"] = df.loc[hit, "기사링크"].map(relabel)
    shit = df["기사링크"].isin(scores)
    if shit.any():
        new_scores = df.loc[shit, "기사링크"].map(scores)
        scored = int((pd.to_numeric(df.loc[shit, "중요도"], errors="coerce") != new_scores).sum())
        df.loc[shit, "중요도"] = new_scores
    else:
        scored = 0
    summarized = 0
    if summaries and "AI요약" in df.columns:
        sm = df["기사링크"].isin(summaries)
        if sm.any():
            new_sum = df.loc[sm, "기사링크"].map(summaries)
            summarized = int((df.loc[sm, "AI요약"] != new_sum).sum())
            df.loc[sm, "AI요약"] = new_sum
    if removed.any() or changed.any() or scored or summarized:
        print(f"[기사 정정] 삭제 {removed.sum()}건, 이슈명 변경 {changed.sum()}건, 중요도 변경 {scored}건, 요약 변경 {summarized}건 반영")
    return df


def prune_archives():
    """이미 아카이브(docs/archive)로 옮겨진 기사 중 제외 대상(연합뉴스 포토 등)과 정정 목록의
    삭제 대상을 지운다. 바뀐 게 없는 달은 다시 쓰지 않는다(불필요한 git diff 방지)."""
    if not os.path.isdir(NEWS_ARCHIVE_DIR):
        return
    _, delete = load_news_overrides()
    for fname in sorted(os.listdir(NEWS_ARCHIVE_DIR)):
        if not fname.endswith(ARCHIVE_EXT):
            continue
        month = fname[:-len(ARCHIVE_EXT)]
        try:
            rows = _read_archive_month(month)
            kept = [r for r in rows if not is_excluded_link(r.get("link")) and r.get("link") not in delete]
            if len(kept) != len(rows):
                _write_archive_month(month, kept)
                print(f"[뉴스 아카이브 정리] {month}{ARCHIVE_EXT}에서 {len(rows) - len(kept)}건 삭제")
        except Exception as e:
            print(f"[뉴스 아카이브 정리 예외 - {month} 건너뜀] {e}")


def find_cluster_warnings(new_df):
    """이번 실행에서 비정상적으로 커진 이슈(대표이슈)를 찾아
    [{"issue": 이슈명, "category": 대표 분야, "count": 건수}] 로 반환한다."""
    try:
        analyzed = new_df[
            ~new_df["대표이슈"].isin(ERROR_ISSUE_TITLES)
            & (new_df["논조"] != "미분석")
            & new_df["대표이슈"].astype(str).str.strip().ne("")
        ]
        warnings = []
        for issue, group in analyzed.groupby("대표이슈"):
            if len(group) <= PER_ISSUE_MAX_ROWS_PER_DAY:
                continue
            mode = group["분야"].mode()
            category = mode.iloc[0] if not mode.empty else "기타"
            warnings.append({"issue": issue, "category": category, "count": len(group)})
        warnings.extend(find_summary_mismatch_warnings(analyzed))
        return warnings
    except Exception as e:
        print(f"[클러스터링 점검 예외 - 검사 건너뜀] {e}")
        return []


# 비슷한 제목 묶음은 대표 기사 1건의 요약을 나눠 쓰므로, 대표 기사가 엉뚱하게 분석되면
# 묶음 전체가 제목과 상관없는 요약을 달고 저장된다(실측 2026-10-14: 반도체대전 홍보 기사
# 15건이 전부 "동반성장지수 14년 연속 최우수 등급 획득" 요약). 같은 요약을 쓰는 기사들의
# 제목에 요약과 겹치는 단어가 거의 없으면 경고로 남긴다.
SUMMARY_MISMATCH_MIN_ROWS = 5       # 이만큼 이상 같은 요약을 나눠 쓸 때만 검사(작은 묶음은 피해도 작음)
SUMMARY_MISMATCH_MAX_MATCH_RATIO = 0.3  # 요약과 단어가 겹치는 제목이 이 비율 미만이면 경고
_TITLE_WORD = re.compile(r"[가-힣A-Za-z0-9]{2,}")


def _title_matches_summary(title, summary, ignore_words):
    summary = summary.replace(" ", "")  # "정년연장"(제목) vs "정년 연장"(요약) 같은 띄어쓰기 차이 무시
    for word in _TITLE_WORD.findall(str(title)):
        if word in ignore_words:
            continue
        # "SEDEX서"·"HBM4E도"처럼 조사가 붙은 단어도 잡기 위해 끝 글자를 뗀 형태도 본다
        if word in summary or (len(word) >= 3 and word[:-1] in summary):
            return True
    return False


def find_summary_mismatch_warnings(analyzed):
    warnings = []
    for summary, group in analyzed.groupby("AI요약"):
        if not isinstance(summary, str) or not summary.strip() or len(group) < SUMMARY_MISMATCH_MIN_ROWS:
            continue
        mode = group["분야"].mode()
        category = mode.iloc[0] if not mode.empty else "기타"
        if category == "인사":
            continue  # "[인사] 공정거래위원회"처럼 제목에 내용이 없는 게 정상인 분야
        issue = group["대표이슈"].mode().iloc[0]
        # 당사자(이슈명 첫 단어)나 기관명처럼 묶음 어디에나 나오는 단어는 근거로 치지 않는다
        # (반도체대전 사례: "삼성전자"만 겹치고 요약 내용은 제목과 무관했다)
        issue_tokens = _issue_tokens(issue)
        ignore_words = set(issue_tokens[:1]) | NON_SPECIFIC_ISSUE_WORDS
        matched = sum(_title_matches_summary(t, summary, ignore_words) for t in group["제목"])
        if matched / len(group) >= SUMMARY_MISMATCH_MAX_MATCH_RATIO:
            continue
        warnings.append({
            "issue": issue, "category": category,
            "count": len(group), "reason": "요약불일치",
        })
    return warnings


def save_cluster_warnings(warnings, today_str):
    """플래그된 이슈를 cluster_warnings.csv에 남긴다 - generate_html.py가 읽어서
    화면의 카테고리 칩 옆에 '!' 표시 + 마우스 오버 설명으로 노출한다."""
    date_str = today_str.split(" ")[0]
    rows = [{"날짜": date_str, "카테고리": w["category"], "이슈명": w["issue"], "건수": w["count"],
             "사유": w.get("reason", "몰림")} for w in warnings]
    new_wdf = pd.DataFrame(rows, columns=["날짜", "카테고리", "이슈명", "건수", "사유"])
    if os.path.exists(CLUSTER_WARNINGS_PATH) and os.path.getsize(CLUSTER_WARNINGS_PATH) > 0:
        try:
            old_wdf = drop_removed_categories(pd.read_csv(CLUSTER_WARNINGS_PATH), "카테고리")
            combined = pd.concat([old_wdf, new_wdf], ignore_index=True)
        except Exception:
            combined = new_wdf
    else:
        combined = new_wdf
    try:
        cutoff = (datetime.now(KST) - timedelta(days=CLUSTER_WARNINGS_RETENTION_DAYS)).strftime("%Y-%m-%d")
        combined = combined[combined["날짜"] >= cutoff]
    except Exception:
        pass
    combined.to_csv(CLUSTER_WARNINGS_PATH, index=False, encoding="utf-8-sig")


def save_and_merge_data(new_rows, file_name=paths.NEWS_LIST, embedded_links=None, drop_links=None):
    """drop_links: 기존 행에서 지울 기사링크(다시 분석해 관련도가 낮게 나온 실패 기사)."""
    columns = ["수집일자", "분야", "대표이슈", "제목", "언론사", "AI요약", "논조", "중요도", "기사링크", "발행일시", "언급기업"]
    new_df = pd.DataFrame(new_rows, columns=columns)

    cluster_warnings = find_cluster_warnings(new_df)
    if cluster_warnings:
        for w in cluster_warnings:
            if w.get("reason") == "요약불일치":
                print(f"[경고] 이슈 '{w['issue']}'({w['category']})의 기사 {w['count']}건이 제목과 맞지 않는 같은 "
                      f"요약을 나눠 쓰고 있습니다 - 묶음 대표 기사가 잘못 분석됐을 수 있으니 화면에서 확인하세요.")
                continue
            print(f"[경고] 이슈 '{w['issue']}'({w['category']})에 {w['count']}건이 몰려 클러스터링 이상이 "
                  f"의심됩니다 - 기사는 정상 저장하고, 화면엔 '!' 표시만 남깁니다. 실제 포괄 바구니로 "
                  f"확인되면 GENERIC_ISSUE_TITLES_BLOCKLIST에 이름을 추가하세요.")
        save_cluster_warnings(cluster_warnings, datetime.now(KST).strftime("%Y-%m-%d %H:%M"))

    if os.path.exists(file_name) and os.path.getsize(file_name) > 0:
        try:
            old_df = pd.read_csv(file_name)
            old_df = drop_removed_categories(old_df, "분야")
            if "중요도" not in old_df.columns:
                old_df["중요도"] = 5  # 구버전 데이터: 중요도 정보 없음 → 중간값으로 채움
            if "발행일시" not in old_df.columns:
                old_df["발행일시"] = ""  # 구버전 데이터: 발행 시각 미보존
            if drop_links:
                old_df = old_df[~(old_df["기사링크"].isin(drop_links) & (old_df["논조"] == "판단 실패"))]
            combined_df = pd.concat([old_df, new_df], ignore_index=True)
        except (pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError, KeyError, OSError) as e:
            # 기존 누적 CSV를 못 읽었는데 new_df만으로 덮어쓰면 과거 이력이 통째로 사라진다 - 저장하지 않고 중단
            raise RuntimeError(f"[저장 중단] 기존 {file_name}을 읽지 못해 덮어쓰지 않습니다: {e}") from e
    else: combined_df = new_df

    # 수집 단계에서 이미 빼지만, 예전에 저장된 행이 남아 있으면 여기서 함께 정리한다
    combined_df = combined_df[~combined_df["기사링크"].fillna("").map(is_excluded_link)]
    combined_df = apply_news_overrides(combined_df)
    prune_archives()

    combined_df["중요도"] = pd.to_numeric(combined_df["중요도"], errors="coerce").fillna(5).astype(int)
    # 같은 기사링크가 여러 번 저장된 경우, 실제 AI 분석된 행이 "미분석"(개발 모드 플레이스홀더) 행에 덮어써지지 않도록
    # 미분석 행을 먼저 정렬해서 최우선으로 밀어내고, 분석된 행 중에서는 최신 것이 남도록 한다
    combined_df["_priority"] = (combined_df["논조"] != "미분석").astype(int)
    combined_df = combined_df.sort_values("_priority", kind="stable").drop(columns=["_priority"])
    combined_df = combined_df.drop_duplicates(subset=["기사링크"], keep="last")
    try:
        combined_df["dt"] = pd.to_datetime(combined_df["수집일자"], format="%Y-%m-%d %H:%M", errors="coerce", utc=True)
        cutoff_date = pd.Timestamp.utcnow() - pd.Timedelta(days=NEWS_LIST_RETENTION_DAYS)
        # 화면(generate_html.py)은 최근 ARCHIVE_AFTER_DAYS일만 news.json에 담으므로, 그보다 오래된
        # 기사는 CSV에 남아 있어도 화면에도 아카이브에도 없으면 검색이 안 된다. 그래서 보관 기간을
        # 기다리지 않고 35일이 지나는 즉시 아카이브에 옮겨 담는다(링크 기준 멱등이라 매번 해도 안전).
        # 수집일자는 KST 문자열이라, generate_html과 같은 기준이 되도록 KST 현재 시각으로 자른다.
        now_kst = pd.Timestamp(datetime.now(KST).strftime("%Y-%m-%d %H:%M"), tz="UTC")
        # 하루(ARCHIVE_AFTER_DAYS-1) 겹치게 잡는다 - 07:12/07:47처럼 이 스크립트 없이 화면만 새로
        # 만드는 실행 사이에 news.json 창에서 빠진 기사가 아카이브에 아직 없는 공백을 막는다
        archive_cutoff = now_kst - pd.Timedelta(days=ARCHIVE_AFTER_DAYS - 1)
        to_archive = combined_df[(combined_df["dt"] < archive_cutoff) & (combined_df["논조"] != "미분석")]
        archive_ok = True
        if not to_archive.empty:
            try:
                archive_expiring_news(to_archive.drop(columns=["dt"]))
            except Exception as e:
                archive_ok = False
                print(f"[뉴스 아카이브 예외 - 이번엔 건너뜀, 보관 기간 지난 기사도 지우지 않음] {e}")
        # 아카이브에 못 옮겼는데 CSV에서 지우면 기사가 영구 손실되므로, 실패한 실행에선 지우지 않는다
        if archive_ok:
            combined_df = combined_df[combined_df["dt"] >= cutoff_date]
        combined_df = combined_df.drop(columns=["dt"])
    except Exception as e:
        print(f"[보관 기간 정리 예외 - 이번엔 건너뜀] {e}")
        combined_df = combined_df.drop(columns=["dt"], errors="ignore")

    # 임베딩으로 이슈가 정해진 기사도 이슈명 병합을 거친다. 처음엔 임베딩 결과를 덮어쓰지
    # 않으려고 뺐는데, 같은 사건을 두 각도로 쓴 기사들이 유사도 기준선 바로 아래로 갈리면
    # (11/02 '서울중수청 하도급법 위반 사업자 송치' 13건 / '서울중수청 하도급법 위반 송치' 11건)
    # 이름이 거의 같아도 합쳐 줄 단계가 없었다. 이슈명 병합은 이제 같은 당사자끼리·최근 3일
    # 이슈로만 붙이므로(교차 뿌리 병합 꺼짐) 임베딩 결과를 엉뚱하게 바꿀 위험이 작다.
    # 이번 실행에서 Gemini 확인으로 합친 이슈(plan_issue_merges)를 최근 기존 기사에도 반영한다
    if ISSUE_MERGES:
        recent = combined_df["수집일자"].astype(str) >= (datetime.now(KST) - timedelta(days=ISSUE_AUTO_MERGE_APPLY_DAYS)).strftime("%Y-%m-%d")
        hit = recent & combined_df["대표이슈"].isin(ISSUE_MERGES)
        combined_df.loc[hit, "대표이슈"] = combined_df.loc[hit, "대표이슈"].map(ISSUE_MERGES)
        print(f"[이슈 자동 합치기] 기존 기사 {int(hit.sum())}건 이슈명 변경")
    combined_df = apply_issue_merge(combined_df, new_links=set(new_df["기사링크"].dropna()))
    # 사람이 정한 정정이 자동 병합보다 우선한다(정정 대상 기사가 이번에 다시 수집된 경우 대비)
    combined_df = apply_news_overrides(combined_df)

    combined_df.to_csv(file_name, index=False, encoding="utf-8-sig")

# 이슈 표시 이름(2026-11-09). 임베딩 묶기는 같은 정책을 여러 지자체·기업이 각각 시행한 기사
# (평택·영동·영주시 "수의계약 연 5회 제한")를 한 이슈로 묶는데, 이슈 이름은 처음 들어온 기사의
# 당사자("평택시 수의계약 횟수 제한")로 고정되고 카드 요약은 대표 기사(영동군)를 따라가서
# 제목과 내용이 어긋났다. 묶음은 그대로 두고, 이름의 당사자가 기사 제목 상당수에 없으면 그 이슈
# 기사 제목들로 Gemini에 공통 이름을 다시 지어 화면에서만 그 이름을 쓴다(generate_html.py).
# news_list.csv의 대표이슈는 바꾸지 않는다 - 과거 행 고정 원칙(apply_issue_merge)과
# config/news_overrides.csv의 이슈 이름이 그대로 맞아야 해서다.
ISSUE_DISPLAY_NAMES_PATH = paths.ISSUE_DISPLAY_NAMES
ISSUE_DISPLAY_DAYS = 14          # 이만큼 지난 이름은 지운다(화면은 35일치라 그 뒤엔 원래 이름)
ISSUE_DISPLAY_RECENT_DAYS = 3    # 최근 이만큼 기사가 들어온 이슈만 본다
ISSUE_DISPLAY_MIN_ARTICLES = 3
ISSUE_DISPLAY_MISS_RATIO = 0.3   # 당사자가 없는 제목이 이 비율 이상이면 다시 짓는다
ISSUE_DISPLAY_MAX_PER_RUN = 15
ISSUE_DISPLAY_TITLES = 12        # Gemini에 보내는 이슈당 제목 수


def issue_subject(name):
    """이슈 이름의 당사자: 일반 단어(공정위·정부 등)가 아닌 첫 단어. 없으면 ""."""
    for w in re.split(r"[\s·,]+", name or ""):
        w = re.sub(r"[^가-힣A-Za-z0-9]", "", w)
        if len(w) >= 2 and w not in NON_SPECIFIC_ISSUE_WORDS:
            return w
    return ""


def issue_display_candidates(df, now=None):
    """[(이슈, [제목...])] - 이름의 당사자가 기사 제목 상당수에 없는 최근 이슈."""
    now = now or datetime.now(KST).replace(tzinfo=None)
    d = df[~df["대표이슈"].isin(ERROR_ISSUE_TITLES) & (df["논조"] != "판단 실패") & (df["논조"] != "미분석")].copy()
    d["_dt"] = pd.to_datetime(d["수집일자"], format="%Y-%m-%d %H:%M", errors="coerce")
    d["중요도"] = pd.to_numeric(d["중요도"], errors="coerce").fillna(0)
    recent = d[d["_dt"] >= now - timedelta(days=ISSUE_DISPLAY_RECENT_DAYS)]["대표이슈"].unique()
    out = []
    for issue, g in d[d["대표이슈"].isin(recent)].groupby("대표이슈"):
        if g["중요도"].max() < EMBED_MIN_SCORE:
            continue  # 화면에 안 나오는 이슈
        titles = list(dict.fromkeys(g.sort_values("_dt")["제목"].dropna().astype(str)))
        subj = issue_subject(issue)
        if len(titles) < ISSUE_DISPLAY_MIN_ARTICLES or not subj:
            continue
        # 약칭·표기 차이("호반그룹"/"호반", "한화MS"/"한화M&S")로 잘못 걸리지 않게 앞 두 글자로 본다
        stem = subj[:2]
        miss = sum(stem not in re.sub(r"[^가-힣A-Za-z0-9]", "", t) for t in titles)
        if miss >= 2 and miss / len(titles) >= ISSUE_DISPLAY_MISS_RATIO:
            out.append((issue, titles))
    return out


def name_issues_with_gemini(cands):
    """{이슈: 새 이름}. 실패하면 {}."""
    if not GEMINI_API_KEY or not cands:
        return {}
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    # 처음 몇 건(이름이 나온 기사)과 최근 기사(카드 요약이 따라가는 쪽)를 함께 보낸다
    data = [{"issue": i, "titles": t if len(t) <= ISSUE_DISPLAY_TITLES else t[:4] + t[-(ISSUE_DISPLAY_TITLES - 4):]}
            for i, t in cands]
    prompt = f"""당신은 뉴스 대시보드의 이슈 카드 제목을 다듬는 편집자입니다.
각 항목은 한 카드에 묶인 기사 제목들과, 지금 카드 이름(issue)입니다. 지금 이름은 처음 들어온
기사 하나를 따라 지어져, 다른 기사들과 안 맞을 수 있습니다.
입력: {json.dumps(data, ensure_ascii=False)}

규칙:
1. 제목들이 모두 한 당사자(회사·기관·인물)의 한 사건이면 지금 이름을 그대로 돌려줄 것.
2. 여러 당사자가 같은 일을 각각 하는 기사들이면(예: 여러 지자체가 같은 제도를 도입), 특정
   당사자 하나의 이름을 쓰지 말고 공통 주체·주제로 지을 것(예: "지자체 수의계약 총량제 도입").
3. 한 사건에 여러 기관이 얽혔으면 기사 대부분이 다루는 핵심 당사자와 사건으로 지을 것.
4. 15자 안팎의 명사형, 따옴표·괄호 없이.

JSON 배열로만 답할 것: [{{"issue": "지금 이름", "name": "새 이름"}}]
"""
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"response_mime_type": "application/json", "thinkingConfig": {"thinkingLevel": "low"}}}
    try:
        res = post_gemini_with_retry(url, payload)
        if res.status_code != 200:
            print(f"[이슈 표시 이름 - Gemini 오류] {res.status_code}")
            return {}
        raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip().strip("`")
        if raw.startswith("json"):
            raw = raw[4:]
        valid = {i for i, _ in cands}
        out = {}
        for r in json.loads(raw):
            if isinstance(r, dict) and r.get("issue") in valid:
                name = re.sub(r"[\"'“”‘’()\[\]]", "", str(r.get("name") or "")).strip()
                if 2 <= len(name) <= 30:
                    out[r["issue"]] = name
        return out
    except Exception as e:
        print(f"[이슈 표시 이름 - 예외, 이번엔 건너뜀] {e}")
        return {}


def update_issue_display_names(news_path=paths.NEWS_LIST):
    """issue_display_names.csv(이슈, 표시이름, 기사수, 갱신일시)를 갱신한다. 기사 수가 그대로인
    이슈는 다시 묻지 않는다. 실패해도 수집에는 영향 없음."""
    try:
        df = pd.read_csv(news_path)
        now = datetime.now(KST).replace(tzinfo=None)
        old = pd.read_csv(ISSUE_DISPLAY_NAMES_PATH, dtype=str).fillna("") if os.path.exists(ISSUE_DISPLAY_NAMES_PATH) else \
            pd.DataFrame(columns=["이슈", "표시이름", "기사수", "갱신일시"])
        all_cands = issue_display_candidates(df, now)
        # 이름이 이제 기사들과 맞게 된 이슈는 예전 표시 이름을 지운다(2026-12-31). '네이버파이낸셜두나무
        # 기업결합'은 12/21 기사 5건일 때 붙은 '플랫폼 빅딜 및 조건부 기업결합 심사'가, 12/30 결합 불허 기사
        # 500여 건이 들어와 원래 이름이 맞게 된 뒤에도 14일 동안 그대로 남았다.
        dt = pd.to_datetime(df["수집일자"], format="%Y-%m-%d %H:%M", errors="coerce")
        recent = set(df.loc[dt >= now - timedelta(days=ISSUE_DISPLAY_RECENT_DAYS), "대표이슈"].dropna())
        still = {i for i, _ in all_cands}
        stale = old["이슈"].isin(recent) & ~old["이슈"].isin(still)
        if stale.any():
            print(f"[이슈 표시 이름] 이름이 맞게 된 이슈 {int(stale.sum())}개는 표시 이름을 지움: "
                  + "; ".join(old.loc[stale, "이슈"].astype(str).tolist()[:10]))
            old = old[~stale]
        known = {r["이슈"]: r["기사수"] for _, r in old.iterrows()}
        cands = [(i, t) for i, t in all_cands if known.get(i) != str(len(t))]
        cands = sorted(cands, key=lambda x: -len(x[1]))[:ISSUE_DISPLAY_MAX_PER_RUN]
        names = name_issues_with_gemini(cands)
        stamp = now.strftime("%Y-%m-%d %H:%M")
        new = pd.DataFrame([{"이슈": i, "표시이름": names[i], "기사수": str(len(t)), "갱신일시": stamp}
                            for i, t in cands if i in names])
        merged = pd.concat([old[~old["이슈"].isin(new["이슈"] if len(new) else [])], new], ignore_index=True)
        cutoff = (now - timedelta(days=ISSUE_DISPLAY_DAYS)).strftime("%Y-%m-%d")
        merged = merged[merged["갱신일시"].astype(str) >= cutoff]
        merged.to_csv(ISSUE_DISPLAY_NAMES_PATH, index=False, encoding="utf-8-sig")
        changed = [f"{i} -> {names[i]}" for i, _ in cands if i in names and names[i] != i]
        print(f"[이슈 표시 이름] 후보 {len(cands)}개, 이름 바뀜 {len(changed)}개" + (": " + "; ".join(changed) if changed else ""))
    except Exception as e:
        print(f"[이슈 표시 이름 - 예외, 이번엔 건너뜀] {e}")


# 본문 앞부분 재확인(2026-12-10). Gemini는 기사 본문이 아니라 제목 + 네이버 발췌(검색어 근처 200자)만 본다.
# 발췌가 기사의 배경 문단이면 제목과 섞어 엉뚱한 요약·높은 점수가 나온다 - 12/09 보람상조 가압류 판결 기사(서울고법이
# 보람상조의 과도한 가압류 배상을 판결)가 발췌의 "2015년 공정위 시정명령 ... 공정위 승소 확정"과 섞여 "공정위가 승소"
# 8점이 됐다. 최근 7일 8점 이상 966건 중 23%가 제목과 발췌가 거의 안 겹쳤다. 그런 기사 중 점수가 높은 것만
# 기사 본문 앞 400자를 받아 같은 지시문으로 한 번 더 채점한다(하루 30건쯤, Gemini 호출 2회 안팎).
# 본문은 저장하지 않는다. 본문을 못 받으면(18/60건은 문단 없음) 기존 결과를 그대로 둔다.
BODY_RECHECK_MIN_SCORE = 8
# 겹침 기준을 0.10에서 0.30으로 올림(2026-12-14): 12/11 OECD 보고서 기사는 제목-발췌 겹침이 0.24라 걸리지 않았다 -
# "담합·제재·지난해" 같은 흔한 말이 같으면 겹침이 높게 나온다. 12/11~13 첫 사흘 25건 중 20건이 점수 내림이라 효과는 확인됐다.
# 0.30이면 하루 약 60건(Gemini 호출 +3회, 본문 60쪽)이라 부담이 작다.
BODY_RECHECK_MAX_OVERLAP = 0.30
BODY_RECHECK_MAX_PER_RUN = 60
BODY_RECHECK_SKIP_WAITED = 300
BODY_RECHECK_LOG_PATH = paths.BODY_RECHECK_LOG
BODY_RECHECK_LOG_DAYS = 14
BODY_RECHECK_LAST_RESULT = {"text": ""}


def _title_excerpt_overlap(title, description):
    def bg(t):
        t = re.sub(r"[^가-힣A-Za-z0-9]", "", str(t or ""))
        return {t[i:i + 2] for i in range(len(t) - 1)}
    tb = bg(title)
    return len(tb & bg(description)) / len(tb) if tb else 1.0


def pick_body_recheck_candidates(analyzed_results, unique_for_api):
    """[(norm_t)] 점수가 높고 제목과 발췌가 안 겹치는 기사, 점수 높은 순. 인사·분석 실패는 뺀다."""
    out = []
    for nt, res in analyzed_results.items():
        score, _g, _s, sentiment, category = res
        item = unique_for_api.get(nt)
        if (not item or sentiment == "판단 실패" or score < BODY_RECHECK_MIN_SCORE or category == "인사"
                or _title_excerpt_overlap(item["title"], item.get("description", "")) >= BODY_RECHECK_MAX_OVERLAP):
            continue
        out.append((score, _title_excerpt_overlap(item["title"], item.get("description", "")), nt))
    out.sort(key=lambda x: (-x[0], x[1]))  # 점수 높은 순, 같으면 제목-발췌가 더 안 겹치는 순
    return [nt for _, _, nt in out[:BODY_RECHECK_MAX_PER_RUN]]


def recheck_with_body(analyzed_results, unique_for_api, companies_by_nt, fetch_leads=None):
    """analyzed_results를 제자리에서 고친다. fetch_leads는 시험용으로 바꿔 끼울 수 있다."""
    BODY_RECHECK_LAST_RESULT["text"] = ""
    if SKIP_AI_ANALYSIS or not GEMINI_API_KEY:
        return
    cands = pick_body_recheck_candidates(analyzed_results, unique_for_api)
    if not cands:
        BODY_RECHECK_LAST_RESULT["text"] = "대상 없음"
        return
    if gemini_daily_exhausted() or GEMINI_OVERLOAD["waited"] >= BODY_RECHECK_SKIP_WAITED:
        BODY_RECHECK_LAST_RESULT["text"] = f"대상 {len(cands)}건, Gemini 한도·장애로 건너뜀"
        print(f"[본문 재확인] {BODY_RECHECK_LAST_RESULT['text']}")
        return
    if fetch_leads is None:
        try:
            from article_body import fetch_leads
        except Exception as e:
            print(f"[본문 재확인 - 본문 모듈을 못 읽어 건너뜀] {e}")
            return
    leads = fetch_leads([unique_for_api[nt]["link"] for nt in cands])
    todo = [nt for nt in cands if leads.get(unique_for_api[nt]["link"], ("", ""))[0]]
    items = []
    for i, nt in enumerate(todo):
        it = unique_for_api[nt].copy()
        it["idx"] = i
        it["description"] = leads[it["link"]][0]
        items.append(it)
    by_idx = {it["idx"]: it for it in items}
    new = {}
    for start in range(0, len(items), 20):
        if gemini_daily_exhausted():
            break
        for r_idx, score, g_title, summary, sentiment, category in analyze_batch_with_gemini(items[start:start + 20]):
            it = by_idx.get(r_idx)
            if it and sentiment != "판단 실패":
                new[it["norm_t"]] = (score, g_title, summary, sentiment, category or it["category"])
        time.sleep(4.5)
    log, down, up = [], 0, 0
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    for nt in cands:
        item = unique_for_api[nt]
        old = analyzed_results[nt]
        reason = leads.get(item["link"], ("", ""))[1]
        res = new.get(nt)
        if res:
            analyzed_results[nt] = res
            if item["title"] in COMPANIES_BY_TITLE:
                companies_by_nt[nt] = COMPANIES_BY_TITLE[item["title"]]
            down += res[0] < old[0]
            up += res[0] > old[0]
        log.append((now, item["title"], item["link"], old[0], res[0] if res else "", old[2], res[2] if res else "",
                    "다시 채점" if res else (reason or "다시 채점 실패")))
    BODY_RECHECK_LAST_RESULT["text"] = (f"대상 {len(cands)}건, 본문 받음 {len(todo)}건, 다시 채점 {len(new)}건"
                                        f"(점수 내림 {down}·오름 {up})")
    print(f"[본문 재확인] {BODY_RECHECK_LAST_RESULT['text']}")
    _save_body_recheck_log(log)


def _save_body_recheck_log(log):
    try:
        new = pd.DataFrame(log, columns=["실행일시", "제목", "기사링크", "이전 점수", "새 점수", "이전 요약", "새 요약", "결과"])
        if os.path.exists(BODY_RECHECK_LOG_PATH):
            new = pd.concat([pd.read_csv(BODY_RECHECK_LOG_PATH, encoding="utf-8-sig"), new], ignore_index=True)
        cutoff = (datetime.now(KST) - timedelta(days=BODY_RECHECK_LOG_DAYS)).strftime("%Y-%m-%d")
        new[new["실행일시"].astype(str) >= cutoff].to_csv(BODY_RECHECK_LOG_PATH, index=False, encoding="utf-8-sig")
    except Exception as e:
        print(f"[본문 재확인 기록 예외 - 건너뜀] {e}")


def record_collect_status(rows):
    if not NAVER_FETCH["items"]:
        collect_status.fail("news", f"네이버 뉴스를 한 건도 받지 못함(검색어 {NAVER_FETCH['keywords']}개 중 {NAVER_FETCH['failed']}개 오류)")
        return
    if NAVER_FETCH["failed"]:
        collect_status.problem(f"검색어 {NAVER_FETCH['keywords']}개 중 {NAVER_FETCH['failed']}개 검색 실패")
    unanalyzed = sum(r[6] == "판단 실패" for r in rows)
    if unanalyzed:
        # 몇 건은 늘 있고 다음 실행에서 다시 분석하므로, 많을 때만 경고로 친다.
        many = unanalyzed >= 20 and unanalyzed >= len(rows) * 0.2
        (collect_status.problem if many else collect_status.note)(f"AI 분석 대기 {unanalyzed}건(목록에서 숨김)")
    collect_status.done("news")


def main():
    today_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    all_articles = []
    rejected = []  # 관련도 4점 이하로 저장하지 않은 기사(save_rejected_news 참고)
    seen_links, unique_for_api = set(), {}
    idx = 0

    # 이미 분석이 끝난 기사는 Gemini에 다시 안 보낸다. 개발 모드(skip_ai)에서는
    # 어차피 분석을 안 하므로 이 최적화도 끈다.
    analyzed_links = set() if SKIP_AI_ANALYSIS else load_analyzed_links()
    skipped_already_analyzed = 0
    kw_seen = {}  # 검색어별 '이미 분석돼 건너뜀' 건수(save_keyword_stats)

    # 지난 기사 다시 받기: 상시 모니터링 주제 검색어(검색어 자체가 watch_topics 패턴에 맞는 것)만
    # 그 날짜부터 찾고, 제목·설명이 패턴에 맞는 기사만 분석한다(다른 기사로 Gemini 한도를 쓰지 않게).
    # 수집일자는 실행 시각이 아니라 발행 시각으로 적는다 - 화면이 수집일자로 날짜를 나누므로
    # 그대로 두면 지난 기사 수백 건이 전부 오늘 수집분으로 보인다.
    backfill_since = None
    keywords_to_search = KEYWORDS
    if NEWS_BACKFILL_SINCE:
        try:
            backfill_since = datetime.strptime(NEWS_BACKFILL_SINCE, "%Y-%m-%d").replace(tzinfo=KST)
        except ValueError:
            print(f"[지난 기사 다시 받기] 날짜 형식이 아님(예: 2026-12-03): {NEWS_BACKFILL_SINCE!r} → 중단")
            return
        keywords_to_search = {k: c for k, c in KEYWORDS.items() if WATCH_PATTERN is not None and WATCH_PATTERN.search(k)}
        print(f"[지난 기사 다시 받기] {NEWS_BACKFILL_SINCE}부터, 검색어 {len(keywords_to_search)}개: {', '.join(keywords_to_search)}")
        if not keywords_to_search:
            return

    for keyword, category in keywords_to_search.items():
        articles = get_naver_news_24h(keyword, since=backfill_since)
        for item in articles:
            link = item["originallink"] if item["originallink"] else item["link"]
            if link in seen_links or is_excluded_link(link): continue
            if backfill_since and not is_watch_topic({"title": clean_text(item["title"]), "description": clean_text(item["description"])}):
                continue
            seen_links.add(link)

            # 기존 분석 결과가 그대로 남아 있으므로(저장 시 병합됨) 여기서 빠져도 유실되지 않는다
            if link in analyzed_links:
                skipped_already_analyzed += 1
                kw_seen[keyword] = kw_seen.get(keyword, 0) + 1
                continue

            title = clean_text(item["title"])
            norm_t = normalize_title(title)
            desc = clean_text(item["description"])

            # 네이버가 주는 실제 기사 발행 시각(RFC 2822)을 KST 문자열로 변환해 보존
            try:
                pub_date = parsedate_to_datetime(item.get("pubDate", "")).astimezone(KST).strftime("%Y-%m-%d %H:%M")
            except Exception:
                pub_date = ""

            article_data = {
                "idx": idx, "category": category, "keyword": keyword,
                "title": title, "norm_t": norm_t, "description": desc, "link": link,
                "known_press": extract_press_from_link(link),
                "today_str": (pub_date or today_str) if backfill_since else today_str,
                "pub_date": pub_date
            }
            all_articles.append(article_data)
            
            if norm_t not in unique_for_api:
                api_data = article_data.copy()
                # 80자에서 늘림: 짧으면 홍보 기사인지 판단할 근거가 부족하다(반도체대전 사례).
                # 채점 지시문을 바꿀 때는 eval/run_eval.py로 같은 기사를 두 지시문으로 비교할 것 -
                # 날짜가 다른 수집분끼리 비교하면 그날 기사 구성 차이를 지시문 탓으로 잘못 읽는다
                # (2026-10-15에 그렇게 해서 더 나은 지시문을 잠시 되돌렸음).
                api_data["description"] = desc[:ANALYZE_DESCRIPTION_CHARS]
                unique_for_api[norm_t] = api_data
            idx += 1

    if skipped_already_analyzed:
        print(f"[증분 분석] 수집 {skipped_already_analyzed + len(all_articles)}건 중 "
              f"{skipped_already_analyzed}건은 이미 분석돼 있어 건너뜀 → 신규 {len(all_articles)}건만 분석")

    # 이번 수집에 다시 걸리지 않은 최근 실패 기사를 새 기사 뒤에 붙여 함께 다시 분석한다
    # (load_failed_for_retry 주석). 새 기사 뒤에 두어 Gemini 분석 순서도 새 기사가 먼저다.
    retry_links, manual_links = set(), set()
    manual = {} if SKIP_AI_ANALYSIS else load_manual_analysis()
    if manual:
        # 수동 판정이 있는 실패 기사 - Gemini에 보내지 않으므로 unique_for_api에는 넣지 않는다
        for article_data in load_failed_for_retry(seen_links, only_links=set(manual)):
            article_data["idx"] = idx
            article_data["manual"] = manual[article_data["link"]]
            all_articles.append(article_data)
            manual_links.add(article_data["link"])
            idx += 1
        if manual_links:
            print(f"[수동 판정 반영] 아직 실패로 남은 기사 {len(manual_links)}건을 수동 판정 값으로 채움")
    if not SKIP_AI_ANALYSIS and not backfill_since:  # 다시 받기 실행에서는 한도를 아끼려고 재분석하지 않는다
        for article_data in load_failed_for_retry(seen_links | set(manual)):
            article_data["idx"] = idx
            all_articles.append(article_data)
            retry_links.add(article_data["link"])
            if article_data["norm_t"] not in unique_for_api:
                api_data = article_data.copy()
                api_data["description"] = article_data["description"][:ANALYZE_DESCRIPTION_CHARS]
                unique_for_api[article_data["norm_t"]] = api_data
            idx += 1
        if retry_links:
            print(f"[실패 기사 재분석] 최근 {RETRY_FAILED_DAYS}일 실패 기사 {len(retry_links)}건을 새 기사 뒤에 붙여 다시 분석")

    rows = []

    if SKIP_AI_ANALYSIS:
        print(f"[개발 모드] SKIP_AI_ANALYSIS=true → Gemini 호출 없이 {len(all_articles)}건을 원본 그대로 저장합니다.")
        for item in all_articles:
            group_title = normalize_title(item["title"])
            rows.append([
                item["today_str"], item["category"], group_title, item["title"],
                press_display_name(item["known_press"], item["link"]), "AI 분석 생략(개발 모드)", "미분석", 0, item["link"], item["pub_date"], ""
            ])
    else:
        # 완전 동일 제목(unique_for_api)에서 한 단계 더 나아가, 분야별로 제목이 비슷한 기사를 묶어
        # 그룹당 대표 기사 1건만 Gemini에 보낸다. 나머지는 API 호출 없이 대표의 결과를 그대로 나눠 쓴다.
        norm_titles_by_category = {}
        for nt, item in unique_for_api.items():
            norm_titles_by_category.setdefault(item["category"], []).append(nt)
        title_cluster_map = cluster_similar_titles(norm_titles_by_category)
        cluster_members = {}
        for nt, leader_nt in title_cluster_map.items():
            cluster_members.setdefault(leader_nt, []).append(nt)

        # 대표 1건의 결과를 묶음 전체에 복사하면, 대표 기사에만 섞인 단어 때문에 묶음 전체가
        # 엉뚱하게 분류된다(실측 2026-10-14: 삼성전자 반도체대전 홍보 기사 16건이 대표 기사의
        # "상생협력" 한 줄 때문에 전부 "삼성전자 동반성장" 9점 기사로 저장됨). 그래서 큰 묶음은
        # 대표와 가장 덜 비슷한 기사 1건을 함께 보내 교차 확인하고, 둘의 판정이 갈리면
        # (노출 여부나 이슈 분야가 다르면) 묶음 기사를 전부 개별 분석한다.
        second_samples = {}
        for leader_nt, members in cluster_members.items():
            if len(members) >= CLUSTER_SECOND_SAMPLE_MIN_SIZE:
                second_samples[leader_nt] = min(
                    (m for m in members if m != leader_nt),
                    key=lambda m: difflib.SequenceMatcher(None, leader_nt, m).ratio(),
                )

        analyzed_results = {}
        companies_by_nt = {}

        def analyze_norm_titles(norm_ts):
            api_items = []
            for i, nt in enumerate(norm_ts):
                item = unique_for_api[nt].copy()
                item["idx"] = i
                api_items.append(item)
            api_items_by_idx = {item["idx"]: item for item in api_items}
            # 배치가 클수록 배치마다 반복되는 프롬프트 지시문 비용이 줄어든다 (너무 크면 응답 파싱 실패 위험)
            for start in range(0, len(api_items), 20):
                # 하루 무료 한도를 다 썼으면 남은 묶음은 보내지 않는다 - 분석 결과가 없는 기사는
                # '판단 실패'(화면에선 분석 대기)로 저장되고 다음 실행(한도 초기화 뒤)에 다시 분석된다.
                if gemini_daily_exhausted():
                    print(f"[Gemini 하루 한도 소진] 남은 {len(api_items) - start}건은 분석하지 않고 다음 실행으로 미룸")
                    break
                for r_idx, score, g_title, summary, sentiment, category in analyze_batch_with_gemini(api_items[start:start + 20]):
                    original_item = api_items_by_idx.get(r_idx)
                    if not original_item:
                        continue
                    final_category = category or original_item["category"]
                    analyzed_results[original_item["norm_t"]] = (score, g_title, summary, sentiment, final_category)
                    if original_item["title"] in COMPANIES_BY_TITLE:
                        companies_by_nt[original_item["norm_t"]] = COMPANIES_BY_TITLE[original_item["title"]]
                time.sleep(4.5)  # 무료 등급은 분당 15회 제한 (60/15=4초) - 여유 있게 4.5초씩 대기

        first_pass = list(cluster_members) + list(second_samples.values())
        print(f"[비용 절감] 고유 제목 {len(unique_for_api)}건 → 유사 제목 클러스터링 후 {len(first_pass)}건만 Gemini 분석 "
              f"(큰 묶음 교차 확인용 {len(second_samples)}건 포함)")
        analyze_norm_titles(first_pass)

        def _verdict(res):
            # (대시보드 노출 여부, 분야) - 둘 중 하나라도 다르면 같은 판정이 아니다
            return (res[0] >= 5, res[4])

        disputed = []
        for leader_nt, sample_nt in second_samples.items():
            a, b = analyzed_results.get(leader_nt), analyzed_results.get(sample_nt)
            if a and b and _verdict(a) != _verdict(b):
                disputed.append(leader_nt)
        if disputed:
            rest = [m for l in disputed for m in cluster_members[l] if m not in analyzed_results]
            print(f"[묶음 교차 확인] 대표와 표본의 판정이 다른 묶음 {len(disputed)}개 - 나머지 {len(rest)}건 개별 분석")
            analyze_norm_titles(rest)

        # 점수가 높은데 제목과 발췌가 따로 노는 기사는 본문 앞부분으로 한 번 더 채점한다(아래 복사 전에 해야
        # 같은 묶음의 나머지 기사도 고친 결과를 나눠 받는다)
        recheck_with_body(analyzed_results, unique_for_api, companies_by_nt)

        # 유사 제목 그룹의 나머지(대표가 아닌) 기사들도 대표와 같은 분석 결과를 그대로 사용
        for nt, leader_nt in title_cluster_map.items():
            if nt not in analyzed_results and leader_nt in analyzed_results:
                analyzed_results[nt] = analyzed_results[leader_nt]
                if leader_nt in companies_by_nt:
                    companies_by_nt[nt] = companies_by_nt[leader_nt]

        # 임베딩을 쓸 수 있으면 Gemini 이슈명 통합(master_cluster_with_gemini)은 건너뛴다 -
        # 그 단계가 새 이슈를 엉뚱한 기존 이름에 붙이면(10/14 '현장조사 거부 파장' 사례)
        # 임베딩 묶음의 이름까지 오염되기 때문이다. 묶기는 아래 assign_issues_by_embedding이 한다.
        embed_model = pick_embedding_model()
        valid_group_titles = list(set([res[1] for res in analyzed_results.values() if res[0] >= 5 and res[1]]))
        if valid_group_titles and not embed_model:
            # 이슈명별 실제 기사 제목 예시(최대 2개) - Gemini에게 이슈명 압축으로 사라진
            # 판단 근거(회사명, 사건 대상 등)를 보여줘서 같은 배치 안 중복을 더 잘 알아보게 한다.
            title_samples = {}
            for norm_t, res in analyzed_results.items():
                score, g_title = res[0], res[1]
                if score >= 5 and g_title:
                    orig_title = unique_for_api.get(norm_t, {}).get("title", "")
                    if orig_title:
                        title_samples.setdefault(g_title, []).append(orig_title)
            recent_existing_titles = [t for t in load_recent_issue_titles() if t not in valid_group_titles]
            master_mapping = master_cluster_with_gemini(valid_group_titles, recent_existing_titles, title_samples)
            master_mapping = _validate_master_mapping(master_mapping, recent_existing_titles)
            for norm_t, (score, orig_gt, summary, sentiment, category) in analyzed_results.items():
                if score >= 5 and orig_gt in master_mapping:
                    analyzed_results[norm_t] = (score, master_mapping[orig_gt], summary, sentiment, category)

        for item in all_articles:
            norm_t = item["norm_t"]
            if item.get("manual"):
                m_score, m_issue, m_sent, m_cat = item["manual"]
                category = m_cat or item["category"]
                if m_score < 5 and not is_watch_topic(item):
                    rejected.append({
                        "수집일자": item["today_str"], "분야": category,
                        "제목": item["title"], "설명": item["description"][:ANALYZE_DESCRIPTION_CHARS],
                        "관련도": m_score, "기사링크": item["link"], "발행일시": item["pub_date"],
                        "검색어": item.get("keyword", ""),
                    })
                    continue
                group_title = m_issue or normalize_title(item["title"])
                rows.append([
                    item["today_str"], category, group_title, item["title"],
                    press_display_name(item["known_press"], item["link"]),
                    naver_description_summary(item["description"], item["title"]), m_sent, m_score,
                    item["link"], item["pub_date"], ""
                ])
                continue
            if norm_t in analyzed_results:
                score, group_title, summary, sentiment, category = analyzed_results[norm_t]
                # 기술적 분석 실패("판단 실패")는 항상 노출하고, 저관련도(score<5)만 걸러낸다
                if sentiment != "판단 실패" and score < 5 and not is_watch_topic(item):
                    rejected.append({
                        "수집일자": item["today_str"], "분야": category or item["category"],
                        "제목": item["title"], "설명": item["description"][:ANALYZE_DESCRIPTION_CHARS],
                        "관련도": score, "기사링크": item["link"], "발행일시": item["pub_date"],
                        "검색어": item.get("keyword", ""),
                    })
                    continue
                category = category or item["category"]
                if sentiment == "판단 실패" and (not summary or summary in FAILED_SUMMARY_PLACEHOLDERS):
                    summary = naver_description_summary(item["description"], item["title"])
            else:
                group_title, sentiment, score = normalize_title(item["title"]), "판단 실패", 0
                summary = naver_description_summary(item["description"], item["title"])
                category = item["category"]

            rows.append([
                item["today_str"], category, group_title, item["title"],
                press_display_name(item["known_press"], item["link"]), summary, sentiment, score, item["link"], item["pub_date"],
                COMPANY_SEP.join(companies_by_nt.get(norm_t, []))
            ])

    if not SKIP_AI_ANALYSIS:
        # 대시보드 관련도 점수와 무관하게, 키워드 단계에서 이미 '공정위인사'로 잡힌 기사만
        # 대상으로 한다 (all_articles 기준 - rows에 들어가기 전 단계라 관련도 필터링의 영향을 안 받음)
        personnel_candidates = [
            {"title": a["title"], "description": a["description"], "link": a["link"]}
            for a in all_articles if a["category"] == "공정위인사" and not a.get("retry")
        ]
        detected = extract_personnel_appointments(personnel_candidates)
        update_personnel_csv(detected)

    embedded_links = set()
    if not SKIP_AI_ANALYSIS and embed_model:
        desc_by_link = {a["link"]: a["description"] for a in all_articles}
        # 제목이 거의 같은 기사(같은 유사 제목 묶음)는 대표 한 건만 임베딩해 나눠 쓴다
        group_by_link = {a["link"]: title_cluster_map.get(a["norm_t"], a["norm_t"]) for a in all_articles}
        # 임베딩 무료 한도가 하루 약 1,000건이라(10/19~21 기록: 저녁 수집에서 1,000건 안팎
        # 성공 후 막히고 아침·점심은 전부 실패) 화면에 나오는 6점 이상 기사만 임베딩한다.
        # 5점 기사는 아래 이슈명 병합(같은 당사자·최근 3일)으로 처리된다.
        candidates = [
            {"link": r[8], "title": r[3], "description": desc_by_link.get(r[8], "")[:ANALYZE_DESCRIPTION_CHARS],
             "group_title": r[2], "score": r[7], "ts": r[0], "group_key": group_by_link.get(r[8], r[8]),
             "companies": _split_companies(r[10])}
            for r in rows if r[6] != "판단 실패" and r[7] >= EMBED_MIN_SCORE
        ]
        issue_by_link = assign_issues_by_embedding(candidates, embed_model)
        if issue_by_link:
            for r in rows:
                if r[8] in issue_by_link:
                    r[2] = issue_by_link[r[8]]
            embedded_links = set(issue_by_link)

    # 다시 분석했더니 관련도가 낮은 기사는 rows에 없어(탈락 기록으로 감) 예전 실패 행이 그대로 남는다 -
    # 그 행은 지운다. 다음 실행부터는 탈락 기록에 있어 다시 수집돼도 분석하지 않는다.
    saved_links = {r[8] for r in rows}
    drop_links = {l for l in retry_links | manual_links if l not in saved_links}
    if retry_links:
        retried = [r for r in rows if r[8] in retry_links]
        print(f"[실패 기사 재분석 결과] {len(retry_links)}건 중 성공 {sum(r[6] != '판단 실패' for r in retried)}건, "
              f"다시 실패 {sum(r[6] == '판단 실패' for r in retried)}건, 관련도 낮아 지움 {len(drop_links)}건")
        RETRY_LAST_RESULT["text"] = (f"{len(retry_links)}건 중 성공 {sum(r[6] != '판단 실패' for r in retried)}, "
                                     f"다시 실패 {sum(r[6] == '판단 실패' for r in retried)}, "
                                     f"관련도 낮아 지움 {len(drop_links - manual_links)}")
    if manual_links:
        kept = sum(r[8] in manual_links for r in rows)
        RETRY_LAST_RESULT["text"] += (" / " if RETRY_LAST_RESULT["text"] else "") +             f"수동 판정 {len(manual_links)}건 반영(저장 {kept}, 관련도 낮아 지움 {len(manual_links) - kept})"
    save_and_merge_data(rows, embedded_links=embedded_links, drop_links=drop_links)
    if not SKIP_AI_ANALYSIS:
        update_issue_display_names()
        save_rejected_news(rejected)
        save_keyword_stats(all_articles, rows, rejected, kw_seen, today_str)
        save_news_descriptions(rows, {a["link"]: a["description"] for a in all_articles})
        save_gemini_usage("collect_news.py(뉴스)", len(rows), today_str)
    if not backfill_since:  # 지난 기사 다시 받기는 평소 수집이 아니라서 상태에 적지 않는다
        record_collect_status(rows)

if __name__ == "__main__":
    collect_status.run("news", main)
