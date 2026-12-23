"""분야별 수집 성공·실패 기록(data/collect_status.json) - 수집기들이 같이 쓴다.

수집기는 접속에 실패하면 기존 파일을 그대로 두고 정상 종료해서, 실행은 "성공"인데 자료는
어제 것인 날이 있었다(2026-12-15·12-20 법령 이력·입법예고). 그래서 결과를 여기 남기고
generate_html.py가 화면에 마지막 수집 시각과 경고로 보여 준다.

상태(state):
  ok      - 다 받음
  partial - 받았지만 일부가 빠짐(problem으로 적은 것이 있음). 마지막 수집 시각은 갱신한다.
  fail    - 못 받아서 기존 자료를 그대로 둠. 마지막 수집 시각(lastOk)은 옛 값을 유지한다.
수집기마다 따로 도는 프로세스라 아래 목록은 수집기 하나의 것이다.
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone

import paths

KST = timezone(timedelta(hours=9))
_problems = []  # 일부를 못 받은 이유 - 있으면 partial
_notes = []     # 참고로만 적는 것 - 경고로 치지 않음
_recorded = False


def run_started():
    """이번 워크플로 실행이 시작된 시각(KST). daily.yml이 RUN_STARTED_AT(UTC)을 넘긴다.
    "06시대 실행만" 판정에 쓴다 - 단계가 시작된 시각으로 보면 앞 단계가 길어진 날 07시를 넘겨
    수집을 통째로 거를 수 있다(2026-12-19엔 입법예고가 06:56:55에 시작)."""
    raw = os.environ.get("RUN_STARTED_AT", "").strip()
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(KST)
    except ValueError:
        return datetime.now(KST)


def problem(text):
    _problems.append(text)


def note(text):
    _notes.append(text)


def _summary(items):
    out = " / ".join(items[:3])
    return out + (f" 외 {len(items) - 3}건" if len(items) > 3 else "")


def load():
    try:
        with open(paths.COLLECT_STATUS, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(area, state, detail):
    global _recorded
    _recorded = True
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    # 저장소가 공개라 요청 주소에 섞인 키가 남지 않게 주소와 키 값은 지운다.
    detail = re.sub(r"https?://\S+", "(주소)", detail)
    detail = re.sub(r"(?i)\b(OC|KEY)=[^&\s]+", r"\1=***", detail)
    data = load()
    data[area] = {
        "lastTry": now,
        "lastOk": data.get(area, {}).get("lastOk", "") if state == "fail" else now,
        "state": state,
        "detail": " ".join(detail.split())[:200],
    }
    with open(paths.COLLECT_STATUS, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    if state != "ok":
        print(f"::warning::[수집 상태] {area} {state}: {data[area]['detail']}")


def done(area):
    """자료를 저장했을 때(바뀐 것이 없을 때 포함) 부른다."""
    _write(area, "partial" if _problems else "ok", _summary(_problems + _notes))


def fail(area, reason):
    """기존 자료를 그대로 두고 끝낼 때 부른다."""
    _write(area, "fail", _summary([reason] + _problems))


def run(area, main):
    """main()을 돌리고, 예외로 죽으면 실패로 적은 뒤 그대로 다시 올린다(단계는 실패로 표시됨)."""
    try:
        main()
    except Exception as e:
        if not _recorded:
            # 예외 문구에는 요청 주소가 들어갈 수 있어 종류만 적는다.
            fail(area, f"수집 중 오류({type(e).__name__})")
        raise
