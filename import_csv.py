"""
import_csv.py
=============
제주도 공공데이터 관광지 CSV → MySQL `spots`,
그리고 CLIP 이미지 39곳 → `clip_spots` 매핑.

    python import_csv.py --schema          # 스키마부터 만들고 임포트
    python import_csv.py                   # 임포트만
    python import_csv.py --csv <경로>      # CSV 위치 직접 지정
    python import_csv.py --dry-run         # DB에 쓰지 않고 파싱 결과만 확인

CSV 원본: 제주특별자치도_관내_관광지데이터_20251231.csv (utf-8-sig, 18컬럼, 1,046행)

관광지명 매칭에 대해
--------------------
CLIP이 쓰는 이름은 `data/` 아래 폴더명이고, 거기엔 분야가 덧붙어 있다
(`금오름 오름·분화구`, `용머리해안해안·지질`). 공공데이터 쪽 이름과 글자가 달라서
① 완전일치 → ② 가장 긴 접두사 일치 → ③ 공공데이터 이름이 폴더명으로 시작
순으로 찾고, 그래도 엉뚱하게 붙는 3곳은 아래 MANUAL 로 못박았다.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from pathlib import Path

import db

ROOT = Path(__file__).resolve().parent
import os  # noqa: E402
# CLIP 추천 프로젝트 위치. 기본은 이 폴더와 나란히 있는 OpenClip_Jeju-place-recommendation
CLIP_PROJECT = Path(os.environ.get("CLIP_DIR",
                                   ROOT.parent / "OpenClip_Jeju-place-recommendation"))

CSV_CANDIDATES = [
    ROOT / "data" / "제주특별자치도_관내_관광지데이터_20251231.csv",
    Path.home() / "Downloads" / "제주특별자치도_관내_관광지데이터_20251231.csv",
    CLIP_PROJECT / "data" / "제주특별자치도_관내_관광지데이터_20251231.csv",
]

# 자동 매칭이 엉뚱한 곳에 붙는 관광지 (폴더명 → 공공데이터 관광지명)
MANUAL = {
    "삼양검은모래해변": "삼양해수욕장",        # 자동으로는 '삼양검은모래축제'(문화)에 붙는다
    "우도": "우도(해양도립공원)",              # '우도봉'(오름)이 아니라 섬 전체
    "한라산": "한라산국립공원",                # '한라산둘레길'이 아니라 국립공원
}

COLUMNS = [
    ("csv_seq", "연번", "int"),
    ("name", "관광지명", "str"),
    ("field", "관광지 분야", "str"),
    ("kind", "관광지 구분", "str"),
    ("road_address", "소재지도로명주소", "str"),
    ("lot_address", "소재지지번주소", "str"),
    ("lat", "위도", "float"),
    ("lon", "경도", "float"),
    ("area_m2", "면적", "int"),
    ("public_facility", "공공편익시설정보", "str"),
    ("lodging_info", "숙박시설정보", "str"),
    ("designated_on", "지정일자", "date"),
    ("capacity", "수용인원수", "int"),
    ("parking_slots", "주차가능수", "int"),
    ("intro", "관광지소개", "text"),
    ("manager_tel", "관리기관전화번호", "str"),
    ("manager_name", "관리기관명", "str"),
    ("data_base_date", "데이터기준일자", "date"),
]

MAXLEN = {"name": 150, "field": 30, "kind": 30, "road_address": 255,
          "lot_address": 255, "public_facility": 255, "lodging_info": 255,
          "manager_tel": 50, "manager_name": 100}


# ══════════════════════════════════════════════════════════════
# CSV 파싱
# ══════════════════════════════════════════════════════════════

def find_csv(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.exists():
            sys.exit(f"CSV를 찾을 수 없습니다: {p}")
        return p
    for p in CSV_CANDIDATES:
        if p.exists():
            return p
    sys.exit("CSV를 찾을 수 없습니다. --csv 로 경로를 지정하세요.\n  찾아본 곳:\n   "
             + "\n   ".join(str(p) for p in CSV_CANDIDATES))


def read_csv(path: Path) -> list[dict]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp949", "utf-8"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        sys.exit(f"인코딩을 알 수 없습니다: {path}")
    return list(csv.DictReader(io.StringIO(text)))


def _num(s: str) -> str:
    return re.sub(r"[,\s]", "", s or "")


def parse_row(raw: dict, warn: list[str]) -> dict | None:
    out: dict = {}
    for col, header, kind in COLUMNS:
        v = (raw.get(header) or "").strip()
        if not v:
            out[col] = None
            continue
        try:
            if kind == "int":
                out[col] = int(float(_num(v)))
            elif kind == "float":
                out[col] = float(_num(v))
            elif kind == "date":
                m = re.search(r"(\d{4})[-.\/]?(\d{2})[-.\/]?(\d{2})", v)
                out[col] = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None
            else:
                out[col] = v[:MAXLEN[col]] if col in MAXLEN else v
        except ValueError:
            warn.append(f"{raw.get('관광지명', '?')}: {header}='{v}' 해석 불가 → NULL")
            out[col] = None
    if not out.get("name") or out.get("csv_seq") is None:
        return None
    return out


# ══════════════════════════════════════════════════════════════
# 이름 매칭
# ══════════════════════════════════════════════════════════════

def match_name(folder: str, names: dict[str, int]) -> tuple[str | None, str]:
    f = (folder or "").strip()
    if f in MANUAL:
        target = MANUAL[f]
        return (target, "manual") if target in names else (None, "none")
    if f in names:
        return f, "exact"
    for n in range(len(f), 1, -1):
        p = f[:n].strip(" ·")
        if p in names:
            return p, "prefix"
    cand = sorted((x for x in names if x.startswith(f[:4])), key=len)
    return (cand[0], "startswith") if cand else (None, "none")


def load_spot_index() -> list[dict]:
    p = CLIP_PROJECT / "processed" / "spot_index.json"
    if not p.exists():
        print(f"  [--] spot_index.json 없음 ({p}) → clip_spots 매핑 생략")
        return []
    return json.loads(p.read_text(encoding="utf-8"))


def first_image(folder: str) -> str | None:
    d = CLIP_PROJECT / "data" / folder
    if not d.is_dir():
        return None
    for f in sorted(d.iterdir()):
        if f.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
            return f"data/{folder}/{f.name}"
    return None


# ══════════════════════════════════════════════════════════════
# 적재
# ══════════════════════════════════════════════════════════════

INSERT_SPOT = """
INSERT INTO spots
  (csv_seq, name, field, kind, road_address, lot_address, lat, lon, area_m2,
   public_facility, lodging_info, designated_on, capacity, parking_slots,
   intro, manager_tel, manager_name, data_base_date)
VALUES
  (%(csv_seq)s, %(name)s, %(field)s, %(kind)s, %(road_address)s, %(lot_address)s,
   %(lat)s, %(lon)s, %(area_m2)s, %(public_facility)s, %(lodging_info)s,
   %(designated_on)s, %(capacity)s, %(parking_slots)s, %(intro)s,
   %(manager_tel)s, %(manager_name)s, %(data_base_date)s)
ON DUPLICATE KEY UPDATE
  name = VALUES(name), field = VALUES(field), kind = VALUES(kind),
  road_address = VALUES(road_address), lot_address = VALUES(lot_address),
  lat = VALUES(lat), lon = VALUES(lon), area_m2 = VALUES(area_m2),
  public_facility = VALUES(public_facility), lodging_info = VALUES(lodging_info),
  designated_on = VALUES(designated_on), capacity = VALUES(capacity),
  parking_slots = VALUES(parking_slots), intro = VALUES(intro),
  manager_tel = VALUES(manager_tel), manager_name = VALUES(manager_name),
  data_base_date = VALUES(data_base_date)
"""

INSERT_CLIP = """
INSERT INTO clip_spots (clip_idx, spot_id, folder_name, match_method, image_path, caption_cnt)
VALUES (%(clip_idx)s, %(spot_id)s, %(folder_name)s, %(match_method)s,
        %(image_path)s, %(caption_cnt)s)
ON DUPLICATE KEY UPDATE
  spot_id = VALUES(spot_id), folder_name = VALUES(folder_name),
  match_method = VALUES(match_method), image_path = VALUES(image_path),
  caption_cnt = VALUES(caption_cnt)
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="제주 관광지 CSV → MySQL")
    ap.add_argument("--csv", help="CSV 경로")
    ap.add_argument("--schema", action="store_true", help="schema.sql 먼저 실행")
    ap.add_argument("--dry-run", action="store_true", help="DB에 쓰지 않음")
    args = ap.parse_args()

    print(f"접속 대상: {db.dsn()}")

    if args.schema and not args.dry_run:
        print("\n── 스키마 적용 ──")
        try:
            n = db.apply_schema()
        except db.DbUnavailable as e:
            sys.exit(f"[!!] {e}")
        print(f"  문장 {n}개 실행")

    path = find_csv(args.csv)
    rows_raw = read_csv(path)
    print(f"\n── CSV ──\n  {path}\n  {len(rows_raw)}행")

    warn: list[str] = []
    rows = [r for raw in rows_raw if (r := parse_row(raw, warn))]
    print(f"  파싱 성공 {len(rows)}행 / 건너뜀 {len(rows_raw) - len(rows)}행")
    for w in warn[:10]:
        print(f"  [--] {w}")
    if len(warn) > 10:
        print(f"  [--] … 경고 {len(warn) - 10}건 더")

    # 분야 분포 (눈으로 확인용)
    fields: dict[str, int] = {}
    for r in rows:
        fields[r["field"] or "(없음)"] = fields.get(r["field"] or "(없음)", 0) + 1
    top = sorted(fields.items(), key=lambda kv: -kv[1])[:8]
    print("  분야: " + ", ".join(f"{k} {v}" for k, v in top))

    # ── clip_spots 매핑 ──
    name_rows = {r["name"]: r["csv_seq"] for r in rows}
    spot_index = load_spot_index()
    mappings = []
    for idx, s in enumerate(spot_index):
        folder = s.get("spot_name", "")
        target, how = match_name(folder, name_rows)
        mappings.append({
            "clip_idx": idx,
            "csv_seq": name_rows.get(target) if target else None,
            "folder_name": folder[:150],
            "match_method": how,
            "image_path": first_image(folder),
            "caption_cnt": len(s.get("texts") or []),
            "_target": target,
        })
    matched = sum(1 for m in mappings if m["csv_seq"] is not None)
    print(f"\n── CLIP 이미지 매핑 ──\n  {matched}/{len(mappings)}곳 매칭")
    by_how: dict[str, int] = {}
    for m in mappings:
        by_how[m["match_method"]] = by_how.get(m["match_method"], 0) + 1
    print("  방식: " + ", ".join(f"{k} {v}" for k, v in sorted(by_how.items())))
    for m in mappings:
        if m["match_method"] in ("startswith", "manual", "none"):
            print(f"   {m['match_method']:>10}  {m['folder_name']}  ->  {m['_target']}")

    if args.dry_run:
        print("\n[dry-run] DB에 쓰지 않고 종료")
        return 0

    # ── 적재 ──
    try:
        db.require()
    except db.DbUnavailable as e:
        sys.exit(f"\n[!!] {e}\n     MySQL을 띄운 뒤 다시 실행하세요 "
                 f"(처음이면 --schema 를 같이 주세요).")

    print("\n── 적재 ──")
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.executemany(INSERT_SPOT, rows)
            print(f"  spots      {cur.rowcount}행 반영")

            # csv_seq → spots.id
            cur.execute("SELECT id, csv_seq FROM spots")
            id_by_seq = {r["csv_seq"]: r["id"] for r in cur.fetchall()}
            for m in mappings:
                m["spot_id"] = id_by_seq.get(m["csv_seq"])
                m.pop("csv_seq", None)
                m.pop("_target", None)
            if mappings:
                cur.executemany(INSERT_CLIP, mappings)
                print(f"  clip_spots {cur.rowcount}행 반영")

            cur.execute("SELECT COUNT(*) AS n FROM spots")
            print(f"\n  총 관광지 {cur.fetchone()['n']}곳")
            cur.execute("""SELECT COUNT(*) AS n FROM clip_spots
                            WHERE spot_id IS NOT NULL""")
            print(f"  이미지 보유 {cur.fetchone()['n']}곳")
    finally:
        conn.close()
    print("\n[ok] 완료")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
