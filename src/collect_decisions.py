"""
법제처 국가법령정보 Open API에서 공정위 의결서/재결서(target=ftc)와 관련 법원
판례(target=prec)를 수집해 decision_list.csv에 누적 저장한다. news_list.csv처럼
한 번 나온 결정문은 사라지지 않는 기록이라, 매번 통째로 새로 받는 게 아니라
"이미 있는 건 건너뛰고 새로 나온 것만" 증분으로 쌓는다.

뉴스와 달리 새 의결서/판례는 일주일에 많아야 수십 건이라, daily.yml처럼 하루
5번씩 돌 필요가 없다 - main()이 토요일 06시대 실행일 때만 실제로 수집하고
나머지 실행은 바로 종료한다(자세한 이유는 main() 안 주석 참고).

사용 API (www.law.go.kr/DRF, LAW_GO_KR_OC 필요):
- OC는 법제처에 정식 신청해서 받는 인증키다(신청/문의: 02-2109-6446). 환경변수가
  없으면 데모용 "test"로 대신 호출하는데, 이건 체험용일 뿐 정식 서비스에는 쓰면
  안 된다고 API 안내에 명시돼 있다 - 실제로 GitHub Actions에서 매일 돌리려면
  LAW_GO_KR_OC를 발급받아 시크릿으로 등록해야 한다.
- target=ftc(공정거래위원회 결정문): 이 API 자체가 공정위 결정문 전용이라 키워드
  없이 최신순으로 훑으면서 최근 N일 이내 결정일자만 모은다.
- target=prec(판례, 전체 법원 대상 범용 검색): config/bill_keywords.yaml에 이미
  있는 법률명 키워드(계류법안 분류에 쓰는 것과 같은 목록)로 검색해 관련 판례만
  좁혀 모은다.
- 보조 출처: 공정위 사건 검색 사이트(case.ftc.go.kr) 의결서 목록. 법제처가 1~2주
  늦게 받아서, 최근 의결서 중 법제처에 아직 없는 것만 여기서 채운다
  (fetch_ftc_site_list 위 주석 참고).

이 사건의 "원심"(1심/2심 등)이 무엇인지는 API가 구조화된 링크로 알려주지 않는다 -
실측 결과 <원심결> 같은 필드는 항상 비어 있고, 실제 참조는 본문 자유텍스트 안에만
있으며, 결정번호 자체도 고유키가 아니라(같은 번호가 여러 건에 중복 부여됨) 그걸로
재조회해도 다른 사건이 섞여 나온다. 그래서 심급을 자동으로 잇지 않고, 본문에 그런
문구가 있으면 정규식으로 원문 그대로만 인용한다(extract_prior_instance_ref) -
AI에게 관계를 판단·서술시키지 않는다(대조할 구조화된 필드가 없어 틀려도 못 잡음).

실행: python collect_decisions.py
"""
import html as html_lib
import os
import re
import time
import traceback
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

import requests
import yaml
import pandas as pd

import paths  # 저장소 안 파일 경로(paths.py)
import collect_status  # 분야별 수집 성공·실패 기록

LAW_API_OC = os.environ.get("LAW_GO_KR_OC", "").strip() or "test"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip().replace('"', '').replace("'", "")
from gemini_client import post_gemini_with_retry  # 503 재시도·대체 모델(공용, collect_news.py와 같은 로직)
KST = timezone(timedelta(hours=9))

BILL_KEYWORDS_PATH = paths.BILL_KEYWORDS
DECISION_LIST_PATH = paths.DECISION_LIST
LAW_API_BASE = "https://www.law.go.kr/DRF"
# "상세링크"에 OC를 직접 박으면 그 값이 그대로 decision_list.csv/docs/decisions.json에
# 실리므로, OC 없이 "target/id"만 저장하고, Worker의 GET /link가 자신의 시크릿으로 실제
# 링크를 만들어 리디렉션한다(worker/src/index.js의 handleLink 참고).
WORKER_LINK_BASE = "https://news-dashboard-contract-checker.jshssysh.workers.dev/link"

# 의결서/판례는 뉴스보다 훨씬 적게 나오므로(일주일에 많아야 수십 건), news_list.csv와
# 달리 보관기간 제한을 두지 않는다 - member_news.csv처럼 무기한 누적해도 GitHub의
# 파일당 100MB 한도에 도달하는 데 몇 년은 걸릴 것으로 추정된다.
# "새로 뭘 가져올지" 판단할 때는 결정일 기준 최근 N일만 보면 안 된다 - 법제처에는
# 결정일보다 한참 늦게(몇 달~1년 넘게) 올라오는 결정문이 많아서, 올라왔을 땐
# 이미 N일이 지나 영영 수집되지 않았다(2026-10-27 확인: 9월 의결서 상당수와
# 2025년 결정일 의결서가 10월에야 공개돼 누락돼 있었음). 그래서 기본값으로는
# 이미 쌓인 데이터가 시작되는 날짜(가장 오래된 결정일)까지 매번 다시 훑고, 그 중
# 아직 없는 것만 추가한다 - 목록 조회는 페이지당 100건이라 몇 번 더 부르는 정도다.
# 아래 일수는 데이터가 아직 없을 때(첫 실행)의 최소 범위다.
LOOKBACK_DAYS = 30

# 늦게 공개된 결정문이 한꺼번에 몰리면(밀린 것 재수집 포함) 한 실행에서 Gemini를
# 너무 많이 불러 같은 날 뉴스 요약 할당량까지 잡아먹을 수 있어, 새 건 AI 요약은
# 한 번에 이만큼만 한다(구분별로 따로). 남은 건은 목록에 안 넣으므로 다음 실행이
# 자동으로 이어서 가져온다(최신 결정일부터 처리).
NEW_PER_RUN_LIMIT = 40

# Gemini 할당량이 회복된 뒤에도, AI요약이 비어있는 기존 건들을 한 실행에서 너무
# 많이 재시도하면 곧바로 또 할당량을 다 써버릴 수 있어 한 번에 이만큼만 채운다.
RETRY_INCOMPLETE_LIMIT = 30

# 기존 의결서 과징금을 주문에서 다시 읽는 건수(한 실행당). 법제처 조회만 해서
# Gemini 할당량과 상관없고, 기존 대상이 170건 남짓이라 한 번에 다 끝나게 둔다.
PENALTY_RECHECK_LIMIT = 250


# post_gemini_with_retry는 gemini_client.py로 옮겼다(2026-11-06) - 503이면 대기 후 재시도, 그래도 안 되면 대체 모델.


def get_law_api_with_retry(url, params, timeout=20, retries=2, retry_wait=10):
    """법제처 API 호출을 감싸서, 접속 실패(타임아웃 등)면 짧게 대기 후 재시도한다."""
    last_exc = None
    for attempt in range(retries + 1):
        try:
            res = requests.get(url, params=params, timeout=timeout)
            if res.status_code >= 500 and attempt < retries:
                time.sleep(retry_wait)
                continue
            return res
        except requests.exceptions.RequestException as e:
            last_exc = e
            if attempt < retries:
                time.sleep(retry_wait)
                continue
            raise
    raise last_exc


def load_law_keywords():
    """계류법안 분류에 쓰는 법률명 키워드를 그대로 재사용한다 - 이 프로젝트가
    추적하는 법률 범위가 어차피 같기 때문에 목록을 따로 안 둔다.

    "·"(가운뎃점)이 들어간 키워드로 검색하면 법제처 서버가 응답 XML에 그 문자를
    "&middot;"로만 바꾸고 정작 "&"는 이스케이프하지 않아 깨진 XML을 돌려준다
    (실측 확인됨 - 서버 쪽 버그로 보임). 우리 쪽에서 아예 그 문자를 빼고
    검색하면 이 문제를 피할 수 있고, 검색 자체엔 지장이 없다."""
    with open(BILL_KEYWORDS_PATH, "r", encoding="utf-8") as f:
        keywords = list(yaml.safe_load(f)["keywords"].keys())
    return [kw.replace("·", "").replace("ㆍ", "") for kw in keywords]


def parse_kr_date(s):
    """법제처 API의 날짜 표기가 API/목적별로 다 달라서(예: "2026.8.11.", "2026.02.26",
    "20260226") 여러 형식을 순서대로 시도한다."""
    s = (s or "").strip().rstrip(".")
    if not s:
        return None
    for fmt in ("%Y.%m.%d", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


# 원심(1심/2심 등)을 언급하는 문장 패턴 - "원심결...제2026-087호"(공정위 재결서),
# "원심판결...선고 2024누12345"(법원 판례) 두 가지 실제 표기를 확인해서 만들었다.
# 못 찾으면 그냥 빈 문자열로 두고(추측 안 함), AI에게도 이 판단을 맡기지 않는다.
# "원심결"/"원심판결"이라는 라벨 단어(원문 서식상 흔히 "【원심판결】"처럼 대괄호가
# 붙는다) 자체는 화면에 보여줄 필요가 없다 - 그 라벨이 있다는 사실로 진짜 원심
# 언급인지만 확인(매칭 앵커)하고, 실제로 보여주는 건 그 뒤에 오는 법원명/날짜/
# 사건번호 부분만이다(캡처 그룹으로 분리).
PRIOR_INSTANCE_PATTERN = re.compile(
    r"원심(?:결|판결)\s*[】\]]?\s*([^\n]{0,60}?(?:제\s*\d{4}\s*-\s*\d+\s*호|선고\s*\d{4}[가-힣]{1,3}\d+))"
)


def extract_prior_instance_ref(text):
    m = PRIOR_INSTANCE_PATTERN.search(text or "")
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1)).strip()


def _t(elem, path):
    child = elem.find(path)
    return (child.text or "").strip() if child is not None and child.text else ""


def fetch_ftc_list(days=LOOKBACK_DAYS, max_pages=10):
    """공정위 결정문(의결서/재결서) 전체를 최신순으로 훑어 최근 N일 이내만 모은다.
    이 API 자체가 공정위 결정문 전용이라 별도 키워드 검색이 필요 없다."""
    cutoff = datetime.now(KST).date() - timedelta(days=days)
    rows = []
    for page in range(1, max_pages + 1):
        params = {"OC": LAW_API_OC, "target": "ftc", "type": "XML", "display": 100, "page": page, "sort": "ddes"}
        try:
            res = get_law_api_with_retry(f"{LAW_API_BASE}/lawSearch.do", params)
            if res.status_code != 200:
                print(f"[의결서 목록 조회 실패] {page}페이지: status={res.status_code} body={res.text[:200]}")
                collect_status.problem("공정위 의결서 목록 조회 실패")
                break
            root = ET.fromstring(res.content)
            items = root.findall(".//ftc")
            if not items:
                break
            reached_cutoff = False
            for item in items:
                date_str = _t(item, "결정일자")
                d = parse_kr_date(date_str)
                if d and d < cutoff:
                    reached_cutoff = True
                    continue
                rows.append({
                    "id": _t(item, "결정문일련번호"),
                    "사건명": _t(item, "사건명"),
                    "사건번호": _t(item, "사건번호"),
                    "문서유형": _t(item, "문서유형") or "의결서",
                    "날짜": date_str,
                })
            if reached_cutoff or len(items) < 100:
                break
        except Exception:
            print(f"[의결서 목록 조회 예외] {page}페이지:\n{traceback.format_exc()}")
            collect_status.problem("공정위 의결서 목록 조회 실패")
            break
        time.sleep(0.2)
    return rows


def fetch_prec_list(keywords, days=LOOKBACK_DAYS, max_pages=5):
    """관련 법률명 키워드로 판례를 검색해 최근 N일 이내 선고분만 모은다(중복 제거)."""
    cutoff = datetime.now(KST).date() - timedelta(days=days)
    seen_ids = set()
    rows = []
    for kw in keywords:
        for page in range(1, max_pages + 1):
            params = {"OC": LAW_API_OC, "target": "prec", "type": "XML", "query": kw,
                      "search": 2, "display": 100, "page": page, "sort": "ddes"}
            try:
                res = get_law_api_with_retry(f"{LAW_API_BASE}/lawSearch.do", params)
                if res.status_code != 200:
                    print(f"[판례 목록 조회 실패] '{kw}' {page}페이지: status={res.status_code}")
                    collect_status.problem(f"판례 '{kw}' 조회 실패")
                    break
                root = ET.fromstring(res.content)
                items = root.findall(".//prec")
                if not items:
                    break
                reached_cutoff = False
                for item in items:
                    pid = _t(item, "판례일련번호")
                    if not pid or pid in seen_ids:
                        continue
                    date_str = _t(item, "선고일자")
                    d = parse_kr_date(date_str)
                    if d and d < cutoff:
                        reached_cutoff = True
                        continue
                    seen_ids.add(pid)
                    rows.append({
                        "id": pid,
                        "사건명": _t(item, "사건명"),
                        "사건번호": _t(item, "사건번호"),
                        "법원명": _t(item, "법원명"),
                        "사건종류명": _t(item, "사건종류명"),
                        "날짜": date_str,
                    })
                if reached_cutoff or len(items) < 100:
                    break
            except Exception:
                print(f"[판례 목록 조회 예외] '{kw}' {page}페이지:\n{traceback.format_exc()}")
                collect_status.problem(f"판례 '{kw}' 조회 실패")
                break
            time.sleep(0.2)
    return rows


def fetch_ftc_detail(decision_id):
    try:
        res = get_law_api_with_retry(f"{LAW_API_BASE}/lawService.do",
                                      {"OC": LAW_API_OC, "target": "ftc", "ID": decision_id, "type": "XML"})
        if res.status_code != 200:
            return None
        root = ET.fromstring(res.content)
        return {
            "이유": _t(root, "이유"),
            "주문": _t(root, "주문"),
            "피심정보내용": _t(root, "피심정보/피심정보내용"),
        }
    except Exception:
        print(f"[의결서 본문 조회 예외] id={decision_id}:\n{traceback.format_exc()}")
        return None


# ── 공정위 사건 검색 사이트(보조 출처) ─────────────────────────────────────
# 법제처 target=ftc는 공정위가 의결서를 올린 뒤 1~2주 늦게 들어온다(2026-11-17 확인:
# 11/12에 공정위에 올라온 한세모빌리티·셀트리온 의결서가 11/14 수집 때 법제처에 없었음).
# 공공데이터포털의 "공정거래위원회_결정문" API도 법제처 API로 가는 링크일 뿐이라,
# 공정위 사건 검색 화면(case.ftc.go.kr 의결서 목록)을 직접 읽어 법제처에 아직 없는
# 의결서만 채운다. 법제처 수집은 그대로 두고, 같은 의결서는 사건번호+의결일로 걸러
# 한 번만 넣는다(dedup_keys 참고).
# - 목록은 서버가 그린 HTML이고 한 페이지 10건, 의결일 최신순. 첫 접속에서 받은
#   쿠키가 있어야 열려서(없으면 같은 주소로 계속 되돌아감) Session으로 부른다.
# - 본문은 "개방문서" 보기(dscvHtmlView.do)가 의결서 전문을 HTML 글자로 준다
#   (주요사항·주문·이유). PDF를 풀 필요가 없다. 이 주소는 쿠키 없이도 열린다.
# - 한 의결서에 사건번호가 여러 개면 목록에 사건번호마다 한 줄씩 나오고 문서번호
#   (docId)가 같다 - 법제처처럼 사건번호를 ", "로 이어 한 건으로 합친다.
# - id는 "case-<docId>"로 둬서 법제처 일련번호(숫자)와 겹치지 않게 하고, 본문을
#   다시 읽을 때(AI요약 보완 등) 이 접두어로 출처를 구분한다.
FTC_SITE_BASE = "https://case.ftc.go.kr"
FTC_SITE_ID_PREFIX = "case-"
# 법제처가 늦는 기간이 1~2주라, 그보다 넉넉히 최근 이만큼만 본다(한 페이지 10건,
# 한 달에 30~40건 안팎이라 10페이지 남짓).
FTC_SITE_LOOKBACK_DAYS = 90
FTC_SITE_MAX_PAGES = 30
_FTC_SITE_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; news-dashboard collector)"}


def _hidden_value(block, name):
    m = re.search(rf'name="{name}"\s+value="([^"]*)"', block)
    return html_lib.unescape(m.group(1)).strip() if m else ""


def fetch_ftc_site_list(days=FTC_SITE_LOOKBACK_DAYS, max_pages=FTC_SITE_MAX_PAGES):
    """공정위 사건 검색의 의결서 목록을 최신순으로 훑어 최근 N일 이내만 모은다.
    접속이 안 되면(사이트 점검·해외 IP 차단 등) 빈 목록을 돌려줘 법제처 수집만 하게 한다."""
    cutoff = datetime.now(KST).date() - timedelta(days=days)
    session = requests.Session()
    session.headers.update(_FTC_SITE_HEADERS)
    docs = {}  # docId -> row (사건번호는 여러 개를 모은다)
    for page in range(1, max_pages + 1):
        try:
            res = session.get(f"{FTC_SITE_BASE}/ocp/co/ltfr.do", params={"pageIndex": page}, timeout=30)
            if res.status_code != 200:
                print(f"[공정위 사이트 목록 실패] {page}페이지: status={res.status_code}")
                collect_status.note("공정위 사이트 접속 안 됨(법제처 자료만 받음)")
                break
            text = res.text
        except Exception:
            print(f"[공정위 사이트 목록 예외] {page}페이지:\n{traceback.format_exc()}")
            collect_status.note("공정위 사이트 접속 안 됨(법제처 자료만 받음)")
            break
        rows = [b for b in re.split(r"<tr[\s>]", text) if 'name="csno"' in b]
        if not rows:
            if page == 1:
                print("[공정위 사이트 목록] 의결서 줄을 못 찾음 - 화면 구조가 바뀌었는지 확인 필요")
                collect_status.problem("공정위 사이트에서 의결서 목록을 못 읽음")
            break
        reached_cutoff = False
        for b in rows:
            d = parse_kr_date(_hidden_value(b, "apdate"))
            if not d:
                continue
            if d < cutoff:
                reached_cutoff = True
                continue
            # 개방문서(fn_htmlView) 옆 숨은 값 3개: docId, docCnvrMnNo(변환문서 번호), id
            m = re.search(r"fn_htmlView\(this\);[^>]*>\s*</a>\s*"
                          r'<input type="hidden" value="([^"]*)">\s*'
                          r'<input type="hidden" value="([^"]*)">\s*'
                          r'<input type="hidden" value="([^"]*)">', b)
            if not m or not m.group(2):
                continue  # 개방문서가 없는 건은 본문을 못 읽으니 법제처에 맡긴다
            doc_id, cnvr_no, open_id = m.groups()
            case_no = _hidden_value(b, "csno")
            if doc_id in docs:
                if case_no and case_no not in docs[doc_id]["사건번호목록"]:
                    docs[doc_id]["사건번호목록"].append(case_no)
                continue
            docs[doc_id] = {
                "id": FTC_SITE_ID_PREFIX + doc_id,
                "사건명": _hidden_value(b, "csname"),
                "사건번호목록": [case_no] if case_no else [],
                "의결번호": _hidden_value(b, "blno"),
                "날짜": f"{d.year}.{d.month}.{d.day}.",  # 법제처 표기("2026.10.16.")에 맞춘다
                "docId": doc_id, "docCnvrMnNo": cnvr_no,
                "상세링크": (f"{FTC_SITE_BASE}/ocp/co/openDocView.do?docTy=LTFR"
                         f"&docId={doc_id}&docCnvrMnNo={cnvr_no}&id={open_id}"),
            }
        if reached_cutoff:
            break
        time.sleep(0.5)
    rows = list(docs.values())
    for r in rows:
        r["사건번호"] = ", ".join(sorted(r.pop("사건번호목록")))
    return rows


def _html_to_text(fragment):
    fragment = re.sub(r"<i class='be-line-number'>.*?</i>", "", fragment, flags=re.S)
    fragment = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", fragment)
    fragment = re.sub(r"(?i)<br\s*/?>|</(div|p|tr|li)>", "\n", fragment)
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment)).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def fetch_ftc_site_detail(doc_id, cnvr_no):
    """개방문서 본문을 법제처 fetch_ftc_detail과 같은 모양({이유, 주문, 피심정보내용})으로
    돌려준다 - build_ftc_body·penalty_from_jumun·extract_prior_instance_ref를 그대로 쓰려고."""
    try:
        res = requests.get(f"{FTC_SITE_BASE}/com/dscv/dscvHtmlView.do",
                           params={"docId": doc_id, "docCnvrMnNo": cnvr_no},
                           headers=_FTC_SITE_HEADERS, timeout=30)
        if res.status_code != 200:
            return None
        page = res.text
    except Exception:
        print(f"[공정위 사이트 본문 예외] docId={doc_id}:\n{traceback.format_exc()}")
        return None
    start = page.find('id="article"')
    page = page[start:] if start >= 0 else page
    # 각주는 본문 중간에 말풍선(bx-pop footNote)으로 한 번, 문서 맨 끝(위원 서명 뒤)에
    # 목록(footnoteStyle)으로 또 한 번 나온다. 그대로 두면 build_ftc_body가 "이유" 뒷부분을
    # 결론으로 알고 각주만 잘라 보내서, 둘 다 빼고 결론까지만 남긴다.
    page = re.sub(r'(?s)<span class="bx-pop footNote">.*?</span>', "", page)
    foot = page.find('<div class="footnoteStyle">')
    page = page[:foot] if foot >= 0 else page
    # 항목 제목은 <div class='iemNmStyleN'>주문</div> 꼴(왼쪽 목차의 링크와 구분된다)
    heading = lambda word: re.search(rf"<div class='iemNmStyle\d+'>\s*{word}\s*</div>", page)
    m_jumun, m_iyu = heading("주\\s*문"), heading("이\\s*유")
    if not m_jumun:
        return {"이유": _html_to_text(page), "주문": "", "피심정보내용": ""}
    head = page[:m_jumun.start()]
    if m_iyu and m_iyu.start() > m_jumun.end():
        jumun, iyu = page[m_jumun.end():m_iyu.start()], page[m_iyu.end():]
    else:
        jumun, iyu = page[m_jumun.end():], ""
    return {"이유": _html_to_text(iyu), "주문": _html_to_text(jumun), "피심정보내용": _html_to_text(head)}


def fetch_any_ftc_detail(decision_id, link=""):
    """구분이 의결서인 기존 행의 본문을 출처에 맞게 다시 읽는다(id 접두어로 구분)."""
    if not str(decision_id).startswith(FTC_SITE_ID_PREFIX):
        return fetch_ftc_detail(decision_id)
    m = re.search(r"docCnvrMnNo=([^&]+)", link or "")
    if not m:
        return None
    return fetch_ftc_site_detail(decision_id[len(FTC_SITE_ID_PREFIX):], m.group(1))


def dedup_keys(case_no, date_str):
    """같은 의결서인지 비교할 열쇠들: (의결일, 사건번호 하나) 묶음.
    법제처는 사건번호 여러 개를 ", "로 이어 한 건으로 두고, 공정위 사이트는 사건번호마다
    한 줄이라 하나라도 겹치면 같은 의결서로 본다."""
    d = parse_kr_date(date_str)
    if not d:
        return set()
    return {(d, c.strip()) for c in str(case_no).split(",") if c.strip()}


def build_ftc_body(detail):
    """실제 조치(시정명령/과징금 등)는 "주문"(실측 중앙값 400자 안팎)에 적혀
    있는데, 기존엔 "이유 or 주문"이라 "이유"가 조금이라도 있으면 "주문"을
    통째로 빼버렸다. "이유"도 실측 중앙값이 1만자를 넘어 앞부분 6000자만
    잘라 보내면 맨 끝에 있는 결론이 통째로 날아간다 - OPUS 검토로 실제
    법제처 API 45건을 조회해 확인함(이유가 안 잘린 9건 중 7건은 조치유형
    추출 성공, 잘린 36건 중엔 5건만 성공). 그래서 주문을 맨 앞에 두고,
    이유는 앞(사실관계)+뒤(결론 부분)를 같이 잘라 붙인다."""
    iyu, jumun = detail.get("이유", ""), detail.get("주문", "")
    iyu_part = iyu if len(iyu) <= 3800 else iyu[:2200] + "\n…(중략)…\n" + iyu[-1600:]
    parts = []
    if jumun:
        # 2000자에서 잘랐더니 피심인 4곳짜리 주문(2,160자)의 마지막 회사 과징금이
        # 잘려 나갔다(2026-11-11, 2025제카1838). 주문은 길어도 수천 자라 넉넉히 둔다.
        parts.append(f"[주문]\n{jumun[:4000]}")
    if iyu_part:
        parts.append(f"[이유]\n{iyu_part}")
    return "\n".join(parts)


_AMOUNT_RE = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)\s*원")
# "가. 과징금액" / "가. 과징금액 : 88,000,000원" / "1. 과징금액" / "가. 납부금액: ..."
# 부터 "나. 납부기한" 앞까지가 과징금 목록이다. "과징금액을 A원에서 B원으로
# 변경한다"(이의신청 재결)처럼 뒤에 조사가 붙은 건 목록이 아니라 빼고, 납부기한이
# 뒤따르지 않는 것도 목록으로 보지 않는다.
_PENALTY_BLOCK_RE = re.compile(r"(?:과징금액|납부금액)(?![을이은의])(.{0,6000}?)납부기한", re.S)
# 납부기한 연기·분할납부 결정: "과징금 262,000,000원에 대하여 ... 분할납부를 허용한다."
_PENALTY_DEFER_RE = re.compile(r"과징금\s*(\d{1,3}(?:,\d{3})+)\s*원에\s*대하여")


def format_won(n):
    """747578000000 -> "7,475억 7,800만 원" (화면에 이미 쓰던 표기와 맞춤)."""
    jo, rest = divmod(n, 10 ** 12)
    eok, rest = divmod(rest, 10 ** 8)
    man, won = divmod(rest, 10 ** 4)
    parts = [f"{v:,}{u}" for v, u in ((jo, "조"), (eok, "억"), (man, "만")) if v]
    if won:
        parts.append(f"{won:,}")
    return (" ".join(parts) or "0") + " 원"


def penalty_from_jumun(jumun):
    """의결서 "주문"에서 과징금을 직접 읽어 합계를 만든다. 못 읽으면 "".

    AI에게 맡겼더니 피심인이 여러 곳이면 첫 회사 금액만 적었다(2026-11-11 확인:
    4개사 합계 7,475억 7,800만 원인 2025제카1838이 첫 회사 몫 2,341억 4,100만 원으로
    표시됨). 주문의 과징금 목록은 "1) 회사명 : 금액원"을 나열하는 고정 서식이라
    정규식으로 정확히 더할 수 있다(실제 의결서 172건으로 서식 확인). 금액이 표
    이미지로만 들어 있는 주문 등 못 읽는 경우는 빈 문자열을 돌려줘 AI 값을 쓰게 한다."""
    if not jumun:
        return ""
    amounts = []
    for block in _PENALTY_BLOCK_RE.findall(jumun):
        amounts += [int(a.replace(",", "")) for a in _AMOUNT_RE.findall(block)]
    if not amounts:
        amounts = [int(a.replace(",", "")) for a in _PENALTY_DEFER_RE.findall(jumun)][:1]
    amounts = [a for a in amounts if a > 0]
    if not amounts:
        return ""
    total = format_won(sum(amounts))
    return total if len(amounts) == 1 else f"{total} ({len(amounts)}곳 합계)"


def fetch_prec_detail(prec_id):
    try:
        res = get_law_api_with_retry(f"{LAW_API_BASE}/lawService.do",
                                      {"OC": LAW_API_OC, "target": "prec", "ID": prec_id, "type": "XML"})
        if res.status_code != 200:
            return None
        root = ET.fromstring(res.content)
        return {
            "판시사항": _t(root, "판시사항"),
            "판결요지": _t(root, "판결요지"),
            "판례내용": _t(root, "판례내용"),
        }
    except Exception:
        print(f"[판례 본문 조회 예외] id={prec_id}:\n{traceback.format_exc()}")
        return None


def analyze_decision_with_gemini(case_name, case_no, body_text):
    """의결서/판례 원문을 받아 2줄 요약 + (있으면) 과징금 또는 형량을 뽑는다.

    원심(하급심)과의 관계는 여기서 절대 판단·서술시키지 않는다 - 대조할 구조화된
    필드가 없어 AI가 틀려도(예: 파기/유지를 반대로 서술) 잡아낼 방법이 없기
    때문이다(extract_prior_instance_ref가 원문 그대로 인용하는 것과 역할을 나눔)."""
    if not GEMINI_API_KEY or not body_text:
        return {"summary": "", "penalty": "", "sentence": "", "measures": "", "quota_exceeded": False}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    prompt = f"""아래는 공정거래위원회 의결서/재결서 또는 법원 판례의 원문 일부입니다.
[사건명] {case_name}
[사건번호] {case_no}
[원문]
{body_text[:8000]}

다음 4가지를 JSON으로 답하세요.
1. summary: 반드시 (가) 문제된 행위가 무엇인지 + (나) 실제로 내려진 조치·결론이
   무엇인지 두 가지를 모두 담아 40~60자(공백 포함, 최대 65자)로 쓸 것. 화면
   카드는 기본 2줄만 보여주는데(모바일 기준 한 줄에 20자 안팎), "원사업자가",
   "피심인은", "~사업자가" 같은 당사자 일반명칭으로 문장을 시작하면 그 부분만
   보이고 정작 무슨 행위를 위반했는지가 잘려서 안 보인다 - 당사자 주어는
   생략하고 위반행위(또는 쟁점) 명사구로 문장을 바로 시작할 것.
   정중체("~합니다") 대신 개조식("~함/~했음/~임")으로 끝낼 것.
   - 배경·시장구조·기초사실만 서술하는 요약 금지. "기초사실 및 시장 현황을
     다룸", "~에 대한 건임", "~여부에 관한 건임"처럼 결과 없이 끝내지 말 것.
     조치·결론은 [주문] 부분에 적혀 있으니 그것을 근거로 쓸 것.
   - [주문]과 [이유] 어디에도 조치·결론이 안 보일 때만 "(결론 미기재)"로
     끝낼 것 - 없는 결과를 추측해서 지어내지 말 것.
   예(좋음): "계약서면 미교부 등으로 시정명령 및 과징금 부과됨"
   예(좋음): "하도급대금 60일 내 미지급으로 재발방지명령 및 지급명령 부과됨"
   예(나쁨): "계약서면을 교부하지 않아 시정명령을 받았습니다"
   예(나쁨): "7개 사업자의 부당한 공동행위 관련 기초사실 및 시장 현황을 다룸"
   예(나쁨, 당사자 주어로 시작): "원사업자가 목적물 수령일에 대한 하도급대금을
   60일 이내에 지급하지 않아 재발방지명령이 부과됨"
2. penalty: 과징금·벌금 액수가 원문에 명시돼 있으면 "4억 6,200만원"처럼 사람이
   읽기 쉬운 형태로. 피심인이 여러 곳이면 각 금액을 모두 더한 합계를 적을 것
   (첫 회사 금액만 적지 말 것). 명시돼 있지 않으면 빈 문자열.
3. sentence: 징역·집행유예 등 형사처벌 형량이 원문에 명시돼 있으면 그대로(예:
   "징역 1년, 집행유예 2년"). 없으면 빈 문자열.
4. measures: 실제로 내려진 조치를 다음 용어 중에서만 골라 쉼표로 구분해
   나열(예: "시정명령, 과징금"). 원문에 명시된 것만 적을 것 - 목록에 없는
   표현으로 바꿔 쓰거나 추측하지 말 것: 시정명령, 시정권고, 경고, 과징금,
   고발, 기각, 각하, 인용. 해당 없으면 빈 문자열.

주의: 원심/하급심과의 관계, 이 사건이 확정됐는지 여부는 절대 판단하거나 summary에
넣지 마세요 - 원문에 실제로 적힌 조치·처벌 내용만 요약하세요.

응답 형식: {{"summary": "...", "penalty": "...", "sentence": "...", "measures": "..."}}
"""
    try:
        payload = {"contents": [{"parts": [{"text": prompt}]}],
                   "generationConfig": {"response_mime_type": "application/json",
                                         "thinkingConfig": {"thinkingLevel": "low"}}}
        res = post_gemini_with_retry(url, payload)
        if res.status_code == 200:
            raw = res.json()['candidates'][0]['content']['parts'][0]['text'].strip()
            if raw.startswith("```json"):
                raw = raw[7:]
            if raw.startswith("```"):
                raw = raw[3:]
            if raw.endswith("```"):
                raw = raw[:-3]
            import json
            data = json.loads(raw.strip())
            return {"summary": data.get("summary", ""), "penalty": data.get("penalty", ""),
                    "sentence": data.get("sentence", ""), "measures": data.get("measures", ""),
                    "quota_exceeded": False}
        print(f"[결정문 AI 요약 오류] status={res.status_code} body={res.text[:200]}")
        # 429는 재시도해도 이 실행 안에서는 다시 같은 결과라, main()이 이 신호를 보고
        # 남은 건들의 Gemini 호출을 이번 실행에서 통째로 건너뛰게 한다(할당량 복구는
        # 다음 실행 때 기대 - 그때 이 레코드들은 AI요약이 비어있으니 자동으로 재시도됨).
        return {"summary": "", "penalty": "", "sentence": "", "measures": "", "quota_exceeded": res.status_code == 429}
    except Exception:
        print(f"[결정문 AI 요약 예외]\n{traceback.format_exc()}")
    return {"summary": "", "penalty": "", "sentence": "", "measures": "", "quota_exceeded": False}


def main():
    # 의결서/판례는 뉴스와 달리 일주일에 많아야 수십 건이라, daily.yml처럼 하루
    # 5번 다 돌 필요가 없다 - 주 1회, 토요일 06:01 실행 때만 실제로 수집하고
    # 나머지 4번(같은 날 07:12/07:47/12:01/18:01)과 평일은 그냥 건너뛴다.
    # daily.yml 쪽 스텝 자체는 다른 스텝들과 똑같이 매번 실행되지만(조건문을
    # 워크플로에 따로 안 둬서 관리 포인트를 줄임), 여기서 바로 종료하므로 API
    # 호출은 실제로 주 1번만 나간다.
    # 초기 백필 등으로 지금 당장 한 번 돌리고 싶을 때는 DECISIONS_SKIP_WAIT=true로
    # 위 요일 제한(="토요일까지 기다리기")을 건너뛸 수 있다(daily.yml의
    # skip_decisions_wait 입력을 통해 넘어옴 - 다른 skip_* 입력들과 이름 규칙을
    # 맞춰서 "체크=뭔가를 건너뛴다"로 통일했다).
    skip_wait = os.environ.get("DECISIONS_SKIP_WAIT", "").strip().lower() == "true"
    now = datetime.now(KST)
    started = collect_status.run_started()  # 단계가 아니라 실행 전체의 시작 시각
    if not skip_wait and not (started.weekday() == 5 and started.hour == 6):
        print(f"[결정문 수집] 주 1회(토요일 06시대)만 실행하도록 정해둬서, "
              f"이번 실행({started.strftime('%a %H:%M')})은 건너뜁니다.")
        return

    # 일수를 직접 정하고 싶을 때(초기 백필로 더 오래된 것까지 가져오기 등)는
    # DECISIONS_LOOKBACK_DAYS로 지정한다. 비워두면 아래에서 기존 데이터 시작일까지
    # 훑도록 정한다(LOOKBACK_DAYS 위 주석 참고).
    lookback_override = None
    override = os.environ.get("DECISIONS_LOOKBACK_DAYS", "").strip()
    if override:
        try:
            lookback_override = int(override)
        except ValueError:
            print(f"[경고] DECISIONS_LOOKBACK_DAYS='{override}' 가 숫자가 아니라 기본 범위를 씁니다.")

    if LAW_API_OC == "test":
        print("[경고] LAW_GO_KR_OC가 설정되지 않아 데모키(test)로 호출합니다 - "
              "체험용이라 정식 서비스에는 부적절하니 법제처에 정식 OC를 발급받아 "
              "시크릿으로 등록하세요(신청/문의 02-2109-6446).")

    existing = {}
    incomplete_rows = []  # AI요약이 비어있는 기존 행 - Gemini 할당량 초과 등으로 못 채웠던 것들
    if os.path.exists(DECISION_LIST_PATH) and os.path.getsize(DECISION_LIST_PATH) > 0:
        try:
            odf = pd.read_csv(DECISION_LIST_PATH, dtype=str, keep_default_na=False)
        except Exception:
            odf = pd.DataFrame()
    else:
        odf = pd.DataFrame()
    seen_cases = set()  # 의결서의 (의결일, 사건번호) - 법제처·공정위 사이트 사이 중복 거르기
    if not odf.empty:
        for _, r in odf.iterrows():
            existing[(r["구분"], r["id"])] = True
            if r["구분"] != "판례":
                seen_cases |= dedup_keys(r["사건번호"], r["날짜"])
            # AI요약이 통째로 빈 것뿐 아니라, 의결서/재결서인데 조치유형까지
            # 빈 것도 재시도 대상이다 - "주문"을 못 보고 배경 설명만 요약한
            # 건들(예: "...기초사실 및 시장 현황을 다룸")이라 build_ftc_body
            # 수정 전에 수집된 기존 데이터에 많이 남아있다(OPUS 검토로 발견).
            # 판례는 결론이 앞부분(판결요지)에 있어 이 문제가 거의 없으므로
            # 제외한다.
            incomplete = not str(r.get("AI요약", "")).strip() or (
                r["구분"] != "판례" and not str(r.get("조치유형", "")).strip()
            )
            if incomplete:
                incomplete_rows.append(r)

    def covered_days(is_prec):
        """이미 쌓인 데이터 중 가장 오래된 결정일/선고일까지의 일수(없으면 LOOKBACK_DAYS)."""
        if lookback_override is not None:
            return lookback_override
        if odf.empty:
            return LOOKBACK_DAYS
        dates = [parse_kr_date(v) for v in odf.loc[(odf["구분"] == "판례") == is_prec, "날짜"]]
        dates = [d for d in dates if d]
        if not dates:
            return LOOKBACK_DAYS
        return max(LOOKBACK_DAYS, (now.date() - min(dates)).days)

    ftc_days, prec_days = covered_days(False), covered_days(True)
    keywords = load_law_keywords()
    ftc_rows = fetch_ftc_list(days=ftc_days, max_pages=100)
    prec_rows = fetch_prec_list(keywords, days=prec_days, max_pages=50)
    print(f"[법제처 수집] 의결서/재결서 {len(ftc_rows)}건(최근 {ftc_days}일), "
          f"판례 {len(prec_rows)}건(최근 {prec_days}일) 조회")
    # 이미 쌓인 기간까지 다시 훑으므로 정상이면 0건일 수 없다. 키 오류는 200에 빈 목록으로 온다.
    ftc_listed, prec_listed = len(ftc_rows), len(prec_rows)
    if not ftc_listed:
        collect_status.problem("의결서 목록이 비어 있음")
    if not prec_listed:
        collect_status.problem("판례 목록이 비어 있음")

    # 이미 있는 건 빼고, 최신 결정일부터 한 실행에 NEW_PER_RUN_LIMIT건까지만 처리한다.
    # 판례는 키워드별로 따로 검색해 합친 목록이라 날짜순으로 다시 정렬한다.
    by_date_desc = lambda r: parse_kr_date(r["날짜"]) or date.min
    # 공정위 사이트에서 먼저 받아 둔 의결서는 법제처에 나중에 올라와도 다시 넣지 않는다.
    ftc_rows = sorted((r for r in ftc_rows if (r["문서유형"], r["id"]) not in existing
                       and not (dedup_keys(r["사건번호"], r["날짜"]) & seen_cases)),
                      key=by_date_desc, reverse=True)
    prec_rows = sorted((r for r in prec_rows if ("판례", r["id"]) not in existing),
                       key=by_date_desc, reverse=True)
    print(f"[법제처 수집] 새 결정문: 의결서/재결서 {len(ftc_rows)}건, 판례 {len(prec_rows)}건"
          f" (이번 실행은 구분별 최대 {NEW_PER_RUN_LIMIT}건)")
    ftc_rows, prec_rows = ftc_rows[:NEW_PER_RUN_LIMIT], prec_rows[:NEW_PER_RUN_LIMIT]

    new_records = []
    # Gemini 무료 할당량을 한 번 초과하면 이 실행 안에서는 재시도해도 계속 429만
    # 나므로(하루 한도라 복구되지 않음), 남은 건들은 법제처 API 호출·대기시간
    # 낭비 없이 통째로 건너뛴다 - AI요약이 비어있는 채로 저장되고, 다음 실행 때
    # 아래 incomplete_rows 재시도 루프가 자동으로 다시 채운다.
    quota_exhausted = False

    for row in ftc_rows:
        if quota_exhausted:
            break
        key = (row["문서유형"], row["id"])
        if key in existing:
            continue
        detail = fetch_ftc_detail(row["id"])
        if detail is None:
            continue
        body = build_ftc_body(detail)
        prior_ref = extract_prior_instance_ref(detail["이유"] + " " + detail["피심정보내용"])
        analysis = analyze_decision_with_gemini(row["사건명"], row["사건번호"], body)
        if analysis["quota_exceeded"]:
            quota_exhausted = True
        new_records.append({
            "구분": row["문서유형"], "id": row["id"], "사건명": row["사건명"],
            "사건번호": row["사건번호"], "날짜": row["날짜"], "기관법원": "공정거래위원회",
            "사건종류": "", "AI요약": analysis["summary"],
            "과징금": penalty_from_jumun(detail["주문"]) or analysis["penalty"],
            "형량": analysis["sentence"], "조치유형": analysis["measures"], "원심참조": prior_ref,
            "상세링크": f"{WORKER_LINK_BASE}?target=ftc&id={row['id']}",
            "과징금확인": "1",
        })
        seen_cases |= dedup_keys(row["사건번호"], row["날짜"])
        time.sleep(4.5)  # 무료 등급은 분당 15회 제한

    # 법제처에 아직 없는 최근 의결서를 공정위 사이트에서 채운다(FTC_SITE_BASE 위 주석 참고).
    # 법제처 몫을 먼저 처리해 seen_cases에 넣었으므로, 같은 실행에서 겹치면 법제처 것을 쓴다.
    site_rows = [] if quota_exhausted else fetch_ftc_site_list()
    site_new = sorted((r for r in site_rows if ("의결서", r["id"]) not in existing
                       and not (dedup_keys(r["사건번호"], r["날짜"]) & seen_cases)),
                      key=by_date_desc, reverse=True)
    print(f"[공정위 사이트] 최근 {FTC_SITE_LOOKBACK_DAYS}일 의결서 {len(site_rows)}건 조회, "
          f"법제처에 없는 것 {len(site_new)}건 (최대 {NEW_PER_RUN_LIMIT}건 처리)")
    for row in site_new[:NEW_PER_RUN_LIMIT]:
        if quota_exhausted:
            break
        detail = fetch_ftc_site_detail(row["docId"], row["docCnvrMnNo"])
        if detail is None or not (detail["주문"] or detail["이유"]):
            continue
        body = build_ftc_body(detail)
        prior_ref = extract_prior_instance_ref(detail["이유"] + " " + detail["피심정보내용"])
        analysis = analyze_decision_with_gemini(row["사건명"], row["사건번호"], body)
        if analysis["quota_exceeded"]:
            quota_exhausted = True
        print(f"[공정위 사이트 추가] {row['날짜']} {row['의결번호']} {row['사건명'][:30]}")
        new_records.append({
            "구분": "의결서", "id": row["id"], "사건명": row["사건명"],
            "사건번호": row["사건번호"], "날짜": row["날짜"], "기관법원": "공정거래위원회",
            "사건종류": "", "AI요약": analysis["summary"],
            "과징금": penalty_from_jumun(detail["주문"]) or analysis["penalty"],
            "형량": analysis["sentence"], "조치유형": analysis["measures"], "원심참조": prior_ref,
            "상세링크": row["상세링크"],
            "과징금확인": "1",
        })
        seen_cases |= dedup_keys(row["사건번호"], row["날짜"])
        time.sleep(4.5)

    for row in prec_rows:
        if quota_exhausted:
            break
        key = ("판례", row["id"])
        if key in existing:
            continue
        detail = fetch_prec_detail(row["id"])
        if detail is None:
            continue
        body = (detail["판결요지"] or detail["판시사항"]) + " " + detail["판례내용"]
        prior_ref = extract_prior_instance_ref(detail["판례내용"])
        analysis = analyze_decision_with_gemini(row["사건명"], row["사건번호"], body)
        if analysis["quota_exceeded"]:
            quota_exhausted = True
        new_records.append({
            "구분": "판례", "id": row["id"], "사건명": row["사건명"],
            "사건번호": row["사건번호"], "날짜": row["날짜"], "기관법원": row["법원명"],
            "사건종류": row["사건종류명"], "AI요약": analysis["summary"],
            "과징금": "", "형량": analysis["sentence"], "조치유형": analysis["measures"], "원심참조": prior_ref,
            "상세링크": f"{WORKER_LINK_BASE}?target=prec&id={row['id']}",
        })
        time.sleep(4.5)

    retried = 0
    if not quota_exhausted:
        for r in incomplete_rows:
            if quota_exhausted or retried >= RETRY_INCOMPLETE_LIMIT:
                break
            kind, rid = r["구분"], r["id"]
            if kind == "판례":
                detail = fetch_prec_detail(rid)
                if detail is None:
                    continue
                body = (detail["판결요지"] or detail["판시사항"]) + " " + detail["판례내용"]
            else:
                detail = fetch_any_ftc_detail(rid, r["상세링크"])
                if detail is None:
                    continue
                body = build_ftc_body(detail)
            analysis = analyze_decision_with_gemini(r["사건명"], r["사건번호"], body)
            if analysis["quota_exceeded"]:
                quota_exhausted = True
            if not analysis["summary"]:
                continue  # 이번에도 실패하면 다음 실행에 다시 시도(그대로 비워둠)
            retried += 1
            penalty = analysis["penalty"]
            if kind != "판례":
                penalty = penalty_from_jumun(detail["주문"]) or penalty
            new_records.append({
                "구분": kind, "id": rid, "사건명": r["사건명"], "사건번호": r["사건번호"],
                "날짜": r["날짜"], "기관법원": r["기관법원"], "사건종류": r["사건종류"],
                "AI요약": analysis["summary"], "과징금": penalty,
                "형량": analysis["sentence"], "조치유형": analysis["measures"],
                "원심참조": r["원심참조"], "상세링크": r["상세링크"],
                "과징금확인": "1" if kind != "판례" else "",
            })
            time.sleep(4.5)

    # 과징금을 주문에서 직접 읽기 전(2026-11-11 이전)에 AI가 적은 기존 의결서 과징금을
    # 한 번씩 다시 확인한다 - 피심인 여러 곳의 합계 대신 첫 회사 금액만 들어간 건이
    # 많았다. 법제처 본문 조회만 하고 Gemini는 부르지 않는다. 확인한 행은
    # "과징금확인"=1로 표시해 다음 실행부터는 건너뛴다.
    rechecked = 0
    if not odf.empty:
        if "과징금확인" not in odf.columns:
            odf["과징금확인"] = ""
        redone = {(r["구분"], r["id"]) for r in new_records}
        for idx, r in odf.iterrows():
            if rechecked >= PENALTY_RECHECK_LIMIT:
                break
            if r["구분"] == "판례" or str(r["과징금확인"]).strip() or (r["구분"], r["id"]) in redone:
                continue
            if not (str(r["과징금"]).strip() or "과징금" in str(r["조치유형"])):
                continue
            detail = fetch_any_ftc_detail(r["id"], r["상세링크"])
            if detail is None:
                continue
            fixed = penalty_from_jumun(detail["주문"])
            if fixed and fixed != r["과징금"]:
                print(f"[과징금 재확인] {r['사건번호']} {r['과징금']!r} → {fixed!r}")
                odf.at[idx, "과징금"] = fixed
            odf.at[idx, "과징금확인"] = "1"
            rechecked += 1
            time.sleep(0.5)
        if rechecked:
            print(f"[과징금 재확인] 기존 의결서 {rechecked}건 확인")

    if quota_exhausted:
        print("[경고] Gemini 무료 할당량을 초과해 이번 실행에서 남은 AI 요약을 건너뛰었습니다 - "
              "다음 실행 때 자동으로 재시도됩니다.")

    def record_status():
        if not ftc_listed and not prec_listed:
            collect_status.fail("decisions", "법제처에서 의결서·판례 목록을 받지 못함")
        else:
            collect_status.done("decisions")

    if not new_records and not rechecked:
        print("[법제처 수집 완료] 새로 추가할 건 없음")
        record_status()
        return

    new_df = pd.DataFrame(new_records)
    if new_df.empty:
        combined = odf
    elif not odf.empty:
        combined = pd.concat([odf, new_df], ignore_index=True)
    else:
        combined = new_df
    combined = combined.drop_duplicates(subset=["구분", "id"], keep="last")
    # 문자열 그대로 정렬하면 "2026.9..."가 "2026.10..."보다 앞에 와서 실제 날짜로 정렬한다.
    combined = combined.sort_values("날짜", ascending=False,
                                    key=lambda s: s.map(lambda v: parse_kr_date(v) or date.min))
    combined.to_csv(DECISION_LIST_PATH, index=False, encoding="utf-8-sig")
    added = len(new_records) - retried
    print(f"[법제처 수집 완료] 신규 {added}건 추가, AI요약 보완 {retried}건 → 누적 {len(combined)}건")
    record_status()


if __name__ == "__main__":
    collect_status.run("decisions", main)
