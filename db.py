"""
db.py
=====
MySQL 접속 계층 (PyMySQL).

이 프로젝트의 DB는 MySQL 8 전용이다. 접속 정보는 환경변수로만 받는다.

    MYSQL_HOST      기본 127.0.0.1
    MYSQL_PORT      기본 3306
    MYSQL_USER      기본 jeju_app
    MYSQL_PASSWORD  기본 '' (빈 문자열)
    MYSQL_DB        기본 jeju_travel

설계 의도 두 가지.

1. **DB가 없어도 추천·합성은 돌아간다.**
   MySQL이 안 떠 있으면 로그인·기록·랭킹만 막히고(503),
   CLIP 추천과 MODNet 합성은 그대로 동작한다.
   그래서 모든 쓰기는 `try_write()` 로 감싸 실패를 삼키고,
   읽기는 `DbUnavailable` 을 올려 호출부가 503으로 바꾸게 한다.

2. **PyMySQL은 동기 드라이버다.**
   async 라우트에서 그냥 부르면 이벤트 루프가 멈추므로
   `aquery / aone / aexecute` 로 스레드풀에 넘겨 쓴다.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Sequence

import pymysql
from pymysql.cursors import DictCursor

log = logging.getLogger("db")

ROOT = Path(__file__).resolve().parent
SCHEMA_SQL = ROOT / "schema.sql"


def _load_dotenv(path: Path) -> None:
    """
    같은 폴더의 .env 를 읽어 환경변수로 넣는다 (이미 있는 값은 덮지 않음).
    docker compose 와 같은 파일을 공유하려는 것이라 python-dotenv 없이 최소한만 파싱한다.
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


_load_dotenv(ROOT / ".env")

CONFIG = {
    "host": os.environ.get("MYSQL_HOST", "127.0.0.1"),
    "port": int(os.environ.get("MYSQL_PORT", "3306")),
    "user": os.environ.get("MYSQL_USER", "jeju_app"),
    "password": os.environ.get("MYSQL_PASSWORD", ""),
    "database": os.environ.get("MYSQL_DB", "jeju_travel"),
    "charset": "utf8mb4",
}
# 접속이 안 될 때 매 요청마다 3초씩 기다리면 UI가 멈춘다
CONNECT_TIMEOUT = float(os.environ.get("MYSQL_CONNECT_TIMEOUT", "3"))
# ping 결과를 이 시간만큼 재사용한다 (죽은 DB를 매번 두드리지 않도록)
PING_TTL = 10.0


class DbUnavailable(RuntimeError):
    """MySQL에 연결할 수 없을 때."""


_ping_lock = threading.Lock()
_ping_cache: tuple[float, bool, str] = (0.0, False, "아직 확인 안 함")


def dsn() -> str:
    """비밀번호를 뺀 접속 문자열 (로그·상태표시용)."""
    return (f"mysql://{CONFIG['user']}@{CONFIG['host']}:{CONFIG['port']}"
            f"/{CONFIG['database']}")


def connect(*, database: str | None = ...) -> pymysql.connections.Connection:
    """새 커넥션. database=None 이면 DB를 지정하지 않고 접속(=DB 생성 전 단계)."""
    kw = dict(CONFIG)
    if database is not ...:
        if database is None:
            kw.pop("database")
        else:
            kw["database"] = database
    try:
        return pymysql.connect(
            **kw,
            cursorclass=DictCursor,
            autocommit=True,
            connect_timeout=CONNECT_TIMEOUT,
            init_command="SET SESSION time_zone = '+09:00'",
        )
    except pymysql.MySQLError as e:
        raise DbUnavailable(f"{dsn()} 접속 실패: {e}") from e


@contextmanager
def cursor(*, database: str | None = ...):
    conn = connect(database=database)
    try:
        with conn.cursor() as cur:
            yield cur
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════
# 동기 질의
# ══════════════════════════════════════════════════════════════

def query(sql: str, args: Sequence[Any] | None = None) -> list[dict]:
    with cursor() as cur:
        cur.execute(sql, args)
        return list(cur.fetchall())


def one(sql: str, args: Sequence[Any] | None = None) -> dict | None:
    with cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


def execute(sql: str, args: Sequence[Any] | None = None) -> int:
    """INSERT면 lastrowid, 그 밖에는 영향받은 행 수."""
    with cursor() as cur:
        cur.execute(sql, args)
        return cur.lastrowid or cur.rowcount


def executemany(sql: str, rows: Iterable[Sequence[Any]]) -> int:
    with cursor() as cur:
        return cur.executemany(sql, list(rows))


def try_write(sql: str, args: Sequence[Any] | None = None) -> int | None:
    """로그성 쓰기. DB가 없으면 조용히 포기한다 (본 기능을 막지 않기 위해)."""
    try:
        return execute(sql, args)
    except Exception as e:                                        # noqa: BLE001
        log.warning(f"DB 쓰기 생략: {type(e).__name__}: {e}")
        return None


# ══════════════════════════════════════════════════════════════
# 비동기 래퍼 — FastAPI 라우트에서 쓴다
# ══════════════════════════════════════════════════════════════

async def _to_thread(fn, *a):
    import anyio
    return await anyio.to_thread.run_sync(fn, *a)


async def aquery(sql: str, args: Sequence[Any] | None = None) -> list[dict]:
    return await _to_thread(query, sql, args)


async def aone(sql: str, args: Sequence[Any] | None = None) -> dict | None:
    return await _to_thread(one, sql, args)


async def aexecute(sql: str, args: Sequence[Any] | None = None) -> int:
    return await _to_thread(execute, sql, args)


async def atry_write(sql: str, args: Sequence[Any] | None = None) -> int | None:
    return await _to_thread(try_write, sql, args)


# ══════════════════════════════════════════════════════════════
# 상태 확인
# ══════════════════════════════════════════════════════════════

def ping(force: bool = False) -> tuple[bool, str]:
    """(연결됨, 메시지). PING_TTL 동안 결과를 재사용한다."""
    global _ping_cache
    now = time.monotonic()
    with _ping_lock:
        ts, ok, msg = _ping_cache
        if not force and now - ts < PING_TTL:
            return ok, msg
    try:
        with cursor() as cur:
            cur.execute("SELECT VERSION() AS v")
            ver = (cur.fetchone() or {}).get("v", "?")
            cur.execute("SELECT COUNT(*) AS n FROM spots")
            spots = (cur.fetchone() or {}).get("n", 0)
        ok, msg = True, f"MySQL {ver} · 관광지 {spots}곳"
    except Exception as e:                                        # noqa: BLE001
        ok, msg = False, f"{type(e).__name__}: {e}"
    with _ping_lock:
        _ping_cache = (now, ok, msg)
    return ok, msg


async def aping(force: bool = False) -> tuple[bool, str]:
    return await _to_thread(ping, force)


def require() -> None:
    ok, msg = ping()
    if not ok:
        raise DbUnavailable(msg)


# ══════════════════════════════════════════════════════════════
# 스키마 적용
# ══════════════════════════════════════════════════════════════

def split_statements(sql_text: str) -> list[str]:
    """
    schema.sql 을 문장 단위로 쪼갠다.
    문자열 리터럴·주석 안의 세미콜론에 걸리지 않도록 상태를 보며 훑는다.
    """
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql_text)
    quote = None            # 현재 열려 있는 인용부호
    while i < n:
        c = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ""
        if quote:
            buf.append(c)
            if c == "\\" and nxt:                 # 이스케이프
                buf.append(nxt)
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "'\"`":
            quote = c
            buf.append(c)
            i += 1
            continue
        if c == "-" and nxt == "-":                # -- 줄 주석
            j = sql_text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if c == "/" and nxt == "*":                # /* */ 블록 주석
            j = sql_text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def apply_schema(path: Path | None = None, verbose: bool = True) -> int:
    """
    schema.sql 실행. CREATE DATABASE 가 들어 있으므로 DB 미지정으로 접속한다.
    이미 있는 객체는 IF NOT EXISTS / OR REPLACE 로 넘어간다.
    """
    path = path or SCHEMA_SQL
    stmts = split_statements(path.read_text(encoding="utf-8"))
    conn = connect(database=None)
    done = 0
    try:
        with conn.cursor() as cur:
            for s in stmts:
                head = " ".join(s.split())[:70]
                try:
                    cur.execute(s)
                    done += 1
                    if verbose:
                        print(f"  [ok] {head}")
                except pymysql.MySQLError as e:
                    print(f"  [!!] {head}\n       {e}")
                    raise
        # ngram 전문 인덱스는 중복 생성 시 오류라 따로, 있으면 건너뛴다
        with conn.cursor() as cur:
            cur.execute("USE `%s`" % CONFIG["database"].replace("`", ""))
            cur.execute("""SELECT COUNT(*) AS n FROM information_schema.statistics
                            WHERE table_schema = %s AND table_name = 'spots'
                              AND index_name = 'ft_spots_text'""",
                        (CONFIG["database"],))
            if not (cur.fetchone() or {}).get("n"):
                try:
                    cur.execute("ALTER TABLE spots "
                                "ADD FULLTEXT KEY ft_spots_text (name, intro) "
                                "WITH PARSER ngram")
                    done += 1
                    if verbose:
                        print("  [ok] ALTER TABLE spots ADD FULLTEXT ft_spots_text (ngram)")
                except pymysql.MySQLError as e:
                    print(f"  [--] ngram 전문 인덱스 건너뜀: {e}")
    finally:
        conn.close()
    return done


if __name__ == "__main__":
    print(f"접속 대상: {dsn()}")
    ok, msg = ping(force=True)
    print(("[ok] " if ok else "[!!] ") + msg)
