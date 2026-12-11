"""
gateway.py
==========
제주 여행 사진 합성 — 통합 웹서버(게이트웨이).

두 개의 독립 API를 하나의 웹 UI로 묶고, 로그인과 기록을 MySQL에 남긴다.

    [브라우저]  ──►  gateway (8080)  ──┬──►  CLIP 추천 API   (8001)
                                       ├──►  MODNet 합성 API (8002)
                                       └──►  MySQL           (3306)

브라우저는 게이트웨이만 바라보므로 CORS·대용량 이미지 왕복이 없고,
배경 이미지는 서버끼리 직접 주고받는다.

MySQL이 안 떠 있으면 로그인·기록·랭킹만 503이 되고
추천과 합성은 그대로 동작한다 (db.py 참고).

엔드포인트
    GET  /                       웹 UI (web/index.html)
    GET  /api/status             CLIP·MODNet·MySQL 상태

    POST /api/auth/register      회원가입
    POST /api/auth/login         로그인 (세션 쿠키 발급)
    POST /api/auth/logout        로그아웃
    GET  /api/auth/me            현재 로그인 사용자

    POST /api/recommend          텍스트/사진 → 관광지 Top-K   (기록 남김)
    GET  /api/image/{idx}        관광지 대표 이미지
    POST /api/compose            내 사진 + 관광지 → 합성 JPEG (기록 남김)

    GET  /api/spot/{idx}         관광지 공공데이터 상세
    GET  /api/spots/search?q=    관광지 1,046곳 검색
    GET  /api/stats/top          제일 많이 뜬 관광지
    GET  /api/stats/summary      전체 카운터
    GET  /api/stats/recent       최근 검색어
    GET  /api/stats/me           내 기록

실행
    python gateway.py                 # http://127.0.0.1:8080
    CLIP_API / COMPOSE_API / PORT / MYSQL_* 환경변수로 주소 변경
"""

import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
from fastapi import (Body, Cookie, FastAPI, File, Form, HTTPException, Query,
                     Request, Response, UploadFile)
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import auth
import db
import stats

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"

CLIP_API = os.environ.get("CLIP_API", "http://127.0.0.1:8001").rstrip("/")
COMPOSE_API = os.environ.get("COMPOSE_API", "http://127.0.0.1:8002").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))

# 기본은 꺼둔다. 켜면 /api/status 가 내부 주소·오류 원문까지 돌려준다 — 개발용.
DEBUG_STATUS = os.environ.get("DEBUG_STATUS", "").lower() not in ("", "0", "false", "no")

# 사용자에게 보여 줄 문구. 내부 사정(어느 DB가 왜 죽었는지)은 로그에만 남긴다.
MSG_RECORDS_OFF = "기록 기능을 지금은 사용할 수 없습니다. 추천과 합성은 그대로 이용할 수 있습니다."
MSG_LOGIN_OFF = "지금은 로그인할 수 없습니다. 잠시 후 다시 시도해 주세요."
MSG_SIGNUP_OFF = "지금은 가입할 수 없습니다. 잠시 후 다시 시도해 주세요."

# 추천은 모델 최초 로드가 오래 걸리고, 합성은 매팅+보정이 오래 걸린다
TIMEOUT = httpx.Timeout(600.0, connect=5.0)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("gateway")

@asynccontextmanager
async def lifespan(_: FastAPI):
    log.info(f"CLIP 추천 API : {CLIP_API}")
    log.info(f"MODNet 합성 API: {COMPOSE_API}")
    ok, msg = await db.aping(force=True)
    log.info(f"MySQL          : {db.dsn()} — {'연결됨' if ok else '연결 안 됨'} ({msg})")
    if ok:
        n = await anyio.to_thread.run_sync(auth.purge_expired)
        if n:
            log.info(f"만료 세션·로그 {n}건 정리")
    else:
        log.warning("로그인·기록·랭킹은 비활성화됩니다. 추천과 합성은 정상 동작합니다.")
    yield


app = FastAPI(title="제주 여행 사진 합성", docs_url="/api/docs", lifespan=lifespan)


# ══════════════════════════════════════════════════════════════
# 공통
# ══════════════════════════════════════════════════════════════

def client_ip(request: Request) -> str | None:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()[:45]
    return request.client.host[:45] if request.client else None


async def current_user(token: str | None) -> dict | None:
    """세션 쿠키 → 사용자. DB가 없으면 그냥 비로그인으로 본다."""
    if not token:
        return None
    return await anyio.to_thread.run_sync(auth.user_for_token, token)


async def _run(fn, *a):
    """동기 DB 함수를 스레드풀에서. DbUnavailable 은 503으로 바꾼다."""
    try:
        return await anyio.to_thread.run_sync(fn, *a)
    except db.DbUnavailable as e:
        log.error(f"DB 질의 실패 ({getattr(fn, '__name__', fn)}): {e}")
        raise HTTPException(503, MSG_RECORDS_OFF)


# ══════════════════════════════════════════════════════════════
# 상태
# ══════════════════════════════════════════════════════════════

@app.get("/api/status")
async def status():
    """
    브라우저가 받는 건 '쓸 수 있나/없나' 뿐이다.
    내부 주소·DSN·드라이버 오류 원문은 서버 로그로만 가고,
    DEBUG_STATUS=1 일 때만 응답에 실린다.
    """
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
        clip: dict = {"up": False}
        comp: dict = {"up": False}
        clip_err = comp_err = None
        try:
            r = await client.get(f"{CLIP_API}/api/status")
            r.raise_for_status()
            body = r.json()
            clip.update(up=True,
                        device=body.get("device"),
                        spots=body.get("spots"))
        except Exception as e:                                   # noqa: BLE001
            clip_err = f"{type(e).__name__}: {e}"
        try:
            r = await client.get(f"{COMPOSE_API}/health")
            r.raise_for_status()
            comp["up"] = True
        except Exception as e:                                   # noqa: BLE001
            comp_err = f"{type(e).__name__}: {e}"

    db_ok, db_msg = await db.aping()

    if clip_err:
        log.warning(f"추천 API 응답 없음 ({CLIP_API}): {clip_err}")
    if comp_err:
        log.warning(f"합성 API 응답 없음 ({COMPOSE_API}): {comp_err}")

    out = {"clip": clip, "compose": comp,
           # 기록·로그인을 쓸 수 있는지만 알려 준다. 어떤 DB인지는 말하지 않는다.
           "records": {"enabled": db_ok}}
    if DEBUG_STATUS:
        out["debug"] = {
            "clip": {"url": CLIP_API, "error": clip_err},
            "compose": {"url": COMPOSE_API, "error": comp_err},
            "db": {"dsn": db.dsn(), "detail": db_msg},
        }
    return out


# ══════════════════════════════════════════════════════════════
# 로그인
# ══════════════════════════════════════════════════════════════

def _set_cookie(resp: Response, token: str) -> None:
    resp.set_cookie(
        auth.COOKIE_NAME, token,
        max_age=auth.SESSION_DAYS * 24 * 3600,
        httponly=True,          # JS에서 못 읽게
        samesite="lax",
        path="/",
        secure=False,           # 로컬 http 로 띄우므로 False. 배포 시 True
    )


@app.post("/api/auth/register")
async def api_register(payload: dict = Body(...)):
    try:
        user = await anyio.to_thread.run_sync(
            auth.register,
            (payload.get("username") or "").strip(),
            payload.get("password") or "",
            payload.get("display_name"),
            payload.get("email"))
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))
    except db.DbUnavailable as e:
        log.error(f"가입 처리 불가: {e}")
        raise HTTPException(503, MSG_SIGNUP_OFF)
    log.info(f"회원가입: {user['username']}")
    return {"ok": True, "user": user}


@app.post("/api/auth/login")
async def api_login(request: Request, payload: dict = Body(...)):
    ip = client_ip(request)
    ua = request.headers.get("user-agent", "")
    try:
        token, user = await anyio.to_thread.run_sync(
            auth.login,
            (payload.get("username") or "").strip(),
            payload.get("password") or "", ip, ua)
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))
    except db.DbUnavailable as e:
        log.error(f"로그인 처리 불가: {e}")
        raise HTTPException(503, MSG_LOGIN_OFF)
    out = JSONResponse({"ok": True, "user": user})
    _set_cookie(out, token)
    log.info(f"로그인: {user['username']} ({ip})")
    return out


@app.post("/api/auth/logout")
async def api_logout(jeju_session: str | None = Cookie(None)):
    await anyio.to_thread.run_sync(auth.logout, jeju_session)
    out = JSONResponse({"ok": True})
    out.delete_cookie(auth.COOKIE_NAME, path="/")
    return out


@app.get("/api/auth/me")
async def api_me(jeju_session: str | None = Cookie(None)):
    return {"user": await current_user(jeju_session)}


# ══════════════════════════════════════════════════════════════
# 1단계: 관광지 추천 (CLIP API 중계 + 기록)
# ══════════════════════════════════════════════════════════════

@app.post("/api/recommend")
async def recommend(
    request: Request,
    text: str = Form(""),
    top_k: int = Form(5),
    image: UploadFile | None = File(None),
    jeju_session: str | None = Cookie(None),
):
    user = await current_user(jeju_session)
    ip = client_ip(request)

    data = {"text": text, "top_k": str(top_k)}
    files = {}
    if image is not None:
        raw = await image.read()
        if raw:
            files["image"] = (image.filename or "query.jpg", raw,
                              image.content_type or "image/jpeg")
    if not text.strip() and not files:
        raise HTTPException(400, "풍경 설명이나 사진을 입력하세요.")

    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.post(f"{CLIP_API}/api/recommend",
                                  data=data, files=files or None)
        except httpx.HTTPError as e:
            await _log_recommend(user, text, bool(files), top_k, None,
                                 int((time.perf_counter() - t0) * 1000),
                                 False, str(e)[:255], ip, None)
            log.error(f"추천 API 연결 실패 ({CLIP_API}): {e}")
            raise HTTPException(503, "추천 서비스를 지금 이용할 수 없습니다. 잠시 후 다시 시도해 주세요.")
    took_ms = int((time.perf_counter() - t0) * 1000)

    if r.status_code != 200:
        detail = _detail(r, "추천 실패")
        await _log_recommend(user, text, bool(files), top_k, None,
                             took_ms, False, detail, ip, None)
        raise HTTPException(r.status_code, detail)

    body = r.json()
    log_id = await _log_recommend(user, text, bool(files), top_k, body,
                                  took_ms, True, None, ip, body.get("results"))
    # 모델·체크포인트·디바이스 같은 내부 정보는 기록에만 남기고 브라우저로는 보내지 않는다
    return JSONResponse({
        "results": [{"idx": r.get("idx"), "rank": r.get("rank"),
                     "spot_name": r.get("spot_name")}
                    for r in body.get("results", [])],
        "logged": log_id is not None,
    })


async def _log_recommend(user, text, has_image, top_k, body,
                         took_ms, ok, error, ip, results):
    return await anyio.to_thread.run_sync(
        lambda: stats.log_recommend(
            user_id=user["id"] if user else None,
            query_text=text, has_image=has_image, top_k=top_k,
            mode=(body or {}).get("mode"),
            device=(body or {}).get("device"),
            checkpoint=(body or {}).get("checkpoint"),
            took_ms=took_ms, ok=ok, error=error, ip=ip, results=results))


@app.get("/api/image/{idx}")
async def spot_image(idx: int):
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            r = await client.get(f"{CLIP_API}/api/image/{idx}")
        except httpx.HTTPError as e:
            log.error(f"추천 API 연결 실패 ({CLIP_API}): {e}")
            raise HTTPException(503, "이미지를 지금 불러올 수 없습니다.")
    if r.status_code != 200:
        raise HTTPException(r.status_code, "관광지 이미지를 가져오지 못했습니다.")
    return Response(content=r.content,
                    media_type=r.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "public, max-age=3600"})


# ══════════════════════════════════════════════════════════════
# 2단계: 내 사진 + 관광지 배경 → 합성 (MODNet API 중계 + 기록)
# ══════════════════════════════════════════════════════════════

EXT_BY_TYPE = {"image/jpeg": ".jpg", "image/jpg": ".jpg",
               "image/png": ".png", "image/webp": ".webp"}


@app.post("/api/compose")
async def compose(
    request: Request,
    person_image: UploadFile = File(..., description="내 사진"),
    spot_idx: int | None = Form(None, description="추천 결과의 관광지 번호"),
    bg_image: UploadFile | None = File(None, description="직접 올린 배경 (spot_idx 대신)"),
    quality: int = Form(92),
    jeju_session: str | None = Cookie(None),
):
    user = await current_user(jeju_session)
    ip = client_ip(request)

    person_bytes = await person_image.read()
    if not person_bytes:
        raise HTTPException(400, "내 사진이 비어 있습니다.")

    bg_source = "spot"
    # 배경: 추천 관광지 이미지를 서버끼리 직접 가져오거나, 직접 업로드한 것을 사용
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        if bg_image is not None and (raw := await bg_image.read()):
            bg_bytes = raw
            bg_name = bg_image.filename or "background.jpg"
            bg_type = bg_image.content_type or "image/jpeg"
            bg_source = "upload"
        elif spot_idx is not None:
            try:
                r = await client.get(f"{CLIP_API}/api/image/{spot_idx}")
            except httpx.HTTPError as e:
                raise HTTPException(503, f"추천 API에 연결할 수 없습니다: {e}")
            if r.status_code != 200:
                raise HTTPException(r.status_code, "관광지 배경 이미지를 가져오지 못했습니다.")
            bg_bytes = r.content
            bg_type = r.headers.get("content-type", "image/jpeg")
            bg_name = f"spot_{spot_idx}{EXT_BY_TYPE.get(bg_type, '.jpg')}"
        else:
            raise HTTPException(400, "spot_idx 또는 bg_image 중 하나는 있어야 합니다.")

        t0 = time.perf_counter()
        try:
            r = await client.post(
                f"{COMPOSE_API}/composite",
                params={"quality": quality},
                files={
                    "person_image": (person_image.filename or "person.jpg",
                                     person_bytes,
                                     person_image.content_type or "image/jpeg"),
                    "bg_image": (bg_name, bg_bytes, bg_type),
                },
            )
        except httpx.HTTPError as e:
            await _log_compose(user, spot_idx, bg_source, quality, None,
                               None, None, None, False, str(e)[:255], ip)
            log.error(f"합성 API 연결 실패 ({COMPOSE_API}): {e}")
            raise HTTPException(503, "합성 서비스를 지금 이용할 수 없습니다. 잠시 후 다시 시도해 주세요.")

    elapsed = time.perf_counter() - t0
    took_ms = int(elapsed * 1000)

    if r.status_code != 200:
        detail = _detail(r, "합성 실패")
        await _log_compose(user, spot_idx, bg_source, quality, took_ms,
                           None, None, None, False, detail, ip)
        raise HTTPException(r.status_code, detail)

    w = _int_or_none(r.headers.get("X-Result-Width"))
    h = _int_or_none(r.headers.get("X-Result-Height"))
    if w is None or h is None:
        w, h = _jpeg_size(r.content) or (w, h)

    await _log_compose(user, spot_idx, bg_source, quality, took_ms,
                       w, h, len(r.content), True, None, ip)

    log.info(f"/api/compose 완료 {elapsed:.2f}s "
             f"(spot_idx={spot_idx}, user={user['username'] if user else '-'})")
    return Response(
        content=r.content,
        media_type="image/jpeg",
        headers={
            "X-Processing-Time": f"{elapsed:.2f}s",
            "X-Result-Width": str(w or ""),
            "X-Result-Height": str(h or ""),
        },
    )


async def _log_compose(user, clip_idx, bg_source, quality, took_ms,
                       w, h, nbytes, ok, error, ip):
    return await anyio.to_thread.run_sync(
        lambda: stats.log_compose(
            user_id=user["id"] if user else None,
            clip_idx=clip_idx, bg_source=bg_source, quality=quality,
            took_ms=took_ms, result_w=w, result_h=h, result_bytes=nbytes,
            ok=ok, error=error, ip=ip))


# ══════════════════════════════════════════════════════════════
# 관광지 공공데이터 · 기록 집계
# ══════════════════════════════════════════════════════════════

@app.get("/api/places")
async def api_places():
    """
    사진이 있는 관광지 카드 정보. DB가 있으면 공공데이터 이름·분야·주소를,
    없으면 추천 API의 목록에서 폴더명만이라도 정리해서 준다 (화면이 깨지지 않게).
    """
    try:
        return {"places": await anyio.to_thread.run_sync(stats.places)}
    except Exception as e:                                        # noqa: BLE001
        log.warning(f"/api/places DB 조회 실패, 추천 API 목록으로 대체: {e}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
        try:
            r = await client.get(f"{CLIP_API}/api/spots")
            r.raise_for_status()
            rows = r.json()
        except Exception as e:                                    # noqa: BLE001
            log.error(f"/api/places 대체 경로도 실패 ({CLIP_API}): {e}")
            return {"places": []}
    return {"places": [{"idx": s["idx"],
                        "name": (s.get("spot_name") or "").split(" ")[0],
                        "field": None, "road_address": None,
                        "lot_address": None, "intro_head": None} for s in rows]}


@app.get("/api/spot/{idx}")
async def api_spot(idx: int):
    row = await _run(stats.spot_detail, idx)
    if not row:
        raise HTTPException(404, "그런 관광지 번호가 없습니다.")
    return row


@app.get("/api/spots/search")
async def api_spot_search(q: str = Query(""),
                          limit: int = Query(20, ge=1, le=50)):
    return {"query": q, "results": await _run(stats.search_spots, q, limit)}


@app.get("/api/stats/top")
async def api_stats_top(period: str = Query("all", pattern="^(today|7d|30d|all)$"),
                        limit: int = Query(10, ge=1, le=50)):
    return {"period": period, "results": await _run(stats.top_spots, period, limit)}


@app.get("/api/stats/summary")
async def api_stats_summary():
    return await _run(stats.summary)


@app.get("/api/stats/recent")
async def api_stats_recent(limit: int = Query(8, ge=1, le=30)):
    return {"results": await _run(stats.recent_queries, limit)}


@app.get("/api/stats/me")
async def api_stats_me(jeju_session: str | None = Cookie(None),
                       limit: int = Query(20, ge=1, le=100)):
    user = await current_user(jeju_session)
    if not user:
        raise HTTPException(401, "로그인이 필요합니다.")
    out = await _run(stats.my_history, user["id"], limit)
    out["user"] = user
    return out


# ══════════════════════════════════════════════════════════════

def _detail(r: httpx.Response, fallback: str) -> str:
    try:
        body = r.json()
        return body.get("detail") or body.get("reason") or fallback
    except Exception:                                            # noqa: BLE001
        return (r.text or fallback)[:300]


def _int_or_none(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """합성 API가 크기 헤더를 안 줄 때 JPEG SOF 마커에서 직접 읽는다."""
    i, n = 2, len(data)
    if data[:2] != b"\xff\xd8":
        return None
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        i += 2 + max(seg_len, 2)
    return None


# 정적 파일 — 라우트 등록 뒤에 마운트
app.mount("/", StaticFiles(directory=WEB, html=True), name="web")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=PORT)
