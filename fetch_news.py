"""국세청 · 재정경제부가 공개한 소식의 제목과 원문 주소를 모아 news.json 으로 저장한다.
GitHub Actions 에서 하루 한 번 실행된다. 파이썬 기본 기능만 사용.

- 국세청은 RSS · API가 없어 누리집 게시판 목록을 읽는다.
- 재정경제부는 RSS에서 세금과 관련된 제목만 고른다.
- 기관마다 보여 줄 건수(limit)를 정해 한 기관이 목록을 다 차지하지 않게 한다.
- 어느 한 곳을 못 읽으면 그곳의 글은 지난번 news.json 것을 그대로 둔다.
- 다 읽은 때를 묶음마다 news.json 의 ok 에 적어 두고, `python fetch_news.py --check` 는
  STALE_HOURS 넘게 못 읽은 묶음이 있으면 실패로 끝난다(GitHub 가 실패 메일을 보낸다)."""

import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

KST = timezone(timedelta(hours=9))
OUT = "news.json"
TIMEOUT = 30
STALE_HOURS = 40      # 하루 한 번 도니까, 이틀 이어서 못 읽으면 알린다(하루 일시 오류는 넘어감)

NTS = "https://www.nts.go.kr/nts/na/ntt/"
MOFE = "https://mofe.go.kr/com/detailRssTagService.do?bbsId="

# key: 묶음 이름, src: 화면에 보이는 기관 이름, limit: 보여 줄 건수, tax_only: 세금 관련 제목만
GROUPS = [
    {"key": "nts_press", "src": "국세청", "kind": "nts", "limit": 8, "tax_only": False,
     "boards": [("2201", "1028")]},
    {"key": "nts_letter", "src": "국세청", "kind": "nts", "limit": 3, "tax_only": False,
     "boards": [("2209", "1022")]},
    {"key": "mofe", "src": "재정경제부", "kind": "rss", "limit": 4, "tax_only": True,
     "boards": [MOFE + "MOSFBBS_000000000028", MOFE + "MOSFBBS_000000000030"]},
]

TAX = re.compile(
    r"세금|세법|세제|세율|세액|세정|과세|납세|국세|지방세|소득세|법인세|부가가치세|부가세|상속세|증여세"
    r"|양도세|양도소득|종부세|종합부동산세|개별소득세|증권거래세|원천징수|연말정산|소득공제|공제"
    r"|근로장려|자녀장려|현금영수증|홈택스|가업승계|새해 달라지는|하반기 달라지는")
# 세금 낱말이 들어 있어도 고객에게 필요 없는 글(모든 기관에 적용)
SKIP = re.compile(r"포상|시상|수상작|공개검증|공모전|채용|국세수입|공제회")


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (news-collector)"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
        return res.read()


def clean(text):
    text = re.sub(r"<[^>]+>", "", text or "")
    return " ".join(html.unescape(text).split())


def https(url):
    """재정경제부는 http 로 열면 그 글이 아니라 첫 화면으로 보내므로 https 로 바꾼다."""
    return re.sub(r"^http://", "https://", (url or "").strip())


def to_date(value):
    if not value:
        return ""
    try:
        return parsedate_to_datetime(value).astimezone(KST).strftime("%Y.%m.%d")
    except Exception:
        pass
    m = re.search(r"(\d{4})[-.](\d{2})[-.](\d{2})", value)
    return ".".join(m.groups()) if m else ""


def read_rss(url):
    items = []
    for node in ET.fromstring(fetch(url)).iter("item"):
        items.append({
            "title": clean(node.findtext("title")),
            "date": to_date(node.findtext("pubDate") or node.findtext("date")),
            "url": https(node.findtext("link")),
        })
    return items


def read_nts(board):
    mi, bbs = board
    page = fetch(f"{NTS}selectNttList.do?mi={mi}&bbsId={bbs}").decode("utf-8", "replace")
    items = []
    for row in re.findall(r"<tr\b.*?</tr>", page, re.S):
        link = re.search(r'<a\b[^>]*data-id="(\d+)"[^>]*class="nttInfoBtn"[^>]*>(.*?)</a>', row, re.S)
        date = re.search(r'data-table="date"[^>]*>(.*?)</td>', row, re.S)
        if link and date:
            items.append({
                "title": clean(re.sub(r"<(span|em|i|b)\b[^>]*>\s*N(?:EW)?\s*</\1>", "", link.group(2), flags=re.I)),
                "date": to_date(date.group(1)),
                "url": f"{NTS}selectNttInfo.do?mi={mi}&bbsId={bbs}&nttSn={link.group(1)}",
            })
    return items


def wanted(group, title):
    return not SKIP.search(title) and (not group["tax_only"] or bool(TAX.search(title)))


def load_old():
    """지난번에 저장한 (묶음별 글, 묶음별 마지막으로 다 읽은 때).
    group 이 없는 옛 형식은 모두 재정경제부 글이다."""
    old, read_at = {}, {}
    if os.path.exists(OUT):
        try:
            with open(OUT, encoding="utf-8") as fp:
                data = json.load(fp)
            for item in data.get("items", []):
                item["url"] = https(item.get("url"))
                old.setdefault(item.get("group", "mofe"), []).append(item)
            read_at = data.get("ok", {})
        except Exception as err:
            print(f"[알림] 지난 {OUT} 을 못 읽음 -> {err}")
    return old, read_at


def collect(group, old):
    """(이 묶음에 보여 줄 글, 한 곳이라도 읽었는지, 모두 읽었는지)"""
    read = read_nts if group["kind"] == "nts" else read_rss
    fresh, failed = [], False
    for board in group["boards"]:
        try:
            got = [i for i in read(board) if i["title"] and i["url"] and i["date"]]
            if not got:
                raise ValueError("글이 0건 (게시판 모양이 바뀌었을 수 있음)")
            fresh += got
            print(f"[성공] {group['key']} {board} {len(got)}건")
        except Exception as err:
            failed = True
            print(f"[실패] {group['key']} {board} -> {err}")

    # 지난번 글을 이어 붙인다. 모두 잘 읽었으면, 읽은 기간 안인데 목록에 없는 글은 원문이 내려간 것이라 뺀다.
    oldest = min((i["date"] for i in fresh), default="")
    keep = [i for i in old if failed or i["date"] < oldest]
    seen, out = set(), []
    for item in fresh + keep:
        if item["url"] in seen or not wanted(group, item["title"]):
            continue
        seen.add(item["url"])
        out.append({"src": group["src"], "group": group["key"],
                    "title": item["title"], "date": item["date"], "url": item["url"]})
    out.sort(key=lambda i: i["date"], reverse=True)
    return out[:group["limit"]], bool(fresh), not failed


def check():
    """오래 못 읽은 묶음이 있으면 실패로 끝낸다."""
    _, read_at = load_old()
    now, bad = datetime.now(KST), []
    for group in GROUPS:
        last = read_at.get(group["key"], "")
        try:
            hours = (now - datetime.strptime(last, "%Y.%m.%d %H:%M").replace(tzinfo=KST)).total_seconds() / 3600
        except ValueError:
            hours = None
        if hours is None or hours > STALE_HOURS:
            bad.append(f"{group['src']}({group['key']}) 마지막으로 읽은 때: {last or '없음'}")
    if bad:
        text = "홈페이지 소식 수집이 멈췄습니다 - " + " / ".join(bad)
        print(f"::error title=소식 수집 멈춤::{text}")
        sys.exit(1)
    print("모든 기관을 제때 읽고 있음")


def main():
    (old, read_at), items, any_ok = load_old(), [], False
    now = datetime.now(KST)
    for group in GROUPS:
        got, some, full = collect(group, old.get(group["key"], []))
        items += got
        any_ok = any_ok or some
        if full:
            read_at[group["key"]] = now.strftime("%Y.%m.%d %H:%M")

    if not any_ok or not items:
        print(f"새로 읽은 곳이 없어 {OUT} 을 변경하지 않는다.")
        return

    items.sort(key=lambda i: i["date"], reverse=True)   # 같은 날이면 GROUPS 순서(국세청 먼저)
    data = {"updated": now.strftime("%Y.%m.%d"), "ok": read_at, "items": items}
    with open(OUT, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    print(f"{len(items)}건 저장 완료")


if __name__ == "__main__":
    check() if "--check" in sys.argv else main()
