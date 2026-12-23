"""저축은행중앙회 「입출금자유예금 금리 현황」 엑셀 → data/parking-fsb.json

2026-12-23부터 자동 수집 대신 사람이 주 1회 내려받은 엑셀을 반영한다
(중앙회 사이트가 자동 접속을 막는다 — 우회하지 않는다).

사용법
  python scripts/import-parking.py                  다운로드 폴더에서 찾아 미리보기만
  python scripts/import-parking.py 파일.xlsx         그 파일로 미리보기
  python scripts/import-parking.py [파일] --apply    실제 반영
  --force  변동이 비정상적으로 커서 막힌 경우, 내용을 눈으로 확인한 뒤에만
  --out D  결과를 쓸 폴더(기본 data/, 테스트용)
"""
import argparse
import datetime as dt
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAYOUTS = ["수시지급", "월지급", "분기지급", "반기지급", "연지급", "기타"]
MIN_KEEP = 0.8      # 직전 상품의 80% 미만만 남으면 일부만 받은 파일로 본다
MAX_CHANGED = 0.3   # 겹치는 상품의 30%가 한 번에 바뀌면 열을 잘못 읽은 것으로 본다


def squash(v):
    return re.sub(r"\s+", "", "" if v is None else str(v))


def clean(v):
    return re.sub(r"\s+", " ", "" if v is None else str(v)).strip()


def column_of(header):
    """머리글 → 필드. 「최고금리 적용 가능 금액」이 「최고금리」로 잡히지 않게 조건 열부터 본다."""
    h = squash(header)
    if not h:
        return None
    if re.search(r"(적용.*금액|금액.*적용|한도)", h):
        return "cond"
    if "우대조건" in h:
        return None
    if re.search(r"최고(우대)?금리", h):
        return "max"
    if re.search(r"(기본|최저)금리", h):
        return "base"
    if "지급방식" in h or "지급방법" in h or "지급주기" in h:
        return "payout"
    if "상품명" in h or h in ("상품", "금융상품"):
        return "product"
    if "저축은행" in h or h in ("은행명", "은행", "금융회사", "회사명", "금융회사명"):
        return "bank"
    if re.search(r"(공시|기준|제출|등록|수정).*일", h):
        return "disclosed"
    return None


class TableParser(HTMLParser):
    """확장자만 .xls이고 속은 HTML 표인 파일용"""

    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(clean("".join(self.cell)))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def read_sheets(path):
    raw = path.read_bytes()
    if raw[:2] == b"PK":
        import openpyxl
        wb = openpyxl.load_workbook(path, data_only=True)
        sheets = []
        for ws in wb.worksheets:
            grid = [[c.value for c in row] for row in ws.iter_rows()]
            for m in ws.merged_cells.ranges:  # 병합 셀은 왼쪽 위 값으로 채운다
                v = grid[m.min_row - 1][m.min_col - 1]
                for r in range(m.min_row - 1, m.max_row):
                    for c in range(m.min_col - 1, m.max_col):
                        grid[r][c] = v
            sheets.append(grid)
        return sheets
    if raw[:4] == b"\xd0\xcf\x11\xe0":
        import xlrd
        wb = xlrd.open_workbook(str(path))
        out = []
        for ws in wb.sheets():
            out.append([[xlrd.xldate_as_datetime(c.value, wb.datemode) if c.ctype == 3 else c.value
                         for c in ws.row(r)] for r in range(ws.nrows)])
        return out
    for enc in ("utf-8-sig", "cp949"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("글자 인코딩을 알 수 없습니다")
    if "<table" in text.lower():
        p = TableParser()
        p.feed(text)
        return [p.rows]
    import csv
    return [list(csv.reader(text.splitlines()))]


def find_header(grid):
    for i, row in enumerate(grid[:20]):
        cols = {}
        for j, v in enumerate(row):
            f = column_of(v)
            if f and f not in cols:
                cols[f] = j
        if {"bank", "product", "base", "max"} <= cols.keys():
            return i, cols
    return None


def rate(v):
    """3.5, "3.50%", "연 3.5" → 3.5. 비었거나 0이면 None(기존 수집기와 같은 규칙)"""
    if v is None or squash(v) in ("", "-"):
        return None
    m = re.search(r"\d+(?:\.\d+)?", str(v).replace(",", ""))
    if not m:
        return None
    n = round(float(m.group()), 4)
    return (int(n) if n == int(n) else n) or None


def date8(v):
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime("%Y%m%d")
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    d = re.sub(r"\D", "", str(v or ""))
    return d[:8] if len(d) >= 8 else ""


def amount(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{int(v):,}원 이하" if v else "제한없음"
    return clean(v)


def short_bank(v, known):
    b = clean(v)
    s = clean(re.sub(r"\(주\)|㈜|주식회사", "", b).replace("저축은행", ""))
    for k in known:
        if squash(k) in (squash(b), squash(s)):
            return k
    return s


def parse(path, prev):
    found = None
    for grid in read_sheets(path):
        h = find_header(grid)
        if h:
            found = (grid, *h)
            break
    if not found:
        raise ValueError("은행·상품명·기본금리·최고금리 열을 찾지 못했습니다")
    grid, hi, cols = found
    known = sorted({p["bank"] for p in prev})
    prev_by = {}
    for p in prev:
        prev_by.setdefault((squash(p["bank"]), squash(p["product"])), []).append(p)

    out, seen, no_payout, bad, last_bank = [], set(), [], [], ""
    for n, row in enumerate(grid[hi + 1:], hi + 2):
        def get(f):
            j = cols.get(f)
            return row[j] if j is not None and j < len(row) else None
        product = clean(get("product"))
        if not product or column_of(product) == "product":
            continue
        bank = short_bank(get("bank"), known) or last_bank
        last_bank = bank
        base, mx = rate(get("base")), rate(get("max"))
        if not bank or mx is None or mx > 20 or (base is not None and base > mx + 0.001):
            bad.append(f"{n}행 {bank}/{product} 기본 {get('base')} 최고 {get('max')}")
            continue
        old = prev_by.get((squash(bank), squash(product)), [])
        if old:
            product = old[0]["product"]  # 띄어쓰기 차이로 금리 이력이 끊기지 않게
        pays = [p for p in PAYOUTS if squash(p) in squash(get("payout"))]
        if not pays:  # 엑셀에 지급방식이 없으면 직전에 알던 값을 쓴다
            pays = [p for p in PAYOUTS if any(o["payout"] == p for o in old)]
        if not pays:
            pays = ["기타"]
            no_payout.append(f"{bank}/{product}")
        for pay in pays:
            if (bank, product, pay) in seen:
                continue
            seen.add((bank, product, pay))
            cond = amount(get("cond")) if "cond" in cols else (old[0]["maxRateCondition"] if old else "")
            out.append({"bank": bank, "product": product, "baseRate": base, "maxRate": mx,
                        "maxRateCondition": cond, "disclosedAt": date8(get("disclosed")) or (old[0]["disclosedAt"] if old else ""),
                        "payout": pay})
    out.sort(key=lambda p: (PAYOUTS.index(p["payout"]), -(p["maxRate"] or 0)))
    return out, no_payout, bad, cols


def newest_download():
    """최근 14일 안에 받은 파일 중 머리글이 맞는 가장 새 파일"""
    d = Path.home() / "Downloads"
    limit = dt.datetime.now().timestamp() - 14 * 86400
    files = [f for f in d.glob("*") if f.suffix.lower() in (".xls", ".xlsx", ".csv")
             and not f.name.startswith("~$") and f.stat().st_mtime > limit]
    for f in sorted(files, key=lambda f: -f.stat().st_mtime):
        try:
            if any(find_header(g) for g in read_sheets(f)):
                return f
        except Exception:
            continue
    return None


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "data"))
    a = ap.parse_args()

    src = Path(a.file) if a.file else newest_download()
    if not src or not src.exists():
        sys.exit("엑셀을 찾지 못했습니다. 중앙회 입출금자유예금 화면에서 「엑셀 다운로드」로 받은 뒤 다시 실행하세요.")
    prev_doc = json.loads((ROOT / "data" / "parking-fsb.json").read_text(encoding="utf-8"))
    prev = prev_doc["products"]
    try:
        items, no_payout, bad, cols = parse(src, prev)
    except ValueError as e:
        sys.exit(f"읽기 실패: {e} — {src.name}")

    taken = dt.datetime.fromtimestamp(src.stat().st_mtime, dt.timezone.utc)
    pm = {(p["bank"], p["product"]): p for p in prev}
    nm = {(p["bank"], p["product"]): p for p in items}
    changed = [k for k in nm if k in pm and (nm[k]["baseRate"], nm[k]["maxRate"]) != (pm[k]["baseRate"], pm[k]["maxRate"])]
    added, gone = [k for k in nm if k not in pm], [k for k in pm if k not in nm]
    print(f"파일: {src.name} (받은 시각 {taken.astimezone():%Y-%m-%d %H:%M})")
    print(f"읽은 열: {', '.join(cols)}")
    print(f"상품 {len(pm)} → {len(nm)}개 · 금리변경 {len(changed)} · 추가 {len(added)} · 삭제 {len(gone)}")
    for k in changed:
        print(f"  변경 {k[0]}/{k[1]}: {pm[k]['baseRate']}~{pm[k]['maxRate']} → {nm[k]['baseRate']}~{nm[k]['maxRate']}")
    for k in added:
        print(f"  추가 {k[0]}/{k[1]}: {nm[k]['baseRate']}~{nm[k]['maxRate']}")
    for k in gone:
        print(f"  삭제 {k[0]}/{k[1]}")
    for x in no_payout:
        print(f"  ⚠️ 지급방식을 몰라 「기타」로 넣음: {x}")
    for x in bad:
        print(f"  ⚠️ 건너뜀: {x}")

    stop = []
    common = len(pm) - len(gone)
    if common < len(pm) * MIN_KEEP:
        stop.append(f"직전 상품 {len(pm)}개 중 {common}개만 있음(검색 조건이 걸린 채 받았을 수 있음)")
    if common and len(changed) > max(5, common * MAX_CHANGED):
        stop.append(f"금리가 한꺼번에 {len(changed)}개 바뀜(열을 잘못 읽었을 수 있음)")
    if len(bad) > 5:
        stop.append(f"읽지 못한 행 {len(bad)}개")
    if taken <= dt.datetime.fromisoformat(prev_doc["fetchedAt"].replace("Z", "+00:00")):
        stop.append("지금 데이터보다 오래된 파일")
    if stop:
        print("🔴 막음: " + " / ".join(stop))
        if not a.force:
            sys.exit(2)
    if not a.apply:
        print("미리보기만 했습니다. 반영하려면 --apply")
        return

    out = Path(a.out)
    stamp = taken.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    fresh = [p for p in items if (p["bank"], p["product"]) not in pm]

    def write(name, doc):
        (out / name).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    write("parking-new.json", {"detectedAt": stamp, "products": fresh})
    write("parking-fsb.json", {"fetchedAt": stamp, "source": "저축은행중앙회 소비자포털(엑셀)", "products": items})
    print(f"저장 완료: {len(items)}행 → {out / 'parking-fsb.json'}")


if __name__ == "__main__":
    main()
