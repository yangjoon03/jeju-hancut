"""
stats.py
========
기록 적재와 집계 질의.

"제일 많이 뜬 관광지"는 `recommend_hits` 를 clip_idx 로 group by 한 것이다.
추천 1회에 top_k개가 들어가므로 노출 수(shown)와 1순위 수(top1)를 나눠서 센다.
합성까지 간 횟수(composed)는 실제로 사진을 만든 횟수라 가장 강한 선호 신호다.

적재 함수(log_*)는 실패해도 예외를 올리지 않는다. 기록이 안 남는 것보다
추천·합성이 막히는 게 더 나쁘기 때문. 집계 함수는 DbUnavailable 을 올린다.
"""

from __future__ import annotations

import logging

import db

log = logging.getLogger("stats")

PERIODS = {
    "today": "AND rh.created_at >= CURDATE()",
    "7d":    "AND rh.created_at >= (NOW() - INTERVAL 7 DAY)",
    "30d":   "AND rh.created_at >= (NOW() - INTERVAL 30 DAY)",
    "all":   "",
}


# ══════════════════════════════════════════════════════════════
# 적재
# ══════════════════════════════════════════════════════════════

def log_recommend(*, user_id: int | None, query_text: str, has_image: bool,
                  top_k: int, mode: str | None, device: str | None,
                  checkpoint: str | None, took_ms: int, ok: bool,
                  error: str | None, ip: str | None,
                  results: list[dict] | None) -> int | None:
    """추천 1건 + 노출된 관광지들을 남기고 recommend_logs.id 를 돌려준다."""
    try:
        conn = db.connect()
    except Exception as e:                                        # noqa: BLE001
        log.warning(f"추천 기록 생략: {e}")
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO recommend_logs
                     (user_id, query_text, has_image, top_k, mode, device,
                      checkpoint, took_ms, ok, error, ip)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (user_id, (query_text or "")[:500], 1 if has_image else 0,
                 max(0, min(255, top_k)), mode, device, checkpoint, took_ms,
                 1 if ok else 0, (error or None) and error[:255], ip))
            log_id = cur.lastrowid

            rows = []
            for r in results or []:
                idx = r.get("idx", r.get("spot_idx"))
                if idx is None:
                    continue
                rows.append((log_id, int(idx),
                             int(r.get("rank") or (len(rows) + 1)),
                             float(r.get("score") or 0.0)))
            if rows:
                # spot_id 는 clip_spots 에서 끌어온다 (JOIN 없이 랭킹을 돌리기 위해 비정규화).
                # FROM 없는 SELECT 라 매핑이 없는 clip_idx 도 spot_id NULL 로 한 행 들어간다.
                cur.executemany(
                    """INSERT INTO recommend_hits
                         (log_id, clip_idx, spot_id, rank_no, score)
                       SELECT %s, %s,
                              (SELECT spot_id FROM clip_spots WHERE clip_idx = %s),
                              %s, %s""",
                    [(lid, idx, idx, rank, score) for lid, idx, rank, score in rows])
            return log_id
    except Exception as e:                                        # noqa: BLE001
        log.warning(f"추천 기록 실패: {type(e).__name__}: {e}")
        return None
    finally:
        conn.close()


def log_compose(*, user_id: int | None, clip_idx: int | None, bg_source: str,
                quality: int | None, took_ms: int | None,
                result_w: int | None, result_h: int | None,
                result_bytes: int | None, ok: bool, error: str | None,
                ip: str | None) -> int | None:
    return db.try_write(
        """INSERT INTO compose_logs
             (user_id, clip_idx, spot_id, bg_source, quality, took_ms,
              result_w, result_h, result_bytes, ok, error, ip)
           SELECT %s, %s,
                  (SELECT spot_id FROM clip_spots WHERE clip_idx = %s),
                  %s, %s, %s, %s, %s, %s, %s, %s, %s""",
        (user_id, clip_idx, clip_idx, bg_source, quality, took_ms,
         _u16(result_w), _u16(result_h), result_bytes,
         1 if ok else 0, (error or None) and error[:255], ip))


def _u16(v: int | None) -> int | None:
    """SMALLINT UNSIGNED 범위를 넘는 해상도는 잘라 담는다."""
    if v is None:
        return None
    return max(0, min(65535, int(v)))


# ══════════════════════════════════════════════════════════════
# 집계
# ══════════════════════════════════════════════════════════════

def top_spots(period: str = "all", limit: int = 10) -> list[dict]:
    """제일 많이 뜬 관광지. 노출 수 → 1순위 수 → 합성 수 순으로 정렬."""
    where = PERIODS.get(period, "")
    limit = max(1, min(50, int(limit)))
    return db.query(f"""
        SELECT cs.clip_idx                              AS clip_idx,
               COALESCE(s.name, cs.folder_name)         AS name,
               cs.folder_name                           AS folder_name,
               s.field                                  AS field,
               s.road_address                           AS address,
               COUNT(rh.id)                             AS shown_cnt,
               SUM(CASE WHEN rh.rank_no = 1 THEN 1 ELSE 0 END) AS top1_cnt,
               ROUND(AVG(rh.score), 4)                  AS avg_score,
               MAX(rh.created_at)                       AS last_shown_at,
               (SELECT COUNT(*) FROM compose_logs cl
                 WHERE cl.clip_idx = cs.clip_idx AND cl.ok = 1) AS composed_cnt
          FROM clip_spots cs
          LEFT JOIN spots s ON s.id = cs.spot_id
          LEFT JOIN recommend_hits rh
                 ON rh.clip_idx = cs.clip_idx {where}
         GROUP BY cs.clip_idx, s.name, cs.folder_name, s.field, s.road_address
         HAVING shown_cnt > 0 OR composed_cnt > 0
         ORDER BY shown_cnt DESC, top1_cnt DESC, composed_cnt DESC, name ASC
         LIMIT {limit}
    """)


def summary() -> dict:
    """전체 카운터 한 줄."""
    row = db.one("""
        SELECT (SELECT COUNT(*) FROM spots)                        AS spot_cnt,
               (SELECT COUNT(*) FROM clip_spots WHERE spot_id IS NOT NULL)
                                                                   AS image_spot_cnt,
               (SELECT COUNT(*) FROM users)                        AS user_cnt,
               (SELECT COUNT(*) FROM recommend_logs)               AS recommend_cnt,
               (SELECT COUNT(*) FROM compose_logs WHERE ok = 1)    AS compose_cnt,
               (SELECT COUNT(*) FROM recommend_logs
                 WHERE created_at >= CURDATE())                    AS recommend_today
    """) or {}
    return {k: int(v or 0) for k, v in row.items()}


def recent_queries(limit: int = 8) -> list[dict]:
    """최근 검색어 (로그인 여부 무관, 아이디는 가린다)."""
    limit = max(1, min(30, int(limit)))
    return db.query(f"""
        SELECT rl.query_text AS query_text,
               rl.has_image  AS has_image,
               rl.created_at AS created_at,
               (SELECT COALESCE(s.name, cs.folder_name)
                  FROM recommend_hits rh
                  JOIN clip_spots cs ON cs.clip_idx = rh.clip_idx
                  LEFT JOIN spots s  ON s.id = cs.spot_id
                 WHERE rh.log_id = rl.id
                 ORDER BY rh.rank_no ASC LIMIT 1) AS top1_name
          FROM recommend_logs rl
         WHERE rl.ok = 1 AND rl.query_text IS NOT NULL AND rl.query_text <> ''
         ORDER BY rl.id DESC
         LIMIT {limit}
    """)


def my_history(user_id: int, limit: int = 20) -> dict:
    """내 추천·합성 기록."""
    limit = max(1, min(100, int(limit)))
    recs = db.query(f"""
        SELECT rl.id, rl.query_text, rl.has_image, rl.top_k, rl.took_ms,
               rl.created_at,
               (SELECT GROUP_CONCAT(COALESCE(s.name, cs.folder_name)
                        ORDER BY rh.rank_no SEPARATOR ', ')
                  FROM recommend_hits rh
                  JOIN clip_spots cs ON cs.clip_idx = rh.clip_idx
                  LEFT JOIN spots s  ON s.id = cs.spot_id
                 WHERE rh.log_id = rl.id) AS spots
          FROM recommend_logs rl
         WHERE rl.user_id = %s AND rl.ok = 1
         ORDER BY rl.id DESC LIMIT {limit}
    """, (user_id,))
    comps = db.query(f"""
        SELECT cl.id, cl.clip_idx, cl.took_ms, cl.result_w, cl.result_h,
               cl.created_at, COALESCE(s.name, cs.folder_name) AS name
          FROM compose_logs cl
          LEFT JOIN clip_spots cs ON cs.clip_idx = cl.clip_idx
          LEFT JOIN spots s      ON s.id = cl.spot_id
         WHERE cl.user_id = %s AND cl.ok = 1
         ORDER BY cl.id DESC LIMIT {limit}
    """, (user_id,))
    fav = db.query("""
        SELECT COALESCE(s.name, cs.folder_name) AS name, COUNT(*) AS cnt
          FROM compose_logs cl
          LEFT JOIN clip_spots cs ON cs.clip_idx = cl.clip_idx
          LEFT JOIN spots s      ON s.id = cl.spot_id
         WHERE cl.user_id = %s AND cl.ok = 1
         -- 'GROUP BY name' 이라 쓰면 MySQL은 별칭이 아니라 s.name 컬럼으로 해석해
         -- ONLY_FULL_GROUP_BY(1055)에 걸린다. 식을 그대로 써야 한다.
         GROUP BY COALESCE(s.name, cs.folder_name)
         ORDER BY cnt DESC LIMIT 3
    """, (user_id,))
    return {"recommends": recs, "composes": comps, "favorites": fav}


def places() -> list[dict]:
    """
    사진이 있는 39곳의 카드용 정보. 화면에서는 폴더명('금오름 오름·분화구') 대신
    공공데이터 이름('금오름')과 분야·주소를 쓴다. 페이지를 열 때 한 번만 부른다.
    """
    return db.query("""
        SELECT cs.clip_idx                       AS idx,
               COALESCE(s.name, cs.folder_name)  AS name,
               s.field                           AS field,
               s.road_address                    AS road_address,
               s.lot_address                     AS lot_address,
               LEFT(s.intro, 160)                AS intro_head
          FROM clip_spots cs
          LEFT JOIN spots s ON s.id = cs.spot_id
         ORDER BY cs.clip_idx
    """)


def spot_detail(clip_idx: int) -> dict | None:
    """추천 카드에 붙일 공공데이터 정보 (주소·좌표·소개·주차·전화)."""
    return db.one("""
        SELECT cs.clip_idx, cs.folder_name,
               s.id AS spot_id, s.name, s.field, s.road_address, s.lot_address,
               s.lat, s.lon, s.area_m2, s.capacity, s.parking_slots,
               s.public_facility, s.lodging_info, s.intro,
               s.manager_tel, s.manager_name,
               (SELECT COUNT(*) FROM recommend_hits rh
                 WHERE rh.clip_idx = cs.clip_idx)              AS shown_cnt,
               (SELECT COUNT(*) FROM compose_logs cl
                 WHERE cl.clip_idx = cs.clip_idx AND cl.ok = 1) AS composed_cnt
          FROM clip_spots cs
          LEFT JOIN spots s ON s.id = cs.spot_id
         WHERE cs.clip_idx = %s
    """, (clip_idx,))


def search_spots(keyword: str, limit: int = 20) -> list[dict]:
    """공공데이터 1,046곳 이름·소개문 검색 (이미지 없는 곳도 나온다)."""
    kw = (keyword or "").strip()
    if not kw:
        return []
    limit = max(1, min(50, int(limit)))
    like = f"%{kw}%"
    return db.query(f"""
        SELECT s.id, s.name, s.field, s.road_address, s.lat, s.lon,
               LEFT(s.intro, 120) AS intro_head,
               cs.clip_idx
          FROM spots s
          LEFT JOIN clip_spots cs ON cs.spot_id = s.id
         WHERE s.name LIKE %s OR s.intro LIKE %s
         ORDER BY (s.name = %s) DESC,
                  (s.name LIKE %s) DESC,
                  cs.clip_idx IS NULL ASC,
                  CHAR_LENGTH(s.name) ASC
         LIMIT {limit}
    """, (like, like, kw, f"{kw}%"))
