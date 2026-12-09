"""기사 페이지에서 본문 앞부분을 가져온다(2026-12-10).

수집은 네이버 검색 발췌(검색어 근처를 잘라 온 문단)만 Gemini에 주기 때문에, 발췌가 기사의 배경 문단이면
요약·점수가 어긋난다(보람상조 가압류 판결 기사: 발췌는 2015년 공정위 시정명령 배경, 점수 8). 점수가 높은데 제목과
발췌가 안 겹치는 기사만 collect_news.recheck_with_body가 이 모듈로 본문 앞부분을 받아 다시 채점한다.
본문은 채점에만 쓰고 저장하지 않는다. eval/run_body_eval.py의 body_lead와 같은 방식에, <p> 없이 <br>로만
나뉜 본문(매일경제 등)과 통신사 머리말 처리를 더했다.
"""
import re
from concurrent.futures import ThreadPoolExecutor

import requests

try:
    from bs4 import BeautifulSoup
except ImportError:  # requirements.txt에 있지만, 없으면 본문 재확인만 건너뛴다
    BeautifulSoup = None

BODY_CHARS = 400
FETCH_TIMEOUT = 8
FETCH_WORKERS = 8
BOILERPLATE = re.compile(r"Internet Explorer|무단전재|재배포|저작권|구독|로그인|@[a-z0-9.]+\.(com|kr)|Copyright"
                         r"|Advertisement|댓글|어떻게 생각하십니까|^Q\.", re.I)
# 통신사 기사 첫 문단의 "(서울=연합뉴스) 홍길동 기자 =" 같은 머리말은 떼고 본문만 쓴다(문단을 통째로 버리면 리드를 잃는다)
BYLINE = re.compile(r"^\s*[\(\[][^\)\]]{0,20}[\)\]]\s*|^\s*[가-힣]{2,4}\s*기자\s*[=ㆍ·]\s*")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def extract_lead(html, max_chars=BODY_CHARS):
    """HTML에서 본문 앞 문단들을 이어 max_chars까지 돌려준다. 못 찾으면 ""."""
    if BeautifulSoup is None:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
        tag.decompose()
    specific = (soup.select_one("#dic_area") or soup.select_one("#articleBodyContents")
                or soup.select_one("[itemprop=articleBody]") or soup.select_one("article"))
    if specific is not None:
        # 본문이 <p>가 아니라 <br>로 나뉜 글자 덩어리인 사이트도 읽도록 줄 단위로 본다
        chunks = specific.get_text("\n").split("\n")
    else:
        chunks = [p.get_text(" ", strip=True) for p in soup.find_all(["p", "div"])
                  if not p.find(["p", "div"])]
    parts, total = [], 0
    for raw in chunks:
        text = " ".join(raw.split())
        text = BYLINE.sub("", text, count=1)
        text = BYLINE.sub("", text, count=1)  # "(서울=연합뉴스) 홍길동 기자 =" 처럼 머리말이 두 겹인 경우
        if len(text) < 40 or BOILERPLATE.search(text) or text in parts:
            continue
        parts.append(text)
        total += len(text)
        if total >= max_chars:
            break
    return " ".join(parts)[:max_chars]


def fetch_lead(link):
    """(본문 앞부분, 실패 사유). 실패하면 본문은 ""."""
    try:
        res = requests.get(link, headers=UA, timeout=FETCH_TIMEOUT)
        if res.status_code != 200:
            return "", f"HTTP {res.status_code}"
        res.encoding = res.apparent_encoding or res.encoding
        lead = extract_lead(res.text)
        return lead, "" if lead else "문단 없음"
    except Exception as e:  # 네트워크·인코딩·파싱 어느 것이든 이 기사만 건너뛴다
        return "", type(e).__name__


def fetch_leads(links, workers=FETCH_WORKERS):
    """{링크: (본문 앞부분, 실패 사유)}"""
    if not links:
        return {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip(links, pool.map(fetch_lead, links)))
