"""[임시] 공정위 × 재건축·재개발·정비사업 기사 수집 (지난 10년: 2016년~현재).

네이버 뉴스 검색 API에는 기간 조건이 없고 검색어당 1,000건까지만 받으므로 옛 기사에 닿지 못한다.
그래서 두 가지를 같이 쓴다.
  1) 웹 검색(search.naver.com, 뉴스 탭)을 반기 단위 기간으로 나눠 관련도순으로 받는다(주 수집원).
     관련 기사가 한 건도 없는 페이지가 나오면 그 기간·검색어는 멈춘다.
  2) 뉴스 검색 API를 최신순·관련도순으로 각 1,000건씩 받는다(보충). 키가 없으면 건너뛴다.
제목·요약에 공정위 말과 정비사업 말이 함께 있는 기사만 남기고, 분류를 붙여 엑셀 하나로 저장한다.

대시보드 수집(src/)과 관계없는 일회성 도구다. 결과는 커밋하지 않고 Actions Artifact로만 올린다.
다 쓰면 이 폴더와 .github/workflows/naver-redevelopment-once.yml을 지운다.

  python collect_redevelopment_news.py --start-year 2016 --out-dir out
  python collect_redevelopment_news.py --start-year 2016 --end-year 2017 --out-dir out   # 앞 구간만 추가로
  python collect_redevelopment_news.py --limit-queries 1 --start-year 2018 --end-year 2018   # 시험
"""
import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils import get_column_letter

KST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
WEB_URL = "https://search.naver.com/search.naver"
API_URL = "https://openapi.naver.com/v1/search/news.json"
WEB_PAGES = 15          # 기간·검색어당 최대 15페이지(150건)
WEB_INTERVAL = 0.6
API_INTERVAL = 0.15

QUERIES = [
    "공정위 재건축", "공정위 재개발", "공정위 정비사업", "공정거래위원회 재건축 조합",
    "공정위 시공사 선정", "재건축 담합 공정위", "정비사업 입찰 담합", "공정위 리모델링 조합",
    "공정위 재건축 허위광고", "공정위 정비업체 담합", "공정위 재개발 조합 갑질", "공정위 가로주택정비",
    "공정위 도시정비", "공정위 재건축 하도급",
]

FTC = re.compile(r"공정위|공정거래위|공정거래법|공정거래")
JB = re.compile(r"재건축|재개발|정비사업|정비구역|정비조합|가로주택|소규모주택정비|리모델링|"
                r"시공사\s?선정|시공권|도시정비|정비업체")
CATS = [
    ("담합·입찰방해", r"담합|들러리|짬짜미|입찰\s?방해|카르텔"),
    ("허위·과장광고", r"광고|표시광고|허위|과장"),
    ("수주 비리·금품·홍보", r"금품|향응|홍보요원|OS요원|사전\s?홍보|비리|매표|이사비|무상\s?제공"),
    ("하도급·갑질", r"하도급|갑질|대금\s?미지급|부당\s?특약"),
    ("계약·약관·공사비", r"약관|표준계약서|공사비|계약서|불공정\s?계약|증액"),
    ("조합·사업자단체·정비업체", r"사업자단체|정비업체|추진위|조합장|협회"),
    ("일감몰아주기·지배구조", r"일감|사익편취|내부거래|총수|지배구조"),
]


def strip(s):
    return ILLEGAL_CHARACTERS_RE.sub("", html.unescape(re.sub(r"<[^>]+>", "", s or ""))).strip()


def relevance(title, body):
    tj, tf = bool(JB.search(title)), bool(FTC.search(title))
    bj, bf = bool(JB.search(body)), bool(FTC.search(body))
    if tj and tf:
        return "상"
    if (tj and bf) or (tf and bj):
        return "중"
    return ""


def categorize(title, body):
    c = [n for n, p in CATS if re.search(p, title)] or [n for n, p in CATS if re.search(p, title + " " + body)]
    return " / ".join(c[:2]) if c else "기타"


# ── 1) 웹 검색 ───────────────────────────────────────────
def _get(session, url, params, stats, min_len):
    for attempt in range(4):
        time.sleep(WEB_INTERVAL * (1 + 3 * attempt))
        stats["web_calls"] += 1
        try:
            r = session.get(url, params=params, timeout=20)
            if r.status_code == 200 and len(r.text) > min_len:
                return r.text
            stats["web_bad"] += 1
        except requests.RequestException:
            stats["web_bad"] += 1
    return ""


def web_first(session, q, ds, de, stats):
    """첫 페이지(10건)와 다음 결과를 부르는 주소(스크롤 API)."""
    params = {"where": "news", "query": q, "sort": "0", "pd": "3", "ds": ds, "de": de,
              "nso": f"so:r,p:from{ds.replace('.', '')}to{de.replace('.', '')}"}
    h = _get(session, WEB_URL, params, stats, 30000)
    m = re.search(r'"url":\s*"(https:\\/\\/s\.search\.naver\.com\\/p\\/newssearch\\/[^"]*tab\\/more[^"]+)"', h)
    more = json.loads('"' + m.group(1) + '"') if m else ""
    return h, more


def _strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for v in o.values():
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)


def web_more(session, more_url, start, stats):
    """스크롤 API로 start번째부터. 응답이 JSON이면 안의 HTML 조각을 모두 이어 붙인다.
    (2026-12 기준 화면은 search.naver.com의 start를 무시하고 같은 10건을 되풀이해 준다)"""
    url = re.sub(r"([?&]start=)\d+", lambda m: m.group(1) + str(start), more_url)
    t = _get(session, url, None, stats, 50)
    if t.lstrip().startswith(("{", "[")):
        try:
            return "\n".join(_strings(json.loads(t)))
        except ValueError:
            pass
    return t


def web_parse(h):
    items = []
    for p in h.split('data-sds-comp="Profile"')[1:]:
        tm = re.search(r'href="([^"]+)"[^>]*data-heatmap-target="\.tit"><span[^>]*>(.*?)</span>', p)
        if not tm:
            continue
        bm = re.search(r'data-heatmap-target="\.body"><span[^>]*>(.*?)</span>', p)
        pm = re.search(r'data-heatmap-target="\.prof"><span[^>]*>([^<]+)</span>', p)
        dm = re.search(r">(\d{4}\.\d{1,2}\.\d{1,2})\.<", p)
        if dm:
            date = datetime.strptime(dm.group(1), "%Y.%m.%d").strftime("%Y-%m-%d")
        else:  # 최근 기사는 "3일 전"·"5시간 전"으로 나온다
            rm = re.search(r">(\d+)(일|시간|분) 전<", p)
            delta = {"일": "days", "시간": "hours", "분": "minutes"}
            date = ((datetime.now(KST) - timedelta(**{delta[rm.group(2)]: int(rm.group(1))})).strftime("%Y-%m-%d")
                    if rm else "")
        nm = re.search(r'href="(https://n\.news\.naver\.com/[^"]+)"', p)
        items.append({
            "title": strip(tm.group(2)), "link": html.unescape(tm.group(1)),
            "body": strip(bm.group(1)) if bm else "", "press": strip(pm.group(1)) if pm else "",
            "date": date,
            "naver": html.unescape(nm.group(1)) if nm else "",
        })
    return items


def periods(y0, y1, today):
    out = []
    for y in range(y0, y1 + 1):
        for a, b in (("01.01", "06.30"), ("07.01", "12.31")):
            ds, de = f"{y}.{a}", f"{y}.{b}"
            if ds > today:
                continue
            out.append((ds, min(de, today)))
    return out


def collect_web(queries, y0, y1, today, stats, logs):
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    rows = []
    for q in queries:
        for ds, de in periods(y0, y1, today):
            got = rel = 0
            seen = set()
            h, more = web_first(s, q, ds, de, stats)
            for page in range(WEB_PAGES):
                if page:
                    if not more:
                        stats["web_no_more_url"] += 1
                        break
                    h = web_more(s, more, 1 + 10 * page, stats)
                it = [x for x in web_parse(h) if x["link"] not in seen]
                seen.update(x["link"] for x in it)
                for x in it:
                    x.update(source="웹", query=q)
                rows += it
                got += len(it)
                page_rel = sum(1 for x in it if relevance(x["title"], x["body"]))
                rel += page_rel
                if not it or page_rel == 0:
                    break
            logs.append({"수집원": "웹", "검색어": q, "기간": f"{ds}~{de}", "받은 건수(새 기사)": got, "관련 건수": rel})
            print(f"[웹] {q} {ds}~{de}: {got}건(관련 {rel})", flush=True)
            if stats["web_calls"] >= 40 and stats["web_bad"] / stats["web_calls"] > 0.5:
                print("[경고] 웹 검색 응답 절반 이상 실패 - 차단으로 보고 웹 수집을 멈춥니다.", flush=True)
                stats["web_blocked"] = True
                return rows
    return rows


# ── 2) 검색 API(보충) ────────────────────────────────────
def collect_api(queries, stats, logs):
    cid = (os.environ.get("NAVER_CLIENT_ID") or "").strip().strip("'\"")
    sec = (os.environ.get("NAVER_CLIENT_SECRET") or "").strip().strip("'\"")
    if not cid or not sec:
        print("[API] 키가 없어 건너뜁니다.", flush=True)
        return []
    headers = {"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": sec}
    rows = []
    for q in queries:
        for sort in ("date", "sim"):
            got = 0
            for start in range(1, 1001, 100):
                time.sleep(API_INTERVAL)
                stats["api_calls"] += 1
                try:
                    r = requests.get(API_URL, headers=headers, timeout=15,
                                     params={"query": q, "display": 100, "start": start, "sort": sort})
                except requests.RequestException:
                    break
                if r.status_code in (401, 403):
                    print(f"[API] 인증 실패({r.status_code}) - API 보충을 멈춥니다.", flush=True)
                    return rows
                if r.status_code != 200:
                    break
                items = r.json().get("items", [])
                for i in items:
                    try:
                        d = parsedate_to_datetime(i["pubDate"]).astimezone(KST).strftime("%Y-%m-%d")
                    except Exception:
                        d = ""
                    link = i.get("originallink") or i.get("link", "")
                    naver = i.get("link", "") if "n.news.naver.com" in i.get("link", "") else ""
                    rows.append({"title": strip(i.get("title")), "body": strip(i.get("description")),
                                 "link": link, "naver": naver, "press": "", "date": d,
                                 "source": f"API({sort})", "query": q})
                got += len(items)
                if len(items) < 100:
                    break
            logs.append({"수집원": f"API({sort})", "검색어": q, "기간": "", "받은 건수(새 기사)": got, "관련 건수": ""})
            print(f"[API {sort}] {q}: {got}건", flush=True)
    return rows


# ── 정리·저장 ────────────────────────────────────────────
def norm_title(t):
    return re.sub(r"[^0-9A-Za-z가-힣]", "", t)


def finalize(rows, start_date, end_date="9999-12-31"):
    by_link, by_title = {}, {}
    for r in rows:
        rel = relevance(r["title"], r["body"])
        # 끝 연도 뒤 기사도 뺀다 - 뉴스 검색 API 보충분(최신순)은 기간 조건이 없어 앞 구간만 받을 때 최근 기사가 섞였다
        if not rel or not r["date"] or r["date"] < start_date or r["date"] > end_date:
            continue
        key = r["link"] or r["naver"]
        nt = norm_title(r["title"])
        cur = by_link.get(key) or by_title.get(nt)
        if cur:
            cur["queries"].add(r["query"])
            cur["sources"].add(r["source"])
            for f in ("press", "naver", "body"):
                if not cur[f] and r[f]:
                    cur[f] = r[f]
            continue
        rec = dict(r, rel=rel, queries={r["query"]}, sources={r["source"]})
        by_link[key] = rec
        by_title[nt] = rec
    out = list({id(v): v for v in by_link.values()}.values())
    for r in out:
        r["cat"] = categorize(r["title"], r["body"])
    out.sort(key=lambda r: (r["date"], r["title"]))
    return out


def save_xlsx(recs, logs, stats, path):
    wb = Workbook()
    ws = wb.active
    ws.title = "기사"
    head = ["발행일", "연도", "관련도", "분류", "제목", "언론사", "요약(검색 결과)", "원문링크", "네이버링크", "수집원", "검색어"]
    ws.append(head)
    for r in recs:
        ws.append([r["date"], int(r["date"][:4]), r["rel"], r["cat"], r["title"], r["press"], r["body"],
                   r["link"], r["naver"], ", ".join(sorted(r["sources"])), ", ".join(sorted(r["queries"]))])
    widths = [11, 6, 7, 22, 60, 14, 80, 40, 40, 14, 30]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    fill = PatternFill("solid", fgColor="DDEBF7")
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = fill
        c.alignment = Alignment(horizontal="center")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    ws2 = wb.create_sheet("연도별")
    ws2.append(["연도", "관련도 상", "관련도 중", "합계"])
    years = sorted({r["date"][:4] for r in recs})
    for y in years:
        a = sum(1 for r in recs if r["date"][:4] == y and r["rel"] == "상")
        b = sum(1 for r in recs if r["date"][:4] == y and r["rel"] == "중")
        ws2.append([int(y), a, b, a + b])

    ws3 = wb.create_sheet("수집로그")
    ws3.append(["수집원", "검색어", "기간", "받은 건수(새 기사)", "관련 건수"])
    for l in logs:
        ws3.append(list(l.values()))
    ws3.append([])
    for k, v in stats.items():
        ws3.append([k, str(v)])
    wb.save(path)


def main():
    global WEB_INTERVAL
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-year", type=int, default=2016)
    ap.add_argument("--end-year", type=int, default=datetime.now(KST).year)
    ap.add_argument("--limit-queries", type=int, default=0)
    ap.add_argument("--query-from", type=int, default=1, help="이 번호(1부터) 검색어부터 받는다. 막혀서 끊긴 뒤 이어 받을 때")
    ap.add_argument("--web-interval", type=float, default=0.6, help="웹 검색 호출 간격(초)")
    ap.add_argument("--skip-api", action="store_true")
    ap.add_argument("--out-dir", default="out")
    a = ap.parse_args()

    WEB_INTERVAL = a.web_interval
    queries = QUERIES[a.query_from - 1:]
    queries = queries[: a.limit_queries] if a.limit_queries else queries
    today = datetime.now(KST).strftime("%Y.%m.%d")
    stats = {"web_calls": 0, "web_bad": 0, "web_no_more_url": 0, "web_blocked": False, "api_calls": 0}
    logs = []
    print(f"검색어 {len(queries)}개, {a.start_year}~{a.end_year}년", flush=True)

    rows = collect_web(queries, a.start_year, a.end_year, today, stats, logs)
    if not a.skip_api:
        rows += collect_api(queries, stats, logs)
    recs = finalize(rows, f"{a.start_year}-01-01", f"{a.end_year}-12-31")

    Path(a.out_dir).mkdir(parents=True, exist_ok=True)
    path = Path(a.out_dir) / f"공정위_정비사업_뉴스_{a.start_year}-{a.end_year}_{datetime.now(KST):%y%m%d}.xlsx"
    save_xlsx(recs, logs, stats, path)

    print("===== 요약 =====")
    print(f"받은 행 {len(rows)}건 → 관련·중복제거 후 {len(recs)}건 (상 {sum(r['rel'] == '상' for r in recs)})")
    for y in sorted({r['date'][:4] for r in recs}):
        print(f"  {y}년: {sum(1 for r in recs if r['date'][:4] == y)}건")
    print(f"웹 호출 {stats['web_calls']}회(실패 {stats['web_bad']}, 다음주소 없음 {stats['web_no_more_url']}, 차단판정 {stats['web_blocked']}), API 호출 {stats['api_calls']}회")
    print(f"저장: {path}")
    if not recs:
        sys.exit("[오류] 관련 기사가 0건입니다. 수집로그를 확인하세요.")


if __name__ == "__main__":
    main()
