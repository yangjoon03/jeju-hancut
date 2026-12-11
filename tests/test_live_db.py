"""
test_live_db.py
===============
실제 MySQL + 게이트웨이(8080)를 상대로 로그인·기록·랭킹 흐름 전체를 확인한다.

    docker compose up -d
    python gateway.py               # 별도 창
    python tests/test_live_db.py

테스트 계정은 매번 새로 만들고 끝나면 지운다(그 계정이 남긴 기록도 같이).
"""

from __future__ import annotations

import secrets
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db  # noqa: E402  (.env 로딩 겸 정리용)

BASE = "http://127.0.0.1:8080"
import os  # noqa: E402
# 합성 검사에 쓸 인물 사진. 저장소에는 사진을 넣지 않으므로 환경변수로 받는다.
_person = os.environ.get("TEST_PERSON_IMAGE")
PERSON = Path(_person) if _person else None

results: list[tuple[bool, str]] = []


def check(cond: bool, label: str, extra: str = "") -> bool:
    results.append((bool(cond), label))
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}" + (f"  — {extra}" if extra else ""))
    return bool(cond)


def main() -> int:
    uname = "t_" + secrets.token_hex(4)
    pw = "Jeju!" + secrets.token_hex(6)
    c = httpx.Client(base_url=BASE, timeout=600.0)
    anon = httpx.Client(base_url=BASE, timeout=600.0)

    print("── 상태 ──")
    s = c.get("/api/status").json()
    check(s.get("records", {}).get("enabled") is True, "기록 기능 활성")
    check("debug" not in s and "dsn" not in str(s), "상태 응답에 내부 정보 없음")

    print("\n── 회원가입 ──")
    r = c.post("/api/auth/register", json={"username": uname, "password": pw,
                                           "display_name": "테스터"})
    check(r.status_code == 200, "가입 성공", r.text[:80])
    r = c.post("/api/auth/register", json={"username": uname, "password": pw})
    check(r.status_code == 409, "같은 아이디 재가입 거부(409)", r.json().get("detail", ""))
    r = c.post("/api/auth/register", json={"username": "ab", "password": pw})
    check(r.status_code == 400, "짧은 아이디 거부(400)")
    r = c.post("/api/auth/register", json={"username": uname + "x", "password": "short"})
    check(r.status_code == 400, "짧은 비밀번호 거부(400)")

    print("\n── 로그인 ──")
    r = c.post("/api/auth/login", json={"username": uname, "password": "wrong-pass"})
    check(r.status_code == 401, "틀린 비밀번호 401")
    r = c.post("/api/auth/login", json={"username": "no_such_" + uname, "password": pw})
    check(r.status_code == 401 and r.json()["detail"] == "아이디 또는 비밀번호가 맞지 않습니다.",
          "없는 아이디도 같은 문구(계정 존재 여부 숨김)")
    r = c.post("/api/auth/login", json={"username": uname, "password": pw})
    check(r.status_code == 200, "로그인 성공")
    cookie = r.cookies.get("jeju_session")
    sc = r.headers.get("set-cookie", "").lower()
    check(bool(cookie), "세션 쿠키 발급")
    check("httponly" in sc and "samesite=lax" in sc, "쿠키 HttpOnly·SameSite=Lax")
    me = c.get("/api/auth/me").json().get("user")
    check(me and me["username"] == uname, "/api/auth/me 로 본인 확인")

    # DB에는 원본 토큰이 아니라 sha256 만 있어야 한다
    row = db.one("SELECT COUNT(*) n FROM user_sessions WHERE token_hash = %s", (cookie,))
    check(row["n"] == 0, "DB에 원본 토큰 저장 안 됨")
    row = db.one("SELECT password_hash FROM users WHERE username = %s", (uname,))
    check(row["password_hash"].startswith("scrypt$") and pw not in row["password_hash"],
          "비밀번호는 scrypt 해시로만 저장")

    print("\n── 추천 기록 ──")
    before = db.one("SELECT COUNT(*) n FROM recommend_hits")["n"]
    t = time.perf_counter()
    r = c.post("/api/recommend", data={"text": "억새가 물결치는 완만한 오름", "top_k": "5"})
    check(r.status_code == 200, "추천 200", f"{time.perf_counter() - t:.1f}s")
    body = r.json()
    check(body.get("logged") is True, "추천 기록됨")
    after = db.one("SELECT COUNT(*) n FROM recommend_hits")["n"]
    check(after - before == 5, "recommend_hits 5행 추가", f"{after - before}행")
    log = db.one("""SELECT rl.user_id, rl.query_text, rl.device, u.username
                      FROM recommend_logs rl JOIN users u ON u.id = rl.user_id
                     ORDER BY rl.id DESC LIMIT 1""")
    check(log and log["username"] == uname and log["query_text"].startswith("억새"),
          "로그인 사용자·한글 질의 그대로 저장", f"{log and log['query_text']}")
    hit = db.one("""SELECT COUNT(*) n FROM recommend_hits
                     WHERE log_id = (SELECT MAX(id) FROM recommend_logs) AND spot_id IS NOT NULL""")
    check(hit["n"] == 5, "노출 관광지 5곳 모두 spots 와 연결")

    # 비로그인 추천도 기록은 남되 user_id 는 NULL
    r = anon.post("/api/recommend", data={"text": "흰 모래 해변과 얕은 바다", "top_k": "3"})
    check(r.status_code == 200, "비로그인 추천 200")
    row = db.one("SELECT id, user_id FROM recommend_logs ORDER BY id DESC LIMIT 1")
    check(row["user_id"] is None, "비로그인 기록은 user_id NULL")
    anon_log_id = row["id"]

    print("\n── 합성 기록 ──")
    first = body["results"][0]
    if PERSON is None or not PERSON.exists():
        print("  [skip] TEST_PERSON_IMAGE 가 없어 합성 검사를 건너뜀")
    else:
        _check_compose(c, first)

    _rest(c, anon, first, uname, pw, cookie, anon_log_id)
    return _finish()


def _check_compose(c, first):
    with PERSON.open("rb") as f:
        t = time.perf_counter()
        r = c.post("/api/compose", data={"spot_idx": str(first["idx"])},
                   files={"person_image": ("me.jpg", f.read(), "image/jpeg")})
    check(r.status_code == 200 and r.headers["content-type"] == "image/jpeg",
          "합성 200 JPEG", f"{time.perf_counter() - t:.1f}s, {len(r.content):,} bytes")
    row = db.one("""SELECT cl.ok, cl.result_w, cl.result_h, cl.result_bytes, s.name
                      FROM compose_logs cl LEFT JOIN spots s ON s.id = cl.spot_id
                     ORDER BY cl.id DESC LIMIT 1""")
    check(row and row["ok"] == 1 and row["result_w"] and row["name"],
          "compose_logs 기록·관광지 연결",
          f"{row and row['name']} {row and row['result_w']}x{row and row['result_h']}")


def _rest(c, anon, first, uname, pw, cookie, anon_log_id):
    print("\n── 랭킹·통계 ──")
    top = c.get("/api/stats/top", params={"period": "today"}).json()["results"]
    check(len(top) >= 1, "오늘 랭킹 조회", f"1위 {top[0]['name'] if top else '-'}")
    names = [t["name"] for t in top]
    check(first["spot_name"] in names or any(first["spot_name"].startswith(n) for n in names),
          "방금 추천된 1순위가 랭킹에 반영")
    summ = c.get("/api/stats/summary").json()
    check(summ["spot_cnt"] == 1046 and summ["image_spot_cnt"] == 39, "요약: 1,046곳 / 이미지 39곳")
    mine = c.get("/api/stats/me").json()
    want_comp = 1 if (PERSON is not None and PERSON.exists()) else 0
    check(len(mine["recommends"]) == 1 and len(mine["composes"]) == want_comp,
          f"내 기록: 추천 1·합성 {want_comp} (비로그인 기록은 안 섞임)")
    sp = c.get(f"/api/spot/{first['idx']}").json()
    check(sp.get("name") and sp.get("road_address"), "관광지 상세(공공데이터)", sp.get("name", ""))
    srch = c.get("/api/spots/search", params={"q": "폭포"}).json()["results"]
    check(len(srch) >= 5, "공공데이터 검색 '폭포'", f"{len(srch)}건")
    r = anon.get("/api/stats/me")
    check(r.status_code == 401, "비로그인은 내 기록 401")

    print("\n── 로그아웃 ──")
    r = c.post("/api/auth/logout")
    check(r.status_code == 200, "로그아웃 200")
    check(c.get("/api/auth/me").json()["user"] is None, "로그아웃 후 세션 무효")
    # 쿠키를 훔쳐 다시 써도 안 돼야 한다
    replay = httpx.Client(base_url=BASE, cookies={"jeju_session": cookie})
    check(replay.get("/api/auth/me").json()["user"] is None, "폐기된 토큰 재사용 불가")

    print("\n── 연속 실패 차단 ──")
    for _ in range(10):
        anon.post("/api/auth/login", json={"username": uname, "password": "nope-nope"})
    r = anon.post("/api/auth/login", json={"username": uname, "password": pw})
    check(r.status_code == 429, "10회 실패 후 맞는 비밀번호도 429", r.json().get("detail", ""))

    # ── 정리 ──
    uid = db.one("SELECT id FROM users WHERE username = %s", (uname,))["id"]
    db.execute("DELETE FROM recommend_logs WHERE user_id = %s", (uid,))
    db.execute("DELETE FROM compose_logs WHERE user_id = %s", (uid,))
    db.execute("DELETE FROM login_attempts WHERE username = %s OR username = %s",
               (uname, "no_such_" + uname))
    db.execute("DELETE FROM users WHERE id = %s", (uid,))
    db.execute("DELETE FROM recommend_logs WHERE id = %s", (anon_log_id,))
    print(f"\n  (테스트 계정 {uname} 과 그 기록 삭제)")


def _finish() -> int:
    ok = sum(1 for p, _ in results if p)
    print(f"\n{'[ok]' if ok == len(results) else '[!!]'} {ok}/{len(results)} 통과")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
