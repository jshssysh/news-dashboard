"""
news_list.csv + bill_list.csv + config/personnel.csv 를 읽어서 GitHub Pages에 올릴
정적 파일 세 장을 만든다.

  docs/index.html   화면 코드 (약 80KB) - 열자마자 골격이 뜬다
  docs/news.json    뉴스 데이터   - 페이지가 열리면서 바로 받는다
  docs/bills.json   법안 데이터   - 입법 탭을 볼 때만 받는다

예전에는 데이터를 전부 index.html 안에 박아 넣었는데, 그러다 보니 파일이 16MB가
됐다. 그 크기에서는 GitHub Pages(CDN)가 gzip 압축을 아예 안 해줘서 매번 16MB를
그대로 내려받게 됐다(실측: Content-Encoding 없음). 파일을 쪼개면
  - 첫 화면에 법안 9.8MB를 안 받고,
  - 파일이 작아져 CDN 압축이 걸릴 여지가 생기고,
  - 안 바뀐 파일은 브라우저 캐시(304)로 끝난다.

이 파일은 GitHub Actions(서버) 안에서만 돌고 브라우저에서는 순수 HTML/CSS/JS로만
동작하므로, 별도 서버나 런타임이 필요 없다(예전에는 Streamlit 앱을 같이 운영했지만
같은 화면을 두 벌 유지하는 부담 때문에 정적 대시보드로 일원화했다).
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone

import pandas as pd

import bill_issues
import paths  # 저장소 안 파일 경로(paths.py)
import collect_status  # 분야별 수집 성공·실패 기록

KST = timezone(timedelta(hours=9))

# 중요 키워드 반복/과징금 금액 추출은 화면(html_template.html)에서 자바스크립트로
# 처리하므로 여기선 쓰지 않는다. 예전에 파이썬 쪽에도 같은 로직이 있었지만 호출되지
# 않는 죽은 코드였어서 제거함.
# 삼성그룹·삼성물산은 2026-11-19에 지운 분류. 다음 뉴스 수집이 누적 CSV에서 지우기 전에
# 화면만 다시 만들어도 칩으로 나오지 않게 여기서도 뺀다(정리된 뒤 지워도 됨).
HIDDEN_CATEGORIES = ["공정위인사", "삼성그룹", "삼성물산"]

# 이슈 안 기사들의 최고 관련도가 이 점수 미만이면 화면에 안 보인다(데이터는 그대로 저장).
# 정답 데이터(eval/labels_20261014.csv, 200건) 기준: 5점 기준은 화면 기사의 51%가 무관
# 기사였고, 6점으로 올리면 38%로 줄면서 관련 기사는 3%만 빠졌다. 기사 단위로 자르면
# 같은 사건 묶음이 쪼개지므로 이슈 단위로 본다.
# "인사"는 관련도가 항상 5로 고정되고, "판단 실패"(점수 0)는 일부러 보여주는 것이라 예외.
DISPLAY_MIN_ISSUE_SCORE = 6

OUT_DIR = paths.DOCS_DIR
OUT_PATH = os.path.join(OUT_DIR, "index.html")
FOCUS_PAGE_PATH = os.path.join(OUT_DIR, "focus_bills.html")
FOCUS_PAGE_TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "focus_bills_template.html")
NEWS_JSON_PATH = os.path.join(OUT_DIR, "news.json")
BILLS_JSON_PATH = os.path.join(OUT_DIR, "bills.json")
MEMBERS_JSON_PATH = os.path.join(OUT_DIR, "members.json")
WARNINGS_JSON_PATH = os.path.join(OUT_DIR, "warnings.json")
DECISIONS_JSON_PATH = os.path.join(OUT_DIR, "decisions.json")
LAW_PENALTIES_JSON_PATH = os.path.join(OUT_DIR, "law_penalties.json")
SUBORDINATE_LAWS_JSON_PATH = os.path.join(OUT_DIR, "subordinate_laws.json")
# 법령 탭: 행정규칙·별표서식 목록(탭을 열 때 받음)과 조문 검색용 전문(검색할 때만 받음).
LAW_META_JSON_PATH = os.path.join(OUT_DIR, "law_meta.json")
LAW_TEXTS_JSON_PATH = os.path.join(OUT_DIR, "law_texts.json")
# 신구조문 대비는 법령마다 수 KB라 목록과 따로 두고, 화면이 처음 펼칠 때만 받는다.
SUBORDINATE_LAW_DIFFS_JSON_PATH = os.path.join(OUT_DIR, "subordinate_law_diffs.json")
LEGISLATIVE_NOTICES_JSON_PATH = os.path.join(OUT_DIR, "legislative_notices.json")
TEMPLATE_PATH = paths.HTML_TEMPLATE

# 법안 상세링크는 의안ID만 갈아 끼운 같은 주소라, 데이터에 담지 않고 화면에서 만든다.
BILL_LINK_PREFIX = "https://likms.assembly.go.kr/bill/billDetail.do?billId="


def nz(value, default=None):
    """CSV의 빈 칸은 pandas에서 NaN이 되는데, json.dumps는 이걸 그대로 `NaN`으로
    적는다. JSON 규격에는 없는 값이라 fetch().json() 이 통째로 실패한다
    (예전처럼 HTML 안에 박아 넣을 때는 자바스크립트 리터럴이라 그냥 통과했다).

    화면 쪽 실제 피해도 있었다. 대표이슈가 NaN이면 이슈 묶기에서 객체 키가
    문자열 "NaN"이 되면서, 서로 아무 관계 없는 기사들이 한 이슈로 뭉쳤다
    (2026-08-18 분석 실패분 192건이 그렇게 한 덩어리가 됐다)."""
    return default if pd.isna(value) else value

# 화면 필터의 최대 옵션이 "최근 30일"이므로, 그보다 넉넉하게 최근 N일치만 정적 HTML에 담는다.
# news_list.csv 자체는 계속 쌓이지만(현재 7MB+), 그 전체를 매번 페이지에 박아넣으면
# 로딩이 느려지고 파일이 비대해진다.
RECENT_DAYS_WINDOW = 35


# 홍보성 기사 점수 상한(2026-11-18). 채점 지시문(collect_news.SCORING_RULES)에 같은 기준을 넣었지만
# 이미 6~7점으로 저장된 기사가 많아(11/1~18 화면 기사 중 약 1,480건: 기업별 동반성장지수 등급 홍보,
# CP 선포식·준법교육, ESG 등급·인증·수상 홍보) 화면에서 한 번 더 깎는다. 데이터는 그대로 두므로
# 이 규칙을 지우면 원래 점수로 돌아간다. 동반성장위·공정위 발표나 문제가 된 기사는 그대로 둔다.
PROMO_CAPS = [
    (re.compile(r"자율준수|CP\s?(전용|선포|강화|도입|운영|교육)|준법(경영)?\s?(선포|교육|서약)|공정거래(법)?\s?(교육|아카데미)|준법\s?문화"), 4),
    (re.compile(r"동반성장지수|동반성장\s?데이|동반성장.{0,20}(최우수|우수|최고\s?등급|S등급)|명예기업|협력사.{0,6}감사패|동반성장상|협력사.{0,8}시상|파트너사.{0,12}(어워즈|AWARDS)|GWP\s?(어워즈|AWARDS)|우수\s?협력사.{0,6}(선정|시상)"), 5),
    (re.compile(r"CCM|소비자중심경영|부패방지|ISO\s?37\d{3}|PR\s?대상|IR\s?(대상|부문)|윤리경영\s?대상"
                r"|ESG.{0,30}?((?<![A-Za-z&])(A\+?|AA|AAA|B\+)(?![A-Za-z])|최고\s?등급|최상위\s?등급|등급\s?(동반\s?)?(획득|상향|상승|유지))"
                r"|지속가능경영\s?보고서.{0,20}(수상|최고|최우수|플래티넘)|LACP|ESG\s?Awards"
                r"|ESG.{0,20}(대상|최우수상|어워즈|어워드|표창|장관상)|K-ESG|MSCI.{0,12}(등급|AAA)|\d+년\s?연속\s?'?(A\+?|AA+)'?\s?등급"
                r"|(A|B)\+?\s?등급\s?획득"), 3),
    # 협회·단체의 총회·워크숍·강습회·표창 같은 행사 소식(2026-12-14). 채점 규칙은 행사·표창 홍보를 5점 이하로 두는데,
    # 전문건설협회 이슈 27건이 6점으로 하도급 탭에 올라 있었다. 주주총회(상법)는 협회 이름이 앞에 없어 걸리지 않는다.
    (re.compile(r"(협회|협의회|전건협|건협|시회|도회|지회|협동조합|연합회|중앙회)[^.]{0,40}(정기총회|총회|사업계획|강습회|표창|워크숍|실무협의회)"), 5),
]
PROMO_KEEP = re.compile(r"^\s*\[?(동반위|동반성장위|공정위|공정거래위)|동반성장위원회.{0,10}(발표|공개|평가 결과)"
                        r"|서스틴베스트|미흡|하락|하향|강등|낙제|저등급|최하위|[CD]등급|제외|취소|논란|의혹|실효성|담합|과징금|제재")
# 여러 기업을 묶은 결과 기사(44곳 최우수 등)는 남긴다. "LG이노텍, … 협력사 130곳"처럼 한 회사로 시작하면 홍보로 본다.
PROMO_COUNT = re.compile(r"\d{2,}\s?(곳|개사|개\s?기업)(?!\s?중)")
PROMO_ONE_COMPANY = re.compile(r"^\s*[^,…\[\]'\"‘“]{1,20},")


PUBLIC_SAFETY_PR = re.compile(r"공공\s?(건설|공사)\S*\s?안전(관리)?|안전관리\s?수준\s?평가|동절기\s?(공사|시공)\s?중지"
                              r"|겨울철\s?건설현장|건설현장.{0,10}(한랭질환|안전\s?점검)")
PUBLIC_SAFETY_PR_KEEP = re.compile(r"사망|숨져|숨진|사고|붕괴|추락|중대재해|과징금|영업정지|처벌|기소")


def promo_cap(title, category):
    """홍보성 기사면 화면 점수 상한, 아니면 None. 인사는 뺀다."""
    if category == "인사":
        return None
    t = str(title or "")
    # 공공 건설현장 안전관리 평가 발표·지자체 동절기 공사중지·현장 안전점검 안내(2026-12-16).
    # 새 노동 검색어로 들어와 13건이 6점으로 노동 탭에 올랐다. '미흡·낙제·최하위'가 제목에 있어
    # 아래 PROMO_KEEP에 걸리므로 그보다 먼저 본다. 사고·처벌 기사는 남긴다.
    if PUBLIC_SAFETY_PR.search(t) and not PUBLIC_SAFETY_PR_KEEP.search(t):
        return 5
    if PROMO_KEEP.search(t) or (PROMO_COUNT.search(t) and not PROMO_ONE_COMPANY.match(t)):
        return None
    for pat, cap in PROMO_CAPS:
        if pat.search(t):
            return cap
    return None


# '인사' 분야 정리(2026-12-04). 수집 프롬프트는 "공정위·국토부·환경부·노동부·중기부·대한상의·한경협·경총의
# 임원급 이상 인사·부고"만 인사로 두라고 하지만, Gemini가 "인사말"·"인사혁신처"·"국내외 인사 참석"처럼 단어만
# 든 기사와 금융사 CEO 인선·오너 일가 기사까지 인사로 분류해 왔다(12/03 인사 54카드 중 8개 기관 표시는 19개).
# 인사는 점수가 5로 고정돼 지배구조로 가야 할 기사가 뒤로 밀리므로, 화면에서 한 번 더 걸러 옮긴다.
# 데이터(news_list.csv)는 그대로 둔다. 수집 쪽 프롬프트도 같이 고쳤으니 새 기사는 점차 줄어든다.
PERSONNEL_ORGS = re.compile(r"공정위|공정거래위원회|국토부|국토교통부|환경부|기후에너지환경부|기후부|고용노동부|노동부"
                            r"|중기부|중소벤처기업부|대한상의|대한상공회의소|한경협|한국경제인협회|경총|한국경영자총협회")
PERSONNEL_ACTION = re.compile(r"임명|승진|선임|내정|전보|취임|이임|퇴임|사의|발령|신임|부고|별세|빈소|부친상|모친상|장모상|빙부상"
                              r"|인사\s?(단행|발령|발표|조치|이동)|정기\s?인사|임원\s?인사|고위직|1급|2급|국장급|과장급"
                              r"|\[인사|\[부고|인사추적|인사키워드|연임|후보\s?추천")
PERSONNEL_NOISE = re.compile(r"인사말|인사혁신처|인사처|균형인사|국내외 인사|주요 인사|각계 인사|인사\s?\d+\s?여?명|인사들")
PERSONNEL_FINANCE = re.compile(r"은행|금융지주|금융그룹|하나금융|신한금융|KB금융|우리금융|농협금융|증권|카드|보험|캐피탈|저축은행|지주")
PERSONNEL_FINANCE_ROLE = re.compile(r"대표|행장|회장|사장|CEO|부행장|임원|인사|내정|선임|발탁|추천|연임|후보|수장")
PERSONNEL_OWNER = re.compile(r"오너|총수|승계|경영권|이사회|사익|(?<!부)회장|장녀|장남|[23]세|경영\s?참여|경영\s?중심")
FINANCE_GROUPS = [("하나", "하나금융"), ("신한", "신한금융"), ("KB|국민", "KB금융"), ("우리", "우리금융"),
                  ("농협|NH", "농협금융"), ("BNK", "BNK금융"), ("iM|DGB", "iM금융"), ("JB", "JB금융")]


# 칼럼·연재·인물 소개 점수 상한(2026-12-07). 채점 규칙은 "일반 칼럼·인물 소개는 5점 이하"인데 Gemini가 지키지 않는다.
# 12/07 오늘 주요 내용 1위(10점)가 '[이용약관] 8장. 정거장은…'이라는 연재 칼럼이었다 - 네이버 발췌에 배민·쿠팡이츠
# 과징금 얘기가 있어 그 발췌만 보고 10점을 줬다. 사설·칼럼은 우리 주제를 다루는 좋은 글이 많아(7점 이상 45건 중 대부분) 지우지 않고 7점까지만 둔다 - 8점 이상은 사건 기사 몫.
COLUMN_CAPS = [
    (re.compile(r"^\s*\[[^\]]+\]\s*제?\d+\s*(장|화|회|편|부)\b"), 4),      # 연재 에세이·소설
    (re.compile(r"^\s*\[(Who\s?Is\s?\??|프로필)"), 5),                      # 인물 소개
    (re.compile(r"^\s*[\[\(](사설|칼럼|데스크\s?(칼럼|시각|벼리)?|기자수첩|기자의\s?눈|기고|시평|논단|오피니언|독자|시론|특별기고)[\]\)]"
                r"|^\s*\[[가-힣\s]{1,8}의\s[가-힣\s]{1,12}\]"), 7),            # 사설·칼럼·기고
]
SINGLETON_MIN_SCORE = 7
SINGLETON_MIN_OVERLAP = 0.10


def column_cap(title, category):
    if category == "인사":
        return None
    t = str(title or "")
    for pat, cap in COLUMN_CAPS:
        if pat.search(t):
            return cap
    return None


def _bigrams(text):
    t = re.sub(r"[^가-힣A-Za-z0-9]", "", str(text or ""))
    return {t[i:i + 2] for i in range(len(t) - 1)}


def cap_unmatched_singletons(df):
    """기사가 하나뿐인 이슈의 7점 이상 기사 중 제목이 이슈 이름·요약과 거의 안 겹치면 6점으로 누른다.
    네이버 발췌(검색어 근처 몇 줄)에 우리 주제가 한 줄 나올 뿐 기사 본문은 딴 이야기인 경우(정치 칼럼에 쿠팡 제재 한 줄,
    브리핑·기업기상도 모음)가 이렇게 걸러진다. 11/20 이후 단독 8점 이상 211건 중 42건이 겹침 0.10 미만이었다.
    기사가 더 붙는 이슈는 건드리지 않는다. 지우지는 않고 6점으로만 눌러 화면에는 남긴다."""
    if df.empty:
        return df
    counts = df['대표이슈'].map(df['대표이슈'].value_counts())
    mask = ((df['중요도'] >= SINGLETON_MIN_SCORE) & (counts == 1) & df['대표이슈'].notna()
            & (df['분야'] != '인사') & (df['논조'] != '판단 실패'))
    if not mask.any():
        return df
    df = df.copy()
    summaries = df['AI요약'] if 'AI요약' in df.columns else pd.Series('', index=df.index)
    for idx in df.index[mask]:
        tb = _bigrams(df.at[idx, '제목'])
        if not tb:
            continue
        ref = _bigrams(f"{df.at[idx, '대표이슈']} {summaries.at[idx]}")
        if len(tb & ref) / len(tb) < SINGLETON_MIN_OVERLAP:
            df.at[idx, '중요도'] = 6
    return df


SINGLETON_NAME_MIN_OVERLAP = 0.15


def _title_as_card_name(title, limit=28):
    t = re.sub(r"\s*[\[\(【][^\]\)】]*[\]\)】]\s*", " ", str(title or ""))
    t = re.sub(r"\s*(…|\.\.\.|···|⋯)\s*", "…", t).strip(" …-")
    t = re.sub(r"\s+", " ", t)
    return t[:limit].rstrip() + ("…" if len(t) > limit else "")


def rename_unmatched_singletons(df):
    """기사가 하나뿐인 카드의 이름이 그 기사 제목과 거의 안 겹치면 제목을 카드 이름으로 쓴다(2026-12-31).
    Gemini가 결산·사설·연재처럼 여러 소식을 묶은 기사에 최근 이슈 이름 하나를 골라 붙여, 12/31 하루에만
    '[코스피 2026년 결산] 외국인 232조원 순매도'에 '상장사 상법 개정', '[올해의 10대 뉴스] 롤러코스피'에
    '노란봉투법 시행 노사관계', '[유럽스타트업열전]'에 '우버 기업결합 사전심사' 같은 이름이 붙었다.
    한 건짜리 카드는 제목이 곧 내용이라 제목을 쓰면 틀릴 일이 없다. 데이터는 그대로 둔다."""
    if df.empty:
        return df
    counts = df['대표이슈'].map(df['대표이슈'].value_counts())
    mask = (counts == 1) & df['대표이슈'].notna() & (df['분야'] != '인사')
    if not mask.any():
        return df
    df = df.copy()
    for idx in df.index[mask]:
        nb = _bigrams(df.at[idx, '대표이슈'])
        if not nb:
            continue
        if len(nb & _bigrams(df.at[idx, '제목'])) / len(nb) < SINGLETON_NAME_MIN_OVERLAP:
            new = _title_as_card_name(df.at[idx, '제목'])
            if len(new) >= 4:
                df.at[idx, '대표이슈'] = new
    return df


def tidy_personnel_issue_names(df):
    """인사가 아닌 분야로 옮긴 기사의 이슈 이름이 "○○○ 인사"면(인사 분류가 붙여 준 인물 이름) 알아볼 수 있는 이름으로 바꾼다.
    Gemini가 지은 화면 이름이 있으면 그 이름에서 '인사 및'만 빼고, 없으면 대표 기사 제목 앞부분을 쓴다."""
    if df.empty:
        return df
    pat = re.compile(r"^(.+?)\s*인사$")
    todo = df[(df['분야'] != '인사') & df['대표이슈'].astype(str).str.match(pat)]
    if todo.empty:
        return df
    df = df.copy()
    names = load_issue_display_names()
    for issue, g in todo.groupby('대표이슈'):
        disp = names.get(issue)
        if disp:
            new = re.sub(r"\s*인사\s*및\s*", " ", disp).strip() if '인사' in disp else disp
        else:
            top = g.sort_values('중요도', ascending=False).iloc[0]['제목']
            t = re.sub(r"^\s*[\[\(][^\]\)]*[\]\)]\s*", "", str(top))
            t = re.split(r"…|\.\.\.| - ", t)[0].strip()
            new = t[:24].rstrip() + ("…" if len(t) > 24 else "")
        if new and new != issue:
            df.loc[g.index, '대표이슈'] = new
    return df


def reclassify_personnel(title, summary, issue):
    """분야가 '인사'인 기사 하나를 보고 인사로 둘 만하면 None, 아니면 (새 분야, 점수 하한, 새 이슈명)."""
    t, sm = str(title or ""), str(summary or "")
    if (PERSONNEL_ACTION.search(t) and PERSONNEL_ORGS.search(t + " " + sm)
            and not PERSONNEL_NOISE.search(t)):
        return None
    if PERSONNEL_NOISE.search(t):
        return ("기타", 0, None)
    if (PERSONNEL_FINANCE.search(t) and PERSONNEL_FINANCE_ROLE.search(t)
            and not re.search(r"금융위|금감원|금융감독원", t)):
        # 같은 인선을 기사마다 인물 이름으로 따로 묶은 카드(하나금융 CEO 인선 15개)가 지배구조 탭을 덮지 않게 그룹별로 모은다
        for pat, name in FINANCE_GROUPS:
            if re.search(pat, t):
                return ("지배구조", 6, f"{name} 임원 인선")
        return ("지배구조", 6, None)
    if PERSONNEL_OWNER.search(t):
        return ("지배구조", 6, None)
    return ("기타", 0, None)


def apply_personnel_cleanup(df):
    if df.empty or '분야' not in df.columns:
        return df
    df = df.copy()
    summaries = df['AI요약'] if 'AI요약' in df.columns else pd.Series('', index=df.index)
    for idx in df.index[df['분야'] == '인사']:
        r = reclassify_personnel(df.at[idx, '제목'], summaries.at[idx], df.at[idx, '대표이슈'])
        if r is None:
            continue
        cat, floor, issue = r
        df.at[idx, '분야'] = cat
        if floor:
            df.at[idx, '중요도'] = max(int(df.at[idx, '중요도']), floor)
        if issue:
            df.at[idx, '대표이슈'] = issue
    return df


def load_data():
    try:
        df = pd.read_csv(paths.NEWS_LIST)
    except Exception:
        return pd.DataFrame()
    # format을 명시하지 않으면, 옛 데이터의 발행일시="" 같은 불규칙한 값 때문에 pandas가
    # 빠른 벡터 파싱 대신 행 단위 dateutil 파싱으로 전환되어 3만행 이상에서 수 분씩 걸릴 수 있다.
    df['dt'] = pd.to_datetime(df['수집일자'], format='%Y-%m-%d %H:%M', errors='coerce')
    df['date_str'] = df['dt'].dt.strftime('%Y/%m/%d')
    if '중요도' not in df.columns:
        df['중요도'] = 5
    df['중요도'] = pd.to_numeric(df['중요도'], errors='coerce').fillna(5).astype(int)
    # 홍보성 기사는 저장된 점수와 상관없이 화면 점수 상한을 둔다(promo_cap 주석).
    caps = [promo_cap(t, c) for t, c in zip(df['제목'], df['분야'])]
    capped = [min(v, cap) if cap is not None else v for v, cap in zip(df['중요도'], caps)]
    df['중요도'] = capped
    df = apply_personnel_cleanup(df)
    df = tidy_personnel_issue_names(df)
    ccaps = [column_cap(t, c) for t, c in zip(df['제목'], df['분야'])]
    df['중요도'] = [min(v, cap) if cap is not None else v for v, cap in zip(df['중요도'], ccaps)]
    df['pub_dt'] = pd.to_datetime(df['발행일시'], format='%Y-%m-%d %H:%M', errors='coerce') if '발행일시' in df.columns else pd.NaT
    df = df[~df['분야'].isin(HIDDEN_CATEGORIES)]
    # "미분석"은 skip_ai 개발/테스트 실행이 남긴 더미 데이터라 대시보드에 절대 노출하지 않는다
    # (건수 집계에도 안 잡히게, 애초에 여기서 걸러낸다)
    df = df[df['논조'] != '미분석']

    cutoff = datetime.now(KST).replace(tzinfo=None) - timedelta(days=RECENT_DAYS_WINDOW)
    # 상시 모니터링 주제(watch_topics.csv)는 시작일부터 기간이 지나도 남긴다
    watch_topics = load_watch_topics()
    df = df[(df['dt'] >= cutoff) | watch_topic_keep_mask(df, watch_topics)]

    df = apply_issue_merge_rules(df)
    df = cap_unmatched_singletons(df)
    df = rename_unmatched_singletons(df)
    df, watch_cats = apply_watch_topics(df, watch_topics)

    issue_max = df.groupby('대표이슈')['중요도'].transform('max')
    # 상시 모니터링 주제(watch_topics.csv)는 점수가 낮아도 빠짐없이 보여 준다
    exempt = (df['분야'] == '인사') | (df['논조'] == '판단 실패') | df['대표이슈'].isna() | df['분야'].isin(watch_cats)
    df = df[exempt | (issue_max >= DISPLAY_MIN_ISSUE_SCORE)]

    # 여러 당사자 기사가 묶인 이슈는 collect_news.py가 지은 공통 이름으로 보여 준다(issue_display_names.csv).
    # 데이터(news_list.csv)의 대표이슈는 그대로라, 덮어쓰기(config/news_overrides.csv)는 원래 이름으로 쓴다.
    # 합치기 규칙(issue_merge_rules.csv)으로 사람이 정한 카드 이름은 덮지 않는다
    # (규칙 이름이 원래 이슈 이름과 같으면 그 이슈의 자동 표시 이름이 합친 카드 전체 이름을 바꿔 버렸다).
    names = load_issue_display_names()
    rule_names = {r[4] for r in load_issue_merge_rules()}
    if names:
        df['대표이슈'] = df['대표이슈'].map(
            lambda t: names.get(t, t) if isinstance(t, str) and t not in rule_names else t)
    return df


def load_issue_merge_rules():
    """config/issue_merge_rules.csv: 수집일이 [시작일, 끝일]이고 제목이 패턴(정규식)에 맞는 기사를
    (또는 대표이슈가 이슈패턴에 맞는) 기사를 '합칠이슈'로 보여 준다. 두 패턴을 다 적으면 둘 다 맞아야 하고, 하나는 비워도 된다. 같은 발표를 회사마다 따로 쓴 기사(동반성장지수 등)가 회사별 카드로
    쪼개질 때 링크를 하나씩 적지 않고 한 줄로 모으려고 둔다. 데이터는 그대로 두고 화면에만 반영한다."""
    path = paths.ISSUE_MERGE_RULES
    if not os.path.exists(path):
        return []
    try:
        rdf = pd.read_csv(path, dtype=str, keep_default_na=False, encoding='utf-8-sig')
    except Exception as e:
        print(f"[이슈 합치기 규칙 읽기 예외 - 건너뜀] {e}")
        return []
    rules = []
    for _, r in rdf.iterrows():
        try:
            start = pd.to_datetime(r['시작일'])
            end = pd.to_datetime(r['끝일']) + timedelta(days=1)
            tpat = re.compile(r['제목패턴']) if r.get('제목패턴') else None
            ipat = re.compile(r['이슈패턴']) if r.get('이슈패턴') else None
        except Exception as e:
            print(f"[이슈 합치기 규칙 오류 - 이 줄 건너뜀] {r.get('합칠이슈')}: {e}")
            continue
        if r['합칠이슈'] and (tpat or ipat):
            rules.append((start, end, tpat, ipat, r['합칠이슈']))
    return rules


def apply_issue_merge_rules(df):
    rules = load_issue_merge_rules()
    if not rules or df.empty:
        return df
    df = df.copy()
    exempt = df['분야'].isin(['인사'])
    for start, end, tpat, ipat, target in rules:
        match = pd.Series(True, index=df.index)
        if tpat is not None:
            match &= df['제목'].fillna('').str.contains(tpat)
        if ipat is not None:
            match &= df['대표이슈'].fillna('').str.contains(ipat)
        hit = (~exempt) & (df['dt'] >= start) & (df['dt'] < end) & match
        if hit.any():
            df.loc[hit, '대표이슈'] = target
    return df


def load_watch_topics():
    """config/watch_topics.csv: 상시 모니터링 주제(분야, 시작일, 패턴). 2026-12-21 자본시장대전환위원회부터.
    같은 분야 줄이 여러 개면(위원별 이름 패턴 등) 패턴을 하나로 합친다. 시작일 이후 기사는
    화면 기간(RECENT_DAYS_WINDOW)이 지나도 남긴다. 반환: [(분야, 시작일 Timestamp|None, 정규식)]"""
    path = paths.WATCH_TOPICS
    if not os.path.exists(path):
        return []
    try:
        wdf = pd.read_csv(path, dtype=str, keep_default_na=False, encoding='utf-8-sig')
    except Exception as e:
        print(f"[모니터링 주제 읽기 예외 - 건너뜀] {e}")
        return []
    parts, starts = {}, {}
    for _, r in wdf.iterrows():
        cat, pat = r.get('분야', ''), r.get('패턴', '')
        if not (cat and pat):
            continue
        try:
            re.compile(pat)
        except Exception as e:
            print(f"[모니터링 주제 패턴 오류 - 이 줄 건너뜀] {cat}: {e}")
            continue
        parts.setdefault(cat, []).append(f"(?:{pat})")
        st = pd.to_datetime(r.get('시작일') or None, errors='coerce')
        if pd.notna(st):
            starts[cat] = min(starts.get(cat, st), st)
    return [(cat, starts.get(cat), re.compile('|'.join(ps))) for cat, ps in parts.items()]


def watch_topic_keep_mask(df, topics):
    """화면 기간이 지난 기사 중 모니터링 주제(시작일 이후)에 해당해 남길 기사."""
    keep = pd.Series(False, index=df.index)
    if not topics or df.empty:
        return keep
    text = df['제목'].fillna('') + ' ' + df['AI요약'].fillna('') + ' ' + df['대표이슈'].fillna('').astype(str)
    for _, start, pat in topics:
        if start is None:
            continue
        keep |= (df['dt'] >= start) & text.map(lambda t: bool(pat.search(t)))
    return keep


def apply_watch_topics(df, topics):
    """모니터링 주제에 해당하는 기사를 그 분야로 옮긴다(화면에만 반영, 데이터는 그대로).
    AI가 매기는 분야는 날마다 흔들려 자대위 기사가 지배구조·상법으로 갈라졌으므로 패턴으로 정한다.
    - 제목·AI요약이 패턴에 맞는 기사(시작일 이후)는 그 분야로 옮긴다.
    - 이슈(카드)는 한 분야에만 있어야 칩 건수와 목록이 맞는다. 이슈 이름이 패턴에 맞거나
      기사 절반 이상이 맞으면 그 이슈 기사 전부를 옮기고, 아니면 맞는 기사만
      '자대위 · 원래 이슈' 카드로 떼어 낸다."""
    if not topics or df.empty:
        return df, []
    df = df.copy()
    text = df['제목'].fillna('') + ' ' + df['AI요약'].fillna('')
    issue = df['대표이슈'].fillna('')
    failed = (df['논조'] == '판단 실패') | df['대표이슈'].isna()
    taken = pd.Series(False, index=df.index)
    for cat, start, pat in topics:
        in_range = (df['dt'] >= start) if start is not None else pd.Series(True, index=df.index)
        hit = text.map(lambda t: bool(pat.search(t))) & ~taken & in_range
        share = hit.groupby(issue).transform('mean')
        whole = ~failed & ~taken & in_range & (issue.map(lambda t: bool(pat.search(t))) | (share >= 0.5))
        whole_issue = whole.groupby(issue).transform('any') & ~failed & ~taken
        split = hit & ~whole_issue & ~failed
        df.loc[whole_issue | (hit & failed), '분야'] = cat
        df.loc[split, '분야'] = cat
        df.loc[split, '대표이슈'] = f"{cat} · " + issue[split]
        taken |= whole_issue | hit
        print(f"[모니터링 주제] {cat}: {int((whole_issue | hit).sum())}건")
    return df, [c for c, _, _ in topics]


def load_issue_display_names():
    path = paths.ISSUE_DISPLAY_NAMES
    if not os.path.exists(path):
        return {}
    try:
        ndf = pd.read_csv(path, dtype=str, keep_default_na=False)
        return {r["이슈"]: r["표시이름"] for _, r in ndf.iterrows() if r["이슈"] and r["표시이름"]}
    except Exception:
        return {}


def load_personnel():
    path = paths.PERSONNEL
    if not os.path.exists(path):
        return []
    try:
        pdf = pd.read_csv(path, comment="#")
    except Exception:
        return []
    records = []
    for _, row in pdf.iterrows():
        records.append({
            "dept": nz(row.get("부서"), ""),
            "role": nz(row.get("직책"), ""),
            "name": nz(row.get("담당자"), ""),
            "start": None if pd.isna(row.get("시작일")) else str(row.get("시작일")),
            "end": None if pd.isna(row.get("종료일")) else str(row.get("종료일")),
            "source": None if pd.isna(row.get("출처링크")) else str(row.get("출처링크")),
            "verified": pd.isna(row.get("확인상태")) or str(row.get("확인상태")) != "자동감지",
        })
    return records


def load_cluster_warnings():
    """collect_news.py가 남긴 cluster_warnings.csv를 읽는다 - 이슈 하나에 기사가 비정상적으로
    몰려 클러스터링 이상이 의심된 날짜/카테고리 기록(기사 자체는 정상 저장됨, 참고용
    표시일 뿐). 화면은 이걸로 카테고리 칩 옆에 "!" 표시를 남긴다. news.json과 같은
    최근 창(RECENT_DAYS_WINDOW)만 남긴다."""
    path = paths.CLUSTER_WARNINGS
    if not os.path.exists(path):
        return []
    try:
        wdf = pd.read_csv(path)
    except Exception:
        return []
    cutoff = (datetime.now(KST) - timedelta(days=RECENT_DAYS_WINDOW)).strftime("%Y-%m-%d")
    wdf = wdf[wdf["날짜"].astype(str) >= cutoff]
    return [
        {
            "date": nz(row.get("날짜"), ""),
            "category": nz(row.get("카테고리"), ""),
            "issue": nz(row.get("이슈명"), ""),
            "count": int(row["건수"]) if pd.notna(row.get("건수")) else 0,
            "reason": nz(row.get("사유"), "몰림"),  # 사유 칸이 생기기 전 기록은 전부 "몰림"
        }
        for _, row in wdf.iterrows()
    ]


def load_decisions():
    """collect_decisions.py가 쌓은 decision_list.csv(공정위 의결서/재결서 + 관련
    법원 판례)를 읽는다. 뉴스처럼 매일 대량으로 쌓이는 게 아니라 무기한 누적해도
    당분간 용량 문제가 없어서(참고: RECENT_DAYS_WINDOW 같은 최근 창을 안 둠),
    쌓인 걸 전부 최신순으로 내려보낸다. 원심(하급심) 관계는 자동으로 잇지 않고
    collect_decisions.py가 원문에서 그대로 뽑아둔 문구만("원심참조") 있으면 같이
    보여준다 - 화면에서도 AI가 관계를 재서술하지 않는다."""
    path = paths.DECISION_LIST
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    try:
        ddf = pd.read_csv(path, dtype=str, keep_default_na=False)
    except Exception:
        return []
    # 날짜가 "2026.10.1." 같은 문자열이라 그대로 정렬하면 "2026.9..."가
    # "2026.10..."보다 앞에 온다 - 실제 날짜로 바꿔서 정렬한다.
    ddf = ddf.sort_values("날짜", ascending=False, key=lambda s: pd.to_datetime(
        s.str.strip().str.rstrip("."), format="%Y.%m.%d", errors="coerce"))
    return [
        {
            "kind": nz(row.get("구분"), ""),
            "title": nz(row.get("사건명"), ""),
            "caseNo": nz(row.get("사건번호"), ""),
            "date": nz(row.get("날짜"), "").rstrip("."),
            "org": nz(row.get("기관법원"), ""),
            "caseType": nz(row.get("사건종류"), ""),
            "summary": nz(row.get("AI요약"), ""),
            "penalty": nz(row.get("과징금"), ""),
            "sentence": nz(row.get("형량"), ""),
            "measures": nz(row.get("조치유형"), ""),
            "priorRef": nz(row.get("원심참조"), ""),
            "link": nz(row.get("상세링크"), ""),
        }
        for _, row in ddf.iterrows()
    ]


def law_deep_link(law_name, article_label):
    """법제처 공식 조문 딥링크(OC 인증키 불필요, 누구나 접근 가능)를 만든다.
    조문라벨은 "제25조의3(과징금)"처럼 괄호 제목이 붙어있는데, 링크 경로에는
    번호 부분만 써야 한다(예: "제25조의3")."""
    bare = article_label.split("(")[0].strip()
    from urllib.parse import quote
    return f"https://www.law.go.kr/법령/{quote(law_name)}/{quote(bare)}"


def load_law_penalties():
    """collect_law_penalties.py가 쌓은 law_penalty_list.csv(공정위 소관 법령 +
    상법의 벌칙/과징금/과태료/양벌규정 조문과 그 산정기준 별표)를 읽는다.
    decision_list.csv처럼 무기한 누적이 아니라 매번 전체를 새로 받아쓰는
    파일이라(법 개정이 반영되면 이전 조문은 그 자체가 사라짐) 별도 보관기간
    제한이 필요 없다."""
    path = paths.LAW_PENALTY_LIST
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    try:
        ldf = pd.read_csv(path, dtype=str, keep_default_na=False)
    except Exception:
        return []
    ldf = ldf.sort_values("개정일", ascending=False)
    return [
        {
            "lawName": nz(row.get("법령명"), ""),
            "lawAbbr": nz(row.get("법령약칭"), ""),
            "lawKind": nz(row.get("법령구분"), ""),
            "article": nz(row.get("조문"), ""),
            "kind": nz(row.get("유형"), ""),
            "date": nz(row.get("개정일"), ""),
            "requirement": nz(row.get("위반요건"), ""),
            "prison": nz(row.get("형벌_징역"), ""),
            "fine": nz(row.get("형벌_벌금"), ""),
            "adminFine": nz(row.get("과태료"), ""),
            "surcharge": nz(row.get("과징금"), ""),
            "byllTitles": nz(row.get("산정기준별표"), ""),
            "byllDetail": nz(row.get("산정기준상세"), ""),
            "link": law_deep_link(nz(row.get("법령명"), ""), nz(row.get("조문"), "")),
        }
        for _, row in ldf.iterrows()
    ]


def load_subordinate_law_diffs():
    """collect_subordinate_laws.py가 받은 subordinate_law_diffs.json({MST: [조문별 신구 대비]})."""
    path = paths.SUBORDINATE_LAW_DIFFS
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_subordinate_laws(diffs=None):
    """collect_subordinate_laws.py가 받은 subordinate_law_list.csv(공정위 소관 전체 +
    다른 부처 주요 법령의 법률·시행령·시행규칙 공포 이력)를 읽는다. 입법 탭 "법령 공포·시행" 패널용.
    시행예정 여부는 날짜에 따라 바뀌므로 여기서 정하지 않고 화면이 오늘 날짜로 가른다.
    articles(바뀐 조문 번호·제목)는 diffs에서 붙이고, 대비 본문은 따로 저장한다."""
    diffs = diffs or {}
    path = paths.SUBORDINATE_LAW_LIST
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    try:
        sdf = pd.read_csv(path, dtype=str, keep_default_na=False)
    except Exception:
        return []
    sdf = sdf.sort_values(["공포일자", "법령명"], ascending=[False, True])
    return [
        {
            "name": nz(row.get("법령명"), ""),
            "abbr": nz(row.get("법령약칭"), ""),
            "kind": nz(row.get("법령종류"), ""),
            "ministry": nz(row.get("소관부처"), ""),
            "revision": nz(row.get("제개정구분"), ""),
            "promulgated": nz(row.get("공포일자"), ""),
            "effective": [d for d in nz(row.get("시행일자"), "").split(";") if d],
            "summary": nz(row.get("개정요약"), ""),
            "detail": nz(row.get("개정상세"), ""),
            "link": nz(row.get("상세링크"), ""),
            "mst": nz(row.get("법령일련번호"), ""),
            "articles": [
                {"no": a.get("no", ""), "title": a.get("title", "")}
                for a in diffs.get(nz(row.get("법령일련번호"), ""), []) if a.get("no")
            ],
        }
        for _, row in sdf.iterrows()
    ]


# ── 제정 예정 법안(법령 탭) ───────────────────────────────────────────────
# 아직 법이 아니라 조문을 못 받는 법을, 뉴스에 이름이 나온 것만 "제정 예정"으로 법령 탭에 보인다(2026-12-03 사용자 요청).
# 뉴스에는 정식 이름 대신 "노란봉투법", "초광역특구법"처럼 줄인 이름이 나오므로, 뉴스 제목·AI요약에서 "○○법"
# 이름을 뽑아 5건 이상 나온 것(PENDING_MIN_NEWS)을 제정안 이름과 맞춰 본다. 이미 있는 법(법령 탭 수록)의 별칭과,
# 뜻이 넓어 엉뚱한 법안이 걸리는 말(PENDING_STOP_TERMS)은 뺀다. 엉뚱한 법안이 보이면 여기에 말을 더한다.
PENDING_MIN_NEWS = 5
PENDING_STOP_TERMS = {
    "공정거래", "불공정거래", "지배구조", "공정화", "거래공정화", "노동조합", "노동관계", "동물보호", "정치자금",
    "개정", "특별", "기본", "신규", "관련", "해당", "새로운", "현행", "모든", "이른바", "각종", "기존",
}
PENDING_STAGE_RANK = {"입안 및 발의": 0, "상임위 심사": 1, "법사위 심사": 2, "본회의 의결": 3}
PENDING_TERM_RE = re.compile(r"([가-힣]{2,12})법(?![가-힣])")
PENDING_MAX_BILLS = 20


def _pending_stem(term):
    return re.sub(r"(기본|특별|진흥|촉진|지원|육성|발전|산업|업)$", "", term)


def _pending_core(bill_name):
    n = _law_key(bill_name)
    n = re.sub(r"(에관한)?(특별)?(법률)?안$", "", n)
    return re.sub(r"(에관한)?(특별)?법률?$", "", n)


def _pending_match(stem, core):
    """줄인 말이 법안명에 들었는지 - 그대로 들었거나, 앞 3글자가 붙어 있고 나머지 글자가 순서대로 흩어져 있으면
    (초광역특구 -> 초광역권전략산업특구) 맞는 것으로 본다."""
    if stem in core:
        return True
    i = core.find(stem[:3])
    if i < 0:
        return False
    pos = i + 3
    window = core[:i + len(stem) + 12]
    for ch in stem[3:]:
        pos = window.find(ch, pos)
        if pos < 0:
            return False
        pos += 1
    return True


def build_pending_laws(bills, covered_keys):
    """[{name, alias, news, lastNews, stage, bills: [...]}] - 뉴스에 많이 나온 순."""
    if not os.path.exists(paths.NEWS_LIST):
        return []
    try:
        ndf = pd.read_csv(paths.NEWS_LIST, usecols=["수집일자", "제목", "AI요약", "기사링크"])
    except Exception:
        return []
    ndf = ndf.drop_duplicates("기사링크")
    articles_by_term = {}
    last_by_term = {}
    for _, row in ndf.iterrows():
        text = f"{row['제목'] if isinstance(row['제목'], str) else ''} {row['AI요약'] if isinstance(row['AI요약'], str) else ''}"
        day = str(row["수집일자"])[:10]
        for term in set(PENDING_TERM_RE.findall(text)):
            articles_by_term.setdefault(term, set()).add(row["기사링크"])
            if day > last_by_term.get(term, ""):
                last_by_term[term] = day
    terms = {}
    for term, links in articles_by_term.items():
        stem = _pending_stem(term)
        if len(links) < PENDING_MIN_NEWS or len(stem) < 3 or term in PENDING_STOP_TERMS or stem in PENDING_STOP_TERMS:
            continue
        if _law_key(term + "법") in covered_keys or _law_key(stem + "법") in covered_keys:
            continue
        terms[term] = stem
    # 제정안만: 이름에 개정·폐지가 없고, 폐기·공포된 것이 아닌 것.
    candidates = [b for b in bills
                  if not re.search(r"개정|폐지", b.get("name", ""))
                  and b.get("result", "") not in ("공포", "대안반영폐기", "정부이송")
                  and b.get("stage", "") in PENDING_STAGE_RANK]
    groups = {}
    for b in candidates:
        core = _pending_core(b["name"])
        hits = [t for t, st in terms.items() if _pending_match(st, core)]
        if not hits:
            continue
        # 가장 구체적인(긴) 말로 묶는다. 줄기가 같은 말(디지털자산법·디지털자산기본법)은 한 묶음.
        best = max(hits, key=lambda t: (len(terms[t]), len(articles_by_term[t])))
        groups.setdefault(terms[best], {"bills": []})
        groups[terms[best]]["bills"].append(b)
    out = []
    for stem, g in groups.items():
        member_terms = [t for t, st in terms.items() if st == stem]
        links = set().union(*(articles_by_term[t] for t in member_terms))
        member_terms.sort(key=lambda t: -len(articles_by_term[t]))
        # 앞선 단계 먼저, 같은 단계면 최근 발의 먼저.
        bills_sorted = sorted(g["bills"], key=lambda b: b.get("proposeDate") or "", reverse=True)
        bills_sorted.sort(key=lambda b: -PENDING_STAGE_RANK.get(b.get("stage", ""), 0))
        out.append({
            "name": member_terms[0] + "법",
            "alias": [t + "법" for t in member_terms[1:]],
            "news": len(links),
            "lastNews": max(last_by_term.get(t, "") for t in member_terms),
            "stage": bills_sorted[0].get("stage", ""),
            "nBills": len(bills_sorted),
            "bills": [{"id": b.get("id", ""), "no": b.get("no", ""), "name": b["name"],
                       "committee": b.get("committee") or "", "proposer": b.get("repProposer") or b.get("proposer") or "",
                       "date": b.get("proposeDate") or "", "stage": b.get("stage", ""), "status": b.get("status", "")}
                      for b in bills_sorted[:PENDING_MAX_BILLS]],
        })
    out.sort(key=lambda x: -x["news"])
    return out


def clean_bill_reason(text):
    """의안정보시스템 팝업에서 긁어 온 글의 앞뒤 화면 문구를 걷어낸다.
    앞: "창닫기 / [의안번호] 법안명 / 발의자 / (대안의) 제안이유 및 주요내용", 뒤: "의안 상세정보 / 인쇄 / 창닫기"."""
    if not isinstance(text, str) or "해당 의안 정보를 찾을 수 없습니다" in text:
        return ""
    m = re.search(r"제안이유(?: 및 주요내용)?\s*\n", text)
    if m and m.start() < 400:
        text = text[m.end():]
    text = re.sub(r"\s*(?:의안 상세정보\s*)?(?:인쇄\s*)?창닫기\s*$", "", text)
    return text.strip("\n").rstrip()


def build_focus_bills_page(bills, now_kst):
    """상법·자본시장법 법안만 모아 정렬 가능한 표로 만든다(docs/focus_bills.html, 2026-12-11 사용자 요청).
    제안이유 원문은 collect_bills.py가 data/bills/bill_texts.csv에 쌓아 둔다(없으면 AI 요약만 보인다)."""
    texts = {}
    if os.path.exists(paths.BILL_TEXTS):
        try:
            tdf = pd.read_csv(paths.BILL_TEXTS)
            texts = {bid: t for bid, t in zip(tdf["의안ID"], tdf["제안이유"]) if isinstance(t, str) and t.strip()}
        except Exception:
            texts = {}
    prefixes = ("상법 ", "자본시장과 금융투자업에 관한 법률")
    # 대표발의자 여럿("신장식ㆍ김남근ㆍ한창민")이라 제안자 문구에 정당이 없는 건은 의원 명단에서 첫 사람의 정당을 쓴다.
    party_by_name = {}
    try:
        mdf = pd.read_csv(paths.MEMBER_LIST)
        for nm, pt in zip(mdf["이름"], mdf["정당"]):
            if isinstance(nm, str) and isinstance(pt, str):
                party_by_name.setdefault(nm, pt)
    except Exception:
        pass
    rows = []
    for b in bills:
        if not (b.get("name", "").startswith(prefixes)):
            continue
        reason = clean_bill_reason(texts.get(b.get("id", ""), ""))
        rows.append({
            "law": bill_issues.law_of(b["name"]), "id": b.get("id", ""), "no": b.get("no", ""), "name": b["name"],
            "proposer": b.get("proposer", ""), "repProposer": b.get("repProposer", ""),
            "proposerShort": re.sub(r"\((?:[^()]|\([^()]*\))*\)", "", b.get("proposer", "")),
            "party": re.sub(r"\(前.*$", "", (re.search(r"\(([^,)]+(?:\(前[^)]*\))?)", b.get("proposer", "")) or [None, ""])[1])
                     or party_by_name.get((b.get("repProposer", "") or "").split(",")[0].strip(), "")
                     or ("위원회안" if "위원장" in b.get("proposer", "") else ""),
            "date": b.get("proposeDate") or "", "committee": b.get("committee") or "",
            "stage": b.get("stage", ""), "result": b.get("result", ""),
            "committeeDt": b.get("committeeDt") or "", "committeePresentDt": b.get("committeePresentDt") or "",
            "committeeDoneDt": b.get("committeeDoneDt") or "", "committeeResult": b.get("committeeResult") or "",
            "lawDt": b.get("lawDt") or "", "lawDoneDt": b.get("lawDoneDt") or "", "lawResult": b.get("lawResult") or "",
            "plenaryDt": b.get("plenaryDt") or "", "plenaryResult": b.get("plenaryResult") or "",
            "announceDt": b.get("announceDt") or "",
            "summary": b.get("summary") or "", "reason": reason, "altBillName": b.get("altBillName", ""),
            "meetings": b.get("meetings") or [],
            "issues": bill_issues.classify_issues(b["name"], reason or b.get("summary") or ""),
        })
    with open(FOCUS_PAGE_TEMPLATE_PATH, "r", encoding="utf-8") as f:
        page = f.read()
    data_json = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")
    page = page.replace("__DATA_JSON__", data_json).replace("__GENERATED_AT__", now_kst)
    with open(FOCUS_PAGE_PATH, "w", encoding="utf-8") as f:
        f.write(page)
    return len(rows), sum(1 for r in rows if r["reason"])


def load_law_texts():
    """collect_law_texts.py가 받은 law_texts.json을 화면용 둘로 나눈다.
    meta: 행정규칙 목록(제개정이유·별표서식 포함)과 법령별 별표·서식 파일 목록 - 작아서 탭을 열 때 받는다.
    texts: 조문 검색용 [{t, name, abbr, kind, a: [[조문번호, 제목, 본문], ...]}] - 커서 검색할 때만 받는다.
    법령 별표 본문은 a에 ["별표 2", 제목, 본문]으로 같이 넣어 조문과 똑같이 찾는다."""
    path = paths.LAW_TEXTS
    if not os.path.exists(path):
        return {"laws": [], "rules": [], "lawFiles": {}, "updated": ""}, []
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {"laws": [], "rules": [], "lawFiles": {}, "updated": ""}, []
    rules = []
    texts = []
    # 행정규칙마다 근거 법률을 찾는다: 앞 조문(대개 제1조 목적)에 처음 나오는 「법령명」 중 법령 목록에
    # 있는 것(시행령·시행규칙이면 그 법률). 2026-11-04 첫 수집에서 179개 중 169개가 앞 조문에 「」를 썼다.
    law_bases = {re.sub(r"\s*시행(령|규칙)$", "", law.get("name", "")) for law in raw.get("laws", {}).values()}
    key = lambda n: re.sub(r"[\s·ㆍ・]", "", n or "")
    base_by_key = {key(n): n for n in law_bases}
    abbr_stems = sorted({(law.get("abbr", "").removesuffix("법") if len(law.get("abbr", "")) > 3 else law.get("abbr", ""), law.get("name", ""))
                         for law in raw.get("laws", {}).values()
                         if law.get("abbr") and not re.search(r"시행(령|규칙)$", law.get("name", ""))},
                        key=lambda x: -len(x[0]))

    # 「」·『』 안 이름이 법령이 아니라 다른 행정규칙이면 그 규칙의 근거 법률을 따른다
    # ("현장조사 이의제기 업무지침" -> 「공정거래위원회 회의 운영 및 사건절차 등에 관한 규칙」 -> 공정거래법).
    rule_by_key = {key(r.get("name", "")): r for r in raw.get("rules", {}).values()}
    # 「」로 법을 적지 않고 "법 제6조"처럼만 쓰는 고시는 규칙 이름·본문의 말로 잇는다(2026-11-05, 기타로 남던 28개 확인).
    keyword_laws = [
        ("다단계판매", "방문판매 등에 관한 법률"), ("후원방문판매", "방문판매 등에 관한 법률"),
        ("통신판매", "전자상거래 등에서의 소비자보호에 관한 법률"),
        ("제조위탁", "하도급거래 공정화에 관한 법률"), ("용역위탁", "하도급거래 공정화에 관한 법률"), ("선급금", "하도급거래 공정화에 관한 법률"),
        ("과징금 납부기한", "독점규제 및 공정거래에 관한 법률"), ("단체소송", "소비자기본법"),
    ]

    def quoted(r):
        body = " ".join(a.get("text", "") for a in r.get("articles", []))
        return re.findall(r"[「『]([^」』]+)[」』]", body)

    # 공정위 고시는 본문에 남의 법을 예로 들기도 한다("용역위탁 중 역무의 범위 고시"가 「건축법」·
    # 「건축사법」을 나열해 건축법 묶음에 붙었다, 2026-11-05). 그래서 「」 안 이름 가운데 공정위 소관 법을
    # 먼저 보고, 이름으로 잇기를 해 본 뒤에야 다른 부처 법을 쓴다.
    ftc_bases = {re.sub(r"\s*시행(령|규칙)$", "", law.get("name", "")) for law in raw.get("laws", {}).values()
                 if law.get("ministry") == "공정거래위원회"}

    def quoted_bases(names, ftc):
        for name in names:
            hit = base_by_key.get(key(re.sub(r"\s*시행(령|규칙)$", "", name)))
            if hit and (hit in ftc_bases) == ftc:
                yield hit

    def rule_law(r, depth=0):
        names = quoted(r)
        for hit in quoted_bases(names, True):
            return hit
        if depth < 2:  # 다른 행정규칙을 근거로 들면 그 규칙의 근거 법률(두 단계까지)
            for name in names:
                other = rule_by_key.get(key(name))
                if other is not None and other is not r:
                    hit = rule_law(other, depth + 1)
                    if hit:
                        return hit
        # 「」가 없으면 규칙 이름에 든 법률 약칭으로 잇는다("하도급대금 지급관리시스템 지정고시" -> 하도급법).
        # 약칭 끝의 "법"을 뗀 말(하도급·가맹사업·대리점)까지 본다. 기업결합은 공정거래법에서 다룬다.
        name = r.get("name", "").replace("공정거래위원회", "")  # "공정거래위원회 홈페이지 운영규정"이 공정거래법에 붙지 않게
        if "기업결합" in name:
            return base_by_key.get(key("독점규제 및 공정거래에 관한 법률"), "")
        for stem, base in abbr_stems:
            if stem in name:
                return base
        head = name + " " + " ".join(a.get("text", "") for a in r.get("articles", [])[:2])
        for word, base in keyword_laws:
            if word in head and key(base) in base_by_key:
                return base_by_key[key(base)]
        for hit in quoted_bases(names, False):
            return hit
        return ""

    for seq, r in raw.get("rules", {}).items():
        rules.append({k: r.get(k, "") for k in ("name", "kind", "ministry", "issued", "number", "effective", "revision", "reason")}
                     | {"seq": seq, "law": rule_law(r), "files": r.get("files", []), "attach": r.get("attach", [])})
        texts.append({"t": "rule", "name": r.get("name", ""), "kind": r.get("kind", ""), "seq": seq,
                      "a": [[x.get("no", ""), x.get("title", ""), x.get("text", "")] for x in r.get("articles", [])]})
    rules.sort(key=lambda r: (r["issued"] or "", r["name"]), reverse=True)
    for mst, law in raw.get("laws", {}).items():
        items = [[x.get("no", ""), x.get("title", ""), x.get("text", "")] for x in law.get("articles", [])]
        # 서식은 본문 없이 제목만 찾는다(collect_law_texts.slim_byl과 같은 이유). 예전 파일에 남은 본문도 여기서 버린다.
        items += [[f"{b.get('kind') or '별표'} {b.get('no', '')}", b.get("title", ""),
                   "" if b.get("kind") == "서식" else re.sub(r"\s+", " ", re.sub(r"[─-╿■-◿]+", " ", b.get("text", ""))).strip()]
                  for b in law.get("byls", [])]
        texts.append({"t": "law", "name": law.get("name", ""), "abbr": law.get("abbr", ""), "kind": law.get("kind", ""),
                      "mst": mst, "a": items})
    law_files = {}
    for group in raw.get("lawFiles", {}).values():
        for f in group.get("files", []):
            law_files.setdefault(f.get("law", ""), []).append({k: f.get(k, "") for k in ("no", "kind", "title", "file", "pdf")})
    for files in law_files.values():
        files.sort(key=lambda f: (f["kind"] != "별표", f["no"]))
    # mst(법령일련번호)는 법제처 화면의 lsiSeq와 같다 - 법령체계도 링크에 쓴다.
    laws = sorted(({k: law.get(k, "") for k in ("name", "abbr", "kind", "ministry", "enacted")} | {"mst": mst}
                   for mst, law in raw.get("laws", {}).items()), key=lambda x: x["name"])
    return {"laws": laws, "rules": rules, "lawFiles": law_files, "updated": raw.get("updated", "")}, texts


def load_legislative_notices():
    """collect_legislative_notices.py가 받은 legislative_notice_list.csv(국민참여입법센터
    입법예고 중 챙기는 부처·법령). 입법 탭 단계 줄 "입법예고" 칩용. 접수 중/마감은
    날짜에 따라 바뀌므로 화면이 오늘 날짜로 가른다."""
    path = paths.LEGISLATIVE_NOTICE_LIST
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    try:
        ndf = pd.read_csv(path, dtype=str, keep_default_na=False)
    except Exception:
        return []
    ndf = ndf.sort_values(["예고시작일", "예고ID"], ascending=[False, False])
    return [
        {
            "name": nz(row.get("법령명"), ""),
            "title": nz(row.get("예고제목"), ""),
            "revision": nz(row.get("제개정구분"), ""),
            "ministry": nz(row.get("소관부처"), ""),
            "dept": nz(row.get("담당부서"), ""),
            "kind": nz(row.get("법령종류"), ""),
            "start": nz(row.get("예고시작일"), ""),
            "end": nz(row.get("예고종료일"), ""),
            "summary": nz(row.get("개정요약"), ""),
            "detail": nz(row.get("개정상세"), ""),
            "link": nz(row.get("상세링크"), ""),
        }
        for _, row in ndf.iterrows()
    ]


def load_bills():
    path = paths.BILL_LIST
    if not os.path.exists(path):
        return []
    try:
        bdf = pd.read_csv(path)
    except Exception:
        return []
    meetings = _load_bill_meetings()
    records = []
    for _, row in bdf.iterrows():
        records.append({
            "id": nz(row.get("의안ID"), ""),
            "no": nz(row.get("의안번호"), ""),
            "name": nz(row.get("법안명"), ""),
            "category": nz(row.get("카테고리"), ""),
            "proposer": nz(row.get("제안자"), ""),
            # 위원장 발의처럼 대표발의자가 없는 건이 있다(현재 274건)
            "repProposer": nz(row.get("대표발의자"), ""),
            # 22대 안에서도 동명이인이면(예: 박지원 2명) 정당/지역구를 못 정해서
            # proposer 문구에 안 넣었다 - 화면에서 "!" 표시로 알려주는 용도.
            "repProposerAmbiguous": bool(row.get("대표발의자동명이인", False)),
            "proposeDate": None if pd.isna(row.get("제안일")) else str(row.get("제안일")),
            "committee": None if pd.isna(row.get("소관위원회")) else str(row.get("소관위원회")),
            "status": nz(row.get("처리상태"), ""),
            "stage": nz(row.get("처리단계"), ""),
            "result": nz(row.get("처리결과"), ""),
            "committeePresentDt": _opt_str(row.get("상임위상정일")),
            "committeeDt": None if pd.isna(row.get("상임위회부일")) or not str(row.get("상임위회부일")).strip() else str(row.get("상임위회부일")),
            "committeeDoneDt": None if pd.isna(row.get("상임위처리일")) or not str(row.get("상임위처리일")).strip() else str(row.get("상임위처리일")),
            "committeeResult": None if pd.isna(row.get("상임위결과")) or not str(row.get("상임위결과")).strip() else str(row.get("상임위결과")),
            "lawDt": None if pd.isna(row.get("법사위회부일")) or not str(row.get("법사위회부일")).strip() else str(row.get("법사위회부일")),
            "lawDoneDt": None if pd.isna(row.get("법사위처리일")) or not str(row.get("법사위처리일")).strip() else str(row.get("법사위처리일")),
            "lawResult": None if pd.isna(row.get("법사위결과")) or not str(row.get("법사위결과")).strip() else str(row.get("법사위결과")),
            # 본회의 가결 법률안("공포" 단계)만 채워진다 - collect_bills.py의 fetch_passed_bills 참고.
            "plenaryDt": _opt_str(row.get("본회의의결일")),
            "plenaryResult": _opt_str(row.get("본회의결과")),
            "transDt": _opt_str(row.get("정부이송일")),
            "announceDt": _opt_str(row.get("공포일")),
            "changed": None if pd.isna(row.get("상태변경")) or not str(row.get("상태변경")).strip() else str(row.get("상태변경")),
            "link": nz(row.get("상세링크"), ""),
            "summary": None if pd.isna(row.get("AI요약")) else str(row.get("AI요약")),
            # 대안반영가결/폐기 원안 -> 이를 흡수한 대안(있을 때만 채워짐, collect_bills.py의
            # find_alt_bill_links 참고 - 국회 Open API엔 직접 연결 필드가 없어 소관위+
            # 처리일+법안명 매칭으로 간접 추정한 결과라 항상 다 잡히지는 않음).
            "altBillId": nz(row.get("대안의안ID"), ""),
            "altBillName": nz(row.get("대안법안명"), ""),
            "altBillLink": nz(row.get("대안상세링크"), ""),
            # 위원회 대안 자신 -> 이 대안에 반영된 원안 목록
            "absorbedBills": _parse_absorbed_bills(row.get("반영된원안목록")),
        })
        # 소관위 회의 이력(소위 상정·축조심사·의결) - 상법·자본시장법·공정거래 분야 진행 중 법안만 있다.
        if meetings.get(records[-1]["id"]):
            rec = records[-1]
            rec["meetings"] = meetings[rec["id"]]
            # 소위에서 의결됐는데 상임위 전체회의 결과가 아직 없으면 화면용 처리결과를 "소위 의결"로
            # 한다(결과 필터·건수에 잡히게, 2026-12-16 사용자 요청). 단계는 그대로 상임위 심사.
            # bill_list.csv의 처리결과(국회 API 값)는 바꾸지 않는다. 의원 카드 집계(bill_outcome_bucket)는
            # "소위 의결"을 결과로 보지 않는다.
            rec["subDecidedDt"] = sub_decided_date(rec["meetings"])
            if rec["subDecidedDt"] and rec["stage"] == "상임위 심사" and rec["result"] == "심사중":
                rec["result"] = SUB_DECIDED_RESULT
    return records


SUB_DECIDED_RESULT = "소위 의결"


def sub_decided_date(meetings):
    """소관위 회의 이력에서 소위원회가 의결한 마지막 날(없으면 None). 전체회의의 "소위심사보고"는 뺀다."""
    days = [m["date"] for m in meetings or [] if "소위" in (m.get("name") or "") and "의결" in (m.get("result") or "")]
    return max(days) if days else None


def _load_bill_meetings():
    """{의안ID: [{"date", "name", "result"}, ...]} (회의일 순). collect_bills.py의
    collect_focus_bill_meetings가 쓰는 bill_meetings.csv에서 읽는다. 없으면 빈 dict."""
    if not os.path.exists(paths.BILL_MEETINGS):
        return {}
    try:
        mdf = pd.read_csv(paths.BILL_MEETINGS, dtype=str, encoding="utf-8-sig").fillna("")
    except Exception as e:
        print(f"[bill_meetings.csv 읽기 실패] {e}")
        return {}
    out = {}
    for r in mdf.sort_values("회의일", kind="stable").to_dict("records"):
        out.setdefault(r["의안ID"], []).append({"date": r["회의일"], "name": r["회의명"], "result": r["회의결과"]})
    return out


def _opt_str(v):
    return None if pd.isna(v) or not str(v).strip() else str(v).strip()


# 법안명 -> 법령명: "…에 관한 법률 일부개정법률안(대안)" -> "…에 관한 법률".
BILL_TO_LAW_NAME_RE = re.compile(r"\s*(?:일부개정|전부개정|제정|폐지)?법률안(?:\(대안\))?$")


def _law_key(name):
    """법제처와 국회의 표기 차이(띄어쓰기, 가운뎃점 ·/ㆍ)를 지운 비교용 이름."""
    return re.sub(r"[\s·ㆍ・]", "", name or "")


def attach_effective_dates(bills, laws):
    """공포된 법안에 법제처 시행일(subordinate_law_list.csv)을 붙인다.

    법령명과 공포일이 둘 다 같은 공포본만 잇는다 - 같은 법이 같은 날 두 번
    공포되는 경우는 드물어서 이 둘이면 사실상 하나로 정해진다. 법제처 쪽은
    공정위 소관 법령만 받으므로 다른 부처 법률은 시행일 없이 공포일만 남는다."""
    by_key = {}
    for law in laws:
        if law.get("kind") == "법률":
            by_key.setdefault((_law_key(law["name"]), law["promulgated"]), law)
    matched = 0
    for bill in bills:
        if not bill.get("announceDt"):
            continue
        law_name = BILL_TO_LAW_NAME_RE.sub("", bill.get("name") or "")
        law = by_key.get((_law_key(law_name), bill["announceDt"]))
        if law:
            bill["effective"] = law["effective"]
            bill["lawLink"] = law["link"]
            matched += 1
    return matched


def _parse_absorbed_bills(raw):
    if pd.isna(raw) or not str(raw).strip():
        return []
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []


# 여러 소식을 모은 기사("[건설브리핑] 삼성물산, 목동13단지 ... ", "[금융권 이모저모]", "... 외")는
# 검색어 근처 발췌문만 보고 요약해서, 제목과 다른 꼭지(11/09: 목동13단지 기사에 에스피네이처 CP
# 요약)가 요약으로 나온다. 이런 기사는 요약 대신 제목을 보여 준다.
DIGEST_TITLE_RE = re.compile(
    r"^\s*[\[【<]?[^\]】>]{0,20}(브리핑|소식|모음|이모저모|나들이|Pick|픽\]|뉴스\s*종합|이슈\s*종합|오늘\s*뉴스)[^\]】>]{0,20}[\]】>]"
    r"|\s(외|外)$")


def is_digest_title(title):
    t = str(title or "")
    # 인사 모음("[인사] 고용노동부 외")은 Gemini가 사람·직책을 뽑아 요약하므로 그대로 둔다
    if re.match(r"^\s*\[(애널|핫스톡|그래픽)", t) or "인사" in t:
        return False
    return bool(DIGEST_TITLE_RE.search(t))


def row_to_dict(row):
    digest = is_digest_title(row["제목"])
    return {
        "date": nz(row["date_str"]),
        "ts": row["dt"].strftime("%Y-%m-%dT%H:%M:%S") if pd.notna(row["dt"]) else None,
        "pub_ts": row["pub_dt"].strftime("%Y-%m-%dT%H:%M:%S") if pd.notna(row["pub_dt"]) else None,
        "category": nz(row["분야"], ""),
        "issue": nz(row["대표이슈"]),
        "title": nz(row["제목"], ""),
        "press": nz(row["언론사"], ""),
        "summary": nz(row["제목"], "") if digest else nz(row["AI요약"], ""),
        "sentiment": nz(row["논조"], ""),
        "importance": int(row["중요도"]) if pd.notna(row["중요도"]) else 5,
        "link": nz(row["기사링크"], ""),
        **({"digest": 1} if digest else {}),
        # Gemini가 뽑은 언급 회사(collect_news.py COMPANIES_BY_TITLE, 2026-11-10부터). 없으면 칸을 안 쓴다(news.json 크기)
        # 모음 기사는 다른 꼭지의 회사가 붙으므로(11/10 '젠슨 황…[오늘아침]'에 배민·쿠팡) 꼬리표를 안 단다.
        **({"companies": companies} if (not digest and (companies := company_tags(row.get("언급기업")))) else {}),
    }


def _load_company_aliases():
    """config/company_aliases.csv(별칭,대표이름) - 같은 회사의 다른 표기를 하나로 맞춘다."""
    try:
        adf = pd.read_csv(paths.COMPANY_ALIASES, dtype=str, keep_default_na=False)
        return {r["별칭"].strip(): r["대표이름"].strip() for _, r in adf.iterrows() if r["별칭"].strip()}
    except Exception:
        return {}


COMPANY_ALIASES = _load_company_aliases()


def company_tags(raw):
    out = []
    for c in str(raw or "").split(";"):
        c = c.strip()
        if not c or c == "nan":
            continue
        c = COMPANY_ALIASES.get(c, c)
        if c not in out:
            out.append(c)
    return out


def bill_outcome_bucket(result):
    """대표발의 성과 집계용으로 처리결과를 4갈래로 묶는다.

    실제로 확인해보니(2026-08-28 기준 14,440건 중 결과가 난 216건) 그 중
    205건(95%)이 "대안반영폐기"였다 - 원안 그대로 가결되는 게 아니라, 내용이
    위원회 대안에 흡수되고 원래 법안은 형식상 폐기 처리되는 경우가 압도적으로
    많다. 이를 그냥 "폐기"(부결과 같은 취급)로 뭉치면 실질적으로는 정책이
    반영된 성과를 실패로 보이게 만든다 - 그래서 "대안반영"을 별도 갈래로 뗀다.
    "대안가결"(위원회 대안 자체가 가결된 기록)은 원안이 아니라 그 대안 쪽
    이야기라 일반 "가결"에 놔둔다."""
    if not result or result == "심사중":
        return None
    if result in ("공포", "정부이송"):  # 본회의 가결 후 단계(collect_bills.py fetch_passed_bills)
        return "가결"
    if "부결" in result:
        return "부결"
    if "대안반영" in result:
        return "대안반영"
    if "가결" in result:
        return "가결"
    if "철회" in result or "폐기" in result:
        return "폐기"
    return None


# 의원 뉴스는 2026-11-06에 수집과 화면 표시를 모두 껐다(daily.yml 의원별 뉴스 수집 스텝 참고).
# member_news.csv는 지우지 않고 남겨 두므로, 다시 보이게 하려면 이 값만 True로 바꾼다.
# 끄면 members.json에서 뉴스가 빠지고 화면의 의원 카드 뉴스 칸도 사라진다.
SHOW_MEMBER_NEWS = False


def load_member_news():
    """collect_member_news.py가 쌓은 member_news.csv를 의원 이름별로 묶는다.
    (최신순 정렬은 여기서 한 번만 해두면 화면은 그대로 앞에서부터 자르기만 하면 된다.)"""
    path = paths.MEMBER_NEWS
    if not os.path.exists(path):
        return {}
    try:
        ndf = pd.read_csv(path)
    except Exception:
        return {}
    news_by_member = {}
    for _, row in ndf.iterrows():
        name = nz(row.get("의원명"), "")
        if not name:
            continue
        news_by_member.setdefault(name, []).append({
            "title": nz(row.get("제목"), ""),
            "press": nz(row.get("언론사"), ""),
            "link": nz(row.get("링크"), ""),
            "date": nz(row.get("발행일"), ""),
            "summary": nz(row.get("요약"), ""),
            "relatedCount": int(row["관련보도수"]) if pd.notna(row.get("관련보도수")) else 1,
        })
    for name in news_by_member:
        news_by_member[name].sort(key=lambda n: n["date"] or "", reverse=True)
    return news_by_member


def load_members(bills):
    """member_list.csv(22대 현역)를 읽어서 의원 검색 화면용 목록을 만든다.

    대표발의 건수와 처리결과 요약은 여기서 미리 세어 붙인다. 화면에서 세려면
    법안 목록(bills.json)이 있어야 하는데 그건 입법 탭을 볼 때만 받으므로,
    의원 탭만 열어도 보이게 한다. 세는 기준은 카드에 적히는 이름과 같은
    '대표발의자'다."""
    path = paths.MEMBER_LIST
    if not os.path.exists(path):
        return []
    try:
        mdf = pd.read_csv(path)
    except Exception:
        return []

    bill_counts = {}
    pass_results = {}
    for bill in bills:
        rep = (bill.get("repProposer") or "").strip()
        if not rep:
            continue
        bill_counts[rep] = bill_counts.get(rep, 0) + 1
        bucket = bill_outcome_bucket(bill.get("result"))
        if bucket:
            pass_results.setdefault(rep, {})
            pass_results[rep][bucket] = pass_results[rep].get(bucket, 0) + 1

    news_by_member = load_member_news() if SHOW_MEMBER_NEWS else {}

    records = []
    for _, row in mdf.iterrows():
        name = nz(row.get("이름"), "")
        en_name = nz(row.get("영문명"), "")
        # 의원 홈페이지 프로필 주소. 영문명이 없으면 링크를 못 만드므로 빈 채로 둔다.
        profile_url = f"https://www.assembly.go.kr/members/22nd/{en_name}" if en_name else ""
        records.append({
            "name": name,
            "hanja": nz(row.get("한자명"), ""),
            "party": nz(row.get("정당"), ""),
            "prevParty": nz(row.get("이전정당"), ""),
            "term": nz(row.get("선수"), ""),
            "district": nz(row.get("지역구"), ""),
            "districtType": nz(row.get("선거구구분"), ""),
            "committees": nz(row.get("소속위원회"), ""),
            "chairCommittees": nz(row.get("위원장위원회"), ""),
            "gender": nz(row.get("성별"), ""),
            "birth": nz(row.get("생년월일"), ""),
            "tel": nz(row.get("전화"), ""),
            "email": nz(row.get("이메일"), ""),
            "homepage": nz(row.get("홈페이지"), ""),
            "office": nz(row.get("사무실"), ""),
            "aide": nz(row.get("보좌관"), ""),
            "chiefSecretary": nz(row.get("비서관"), ""),
            "secretary": nz(row.get("비서"), ""),
            "history": nz(row.get("약력"), ""),
            "photo": nz(row.get("사진"), ""),
            "billCount": bill_counts.get(name, 0),
            "passResults": pass_results.get(name) or None,
            "news": news_by_member.get(name) or None,
            "profileUrl": profile_url,
            # 지자체장·대통령 등으로 옮겨서 사실상 의정활동을 안 하는 사람의 지금 직함
            # (예: "경기도지사"). collect_bills.py의 MEMBER_ROLE_CHANGES 참고.
            "roleChange": nz(row.get("현직변경"), ""),
            # 확정판결로 의원직을 잃은 경우 - 자리를 "옮긴" 것과는 성격이
            # 달라서 roleChange와 구분해 별도로 둔다.
            "seatLost": nz(row.get("의원직상실"), ""),
        })
    # 값이 빈 칸은 키까지 빼서 가볍게 만든다(화면은 전부 truthy 검사로 쓴다)
    return [{k: v for k, v in r.items() if v not in (None, "")} for r in records]


def slim_bills(bills):
    """법안은 14,000건이 넘어 전체 용량의 대부분을 차지하므로 담을 것만 담는다.

    - 상세링크(link)는 화면에서 한 번도 쓰지 않는 데다(카드는 의안ID로 요약 팝업
      주소를 따로 만든다) 의안ID로 100% 복원되는 값이라 뺀다. 혹시 형태가 다른
      주소가 섞여 있으면 그것만 남긴다.
    - 값이 빈 칸은 키까지 통째로 뺀다. 법사위 관련 칸은 사실상 전부 비어 있고
      (회부일/처리일/결과 각 100%), 상임위처리일·결과도 98%가 비어 있다.

    이 둘로 9.8MB -> 6.2MB.
    """
    out = []
    for bill in bills:
        row = {}
        for key, value in bill.items():
            if key == "link" and value == BILL_LINK_PREFIX + str(bill.get("id", "")):
                continue
            if value is None or value == "":
                continue
            row[key] = value
        out.append(row)
    return out


def bill_stats(bills):
    """상단 '입법 현황' 타일은 법안 목록을 받기 전에도 숫자를 보여줘야 하므로,
    단계별 건수만 미리 세어 index.html 안에 같이 넣는다(수백 바이트)."""
    counts = {}
    for bill in bills:
        counts[bill.get("stage", "")] = counts.get(bill.get("stage", ""), 0) + 1
    return {
        "total": len(bills),
        "draft": counts.get("입안 및 발의", 0),
        "committee": counts.get("상임위 심사", 0),
        "law": counts.get("법사위 심사", 0),
        "plenary": counts.get("본회의 의결", 0),
        "promulgated": counts.get("공포", 0),
    }


LAW_FORWARD_RESULTS = {"원안가결", "수정가결"}


def bill_stage_as_of(bill, d):
    """날짜 d 시점의 (처리단계, 처리결과)를 재구성한다. 그날 아직 발의 전이면 None.

    국회 API는 단계 전환 이력을 따로 주지 않지만, collect_bills.py의
    derive_stage_and_result가 전부 날짜 필드(상임위회부일·처리일, 법사위회부일·
    처리일)와 그 결과로 단계를 정하므로, "d 이후에 찍힌 날짜·결과는 아직 없던
    것"으로 가리고 같은 규칙을 다시 적용하면 그 시점 단계가 나온다 - 실측
    (2026-10-14): 먼 미래 날짜로 재구성하면 현재 단계와 14,943건 전부 일치.
    html_template.html의 billAsOf와 규칙이 반드시 같아야 한다(타일 숫자와
    목록 숫자가 어긋나지 않도록)."""
    propose = bill.get("proposeDate")
    if not propose or propose > d:
        return None

    def on(key):
        v = bill.get(key)
        return v if v and v <= d else None

    if on("plenaryDt"):
        return "공포", "공포" if on("announceDt") else "정부이송"

    law_done = on("lawDoneDt")
    law_result = bill.get("lawResult") if law_done else None
    if law_result:
        if law_result in LAW_FORWARD_RESULTS:
            return "본회의 의결", "심사중"
        return "법사위 심사", law_result
    if on("lawDt"):
        return "법사위 심사", "심사중"
    cmt_done = on("committeeDoneDt")
    cmt_result = bill.get("committeeResult") if cmt_done else None
    if cmt_result:
        return "상임위 심사", cmt_result
    if cmt_done or on("committeeDt"):
        return "상임위 심사", SUB_DECIDED_RESULT if on("subDecidedDt") else "심사중"
    return "입안 및 발의", "심사중"


def bill_stats_by_date(bills):
    """뉴스 탭의 날짜 이동(state.currentDate)에 맞춰 '입법 현황' 타일도 그 날짜를
    반영하고 싶다는 요청(2026-09-14)에 따라, 날짜별 누적 스냅샷 배열을 만든다.
    화면은 이 배열을 날짜로 찾아(그 날짜 이하 중 가장 최근 것) 타일에 쓴다.

    예전엔 "그 날짜까지 발의된 법안"을 지금 단계 기준으로 셌는데, 그러면 과거
    날짜에서 입안 건수가 거의 늘 0이 됐다(실측: 10/02에 발의 41건이 있었는데 타일은
    "입안 0건" - 그 41건은 지금 다 상임위로 넘어가 있어서). 이제 bill_stage_as_of로
    그 날짜 시점 단계를 재구성해 센다. 단계는 제안일뿐 아니라 회부·처리일에도
    바뀌므로, 법안별 "단계가 바뀐 날"마다 증감을 기록해 누적한다(법안 수 x 날짜
    수를 다 도는 대신 법안당 날짜 몇 개만 보므로 빠르다). 제안일이 없는 법안
    (위원장 발의 등 극소수)은 집계에서 제외한다.

    bill_stats()의 전체 총계(BILL_STATS)와 별개로 두는 이유: 페이지 첫 로딩
    직후(아직 날짜를 하나도 안 옮겼을 때)는 이 배열 없이도 곧바로 보여줄 값이
    필요해서다."""
    stage_key = {
        "입안 및 발의": "draft", "상임위 심사": "committee",
        "법사위 심사": "law", "본회의 의결": "plenary", "공포": "promulgated",
    }
    deltas = {}  # 날짜 -> {draft/committee/law/plenary: 증감}
    for bill in bills:
        dates = sorted({bill.get(k) for k in ("proposeDate", "committeeDt", "committeeDoneDt", "lawDt", "lawDoneDt", "plenaryDt") if bill.get(k)})
        prev = None
        for d in dates:
            st = bill_stage_as_of(bill, d)
            key = stage_key.get(st[0]) if st else None
            if key == prev:
                continue
            day = deltas.setdefault(d, {})
            if prev:
                day[prev] = day.get(prev, 0) - 1
            if key:
                day[key] = day.get(key, 0) + 1
            prev = key

    running = {"draft": 0, "committee": 0, "law": 0, "plenary": 0, "promulgated": 0}
    snapshots = []
    for date in sorted(deltas.keys()):
        for key, v in deltas[date].items():
            running[key] += v
        snapshots.append({"date": date, "total": sum(running.values()), **running})
    return snapshots


def sanitize(rows):
    """혹시 위에서 놓친 결측이 남아 있으면 여기서 마지막으로 걷어낸다.

    데이터는 이제 브라우저가 fetch().json() 으로 읽는데, JSON에는 `NaN`이 없어서
    딱 하나만 새어 나와도 파싱이 통째로 실패해 화면이 백지가 된다. 예전처럼
    HTML 안에 박아 넣던 시절에는 자바스크립트 리터럴로 읽혀서 그냥 통과했다.
    조용히 고치기만 하면 원인을 못 찾으니, 어느 칸이었는지 로그로 남긴다."""
    hits = {}
    for row in rows:
        for key, value in list(row.items()):
            if isinstance(value, float) and value != value:  # NaN
                row[key] = None
                hits[key] = hits.get(key, 0) + 1
    if hits:
        print(f"  ::warning:: 결측이 남아 있어 null 로 정리함: {hits}")
    return rows


def dump_json(path, rows):
    # allow_nan=False 는 위 sanitize 가 제대로 걷어냈는지 확인하는 안전장치다.
    text = json.dumps(sanitize(rows), ensure_ascii=False, allow_nan=False)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return len(text.encode("utf-8"))


# 화면에 보일 분야 순서·이름과, 마지막 수집이 몇 시간을 넘으면 "늦어짐"으로 볼지.
# 뉴스·법안은 18:01 다음이 06:01이라 최대 12시간 + 실행 시간, 매일 06시 수집은 24시간, 토요일 수집은 7일에 여유를 더했다.
COLLECT_AREAS = [
    ("news", "뉴스", 14), ("bills", "법안", 14), ("decisions", "심·판결", 7 * 24 + 3),
    ("sublaws", "법령 공포·시행", 26), ("lawtexts", "법령 조문·행정규칙", 26), ("notices", "입법예고", 26),
]


def load_collect_status():
    """수집기들이 남긴 분야별 수집 상태(collect_status.py). 늦어졌는지는 브라우저가 지금 시각으로
    판정한다 - 워크플로가 아예 안 돌면 이 파일도 화면도 옛것 그대로라 여기서는 알 수 없다."""
    status = collect_status.load()
    # 기록이 아직 없는 분야(기능을 넣은 직후)는 자료 파일에 적힌 수집 시각으로 채운다.
    fallback = {"news": (paths.NEWS_LIST, "수집일자"), "bills": (paths.BILL_LIST, "최종수집일"),
                "sublaws": (paths.SUBORDINATE_LAW_LIST, "최종수집일"),
                "notices": (paths.LEGISLATIVE_NOTICE_LIST, "최종수집일")}
    rows = []
    for key, label, max_hours in COLLECT_AREAS:
        s = status.get(key, {})
        last_ok = s.get("lastOk", "")
        if not last_ok and key in fallback:
            path, col = fallback[key]
            try:
                last_ok = pd.read_csv(path, usecols=[col], dtype=str, keep_default_na=False,
                                      encoding="utf-8-sig")[col].max()
            except (OSError, ValueError) as e:
                print(f"[수집 상태] {label} 수집 시각을 읽지 못함: {e}")
        rows.append({"label": label, "maxHours": max_hours, "lastOk": last_ok if isinstance(last_ok, str) else "",
                     "lastTry": s.get("lastTry", ""), "state": s.get("state", ""), "detail": s.get("detail", "")})
    return rows


def build():
    df = load_data()
    news_rows = [row_to_dict(r) for _, r in df.iterrows()] if not df.empty else []
    personnel = load_personnel()
    bills = slim_bills(load_bills())
    members = load_members(bills)
    cluster_warnings = load_cluster_warnings()
    decisions = load_decisions()
    law_penalties = load_law_penalties()
    legislative_notices = load_legislative_notices()
    subordinate_law_diffs = load_subordinate_law_diffs()
    subordinate_laws = load_subordinate_laws(subordinate_law_diffs)
    subordinate_law_diffs = {r["mst"]: subordinate_law_diffs[r["mst"]]
                             for r in subordinate_laws if r["mst"] in subordinate_law_diffs}
    effective_matched = attach_effective_dates(bills, subordinate_laws)
    law_meta, law_texts = load_law_texts()
    # 이미 법령 탭에 있는 법의 이름·약칭(제정 예정 후보에서 뺀다).
    covered_keys = {_law_key(r.get("name", "")) for r in subordinate_laws} | {_law_key(r.get("abbr", "")) for r in subordinate_laws if r.get("abbr")}
    covered_keys |= {_law_key(d.get("name", "")) for d in law_texts} | {_law_key(d.get("abbr", "")) for d in law_texts if d.get("abbr")}
    law_meta["pending"] = build_pending_laws(bills, covered_keys)

    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M")

    personnel_json = json.dumps(sanitize(personnel), ensure_ascii=False, allow_nan=False)
    stats_json = json.dumps(bill_stats(bills), ensure_ascii=False, allow_nan=False)
    date_stats_json = json.dumps(bill_stats_by_date(bills), ensure_ascii=False, allow_nan=False)

    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        template = f.read()

    html = template.replace("__PERSONNEL_DATA_JSON__", personnel_json.replace("</", "<\\/"))
    html = html.replace("__BILL_DATE_STATS_JSON__", date_stats_json.replace("</", "<\\/"))
    html = html.replace("__BILL_STATS_JSON__", stats_json.replace("</", "<\\/"))
    html = html.replace("__GENERATED_AT__", now_kst)
    status_json = json.dumps(load_collect_status(), ensure_ascii=False, allow_nan=False)
    html = html.replace("__COLLECT_STATUS_JSON__", status_json.replace("</", "<\\/"))
    focus_total, focus_with_text = build_focus_bills_page(bills, now_kst)

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    news_bytes = dump_json(NEWS_JSON_PATH, news_rows)
    bills_bytes = dump_json(BILLS_JSON_PATH, bills)
    members_bytes = dump_json(MEMBERS_JSON_PATH, members)
    warnings_bytes = dump_json(WARNINGS_JSON_PATH, cluster_warnings)
    decisions_bytes = dump_json(DECISIONS_JSON_PATH, decisions)
    law_penalties_bytes = dump_json(LAW_PENALTIES_JSON_PATH, law_penalties)
    subordinate_laws_bytes = dump_json(SUBORDINATE_LAWS_JSON_PATH, subordinate_laws)
    # dump_json/sanitize는 행 목록용이라 {MST: [...]} 사전은 바로 쓴다(JSON에서 온 값이라 NaN이 없다).
    diffs_text = json.dumps(subordinate_law_diffs, ensure_ascii=False, separators=(",", ":"))
    with open(SUBORDINATE_LAW_DIFFS_JSON_PATH, "w", encoding="utf-8") as f:
        f.write(diffs_text)
    subordinate_law_diffs_bytes = len(diffs_text.encode("utf-8"))
    legislative_notices_bytes = dump_json(LEGISLATIVE_NOTICES_JSON_PATH, legislative_notices)
    law_meta_text = json.dumps(law_meta, ensure_ascii=False, separators=(",", ":"))
    with open(LAW_META_JSON_PATH, "w", encoding="utf-8") as f:
        f.write(law_meta_text)
    law_texts_text = json.dumps(law_texts, ensure_ascii=False, separators=(",", ":"))
    with open(LAW_TEXTS_JSON_PATH, "w", encoding="utf-8") as f:
        f.write(law_texts_text)
    html_kb = os.path.getsize(OUT_PATH) / 1024
    print(
        f"[정적 대시보드 생성 완료]\n"
        f"  {OUT_PATH:<20} {html_kb:8.0f}KB (인사 {len(personnel)}명)\n"
        f"  {FOCUS_PAGE_PATH:<20} 상법·자본시장법 법안 {focus_total}건 (제안이유 원문 {focus_with_text}건)\n"
        f"  {NEWS_JSON_PATH:<20} {news_bytes/1024:8.0f}KB (최근 {RECENT_DAYS_WINDOW}일 {len(news_rows)}건)\n"
        f"  {BILLS_JSON_PATH:<20} {bills_bytes/1024:8.0f}KB (법안 {len(bills)}건)\n"
        f"  {MEMBERS_JSON_PATH:<20} {members_bytes/1024:8.0f}KB (의원 {len(members)}명)\n"
        f"  {WARNINGS_JSON_PATH:<20} {warnings_bytes/1024:8.0f}KB (클러스터링 경고 {len(cluster_warnings)}건)\n"
        f"  {DECISIONS_JSON_PATH:<20} {decisions_bytes/1024:8.0f}KB (심·판결 {len(decisions)}건)\n"
        f"  {LAW_PENALTIES_JSON_PATH:<20} {law_penalties_bytes/1024:8.0f}KB (법령 벌칙/과징금 {len(law_penalties)}건)\n"
        f"  {SUBORDINATE_LAWS_JSON_PATH:<20} {subordinate_laws_bytes/1024:8.0f}KB (법령 공포·시행 {len(subordinate_laws)}건, 공포 법안 시행일 연결 {effective_matched}건)\n"
        f"  {SUBORDINATE_LAW_DIFFS_JSON_PATH:<20} {subordinate_law_diffs_bytes/1024:8.0f}KB (신구조문 대비 {len(subordinate_law_diffs)}건)\n"
        f"  {LEGISLATIVE_NOTICES_JSON_PATH:<20} {legislative_notices_bytes/1024:8.0f}KB (입법예고 {len(legislative_notices)}건)\n"
        f"  {LAW_META_JSON_PATH:<20} {len(law_meta_text.encode('utf-8'))/1024:8.0f}KB (행정규칙 {len(law_meta['rules'])}개)\n"
        f"  {LAW_TEXTS_JSON_PATH:<20} {len(law_texts_text.encode('utf-8'))/1024:8.0f}KB (조문 검색 문서 {len(law_texts)}개)"
    )


if __name__ == "__main__":
    build()
