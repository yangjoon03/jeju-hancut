"""
auth.py
=======
회원가입 · 로그인 · 세션.

비밀번호는 표준 라이브러리 `hashlib.scrypt` 로 해시한다(bcrypt/argon2 설치 불필요).
저장 형식은 파라미터를 같이 담는다 — 나중에 비용을 올려도 기존 계정이 안 깨진다.

    scrypt$<n>$<r>$<p>$<base64 salt>$<base64 dk>

세션은 쿠키에 원본 토큰을 주고 DB에는 sha256만 저장한다.
DB 내용만으로는 쿠키를 만들 수 없게 하기 위한 것.

여기 함수들은 전부 동기다. FastAPI 라우트에서는 스레드풀로 넘겨 쓴다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

import db

COOKIE_NAME = "jeju_session"
SESSION_DAYS = 14

# scrypt 파라미터 — n=2^15, r=8, p=1 (로그인 1회당 수십 ms)
SCRYPT_N = 1 << 15
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
DK_BYTES = 32
MAXMEM = 128 * SCRYPT_R * SCRYPT_N * 2          # scrypt 기본 maxmem(32MB)보다 커야 함

USERNAME_RE = re.compile(r"^[A-Za-z0-9가-힣_.-]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
PASSWORD_MIN = 8

# 같은 아이디로 10분 안에 이 횟수 이상 실패하면 잠시 막는다
FAIL_WINDOW_MIN = 10
FAIL_LIMIT = 10

KST = timezone(timedelta(hours=9))


class AuthError(Exception):
    """사용자에게 그대로 보여줄 인증 오류."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ══════════════════════════════════════════════════════════════
# 비밀번호
# ══════════════════════════════════════════════════════════════

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                        dklen=DK_BYTES, maxmem=MAXMEM)
    b64 = lambda b: base64.b64encode(b).decode("ascii")           # noqa: E731
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        want = base64.b64decode(dk_b64)
        got = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                             n=int(n), r=int(r), p=int(p),
                             dklen=len(want), maxmem=MAXMEM)
    except Exception:                                             # noqa: BLE001
        return False
    return hmac.compare_digest(got, want)


# ══════════════════════════════════════════════════════════════
# 입력 검증
# ══════════════════════════════════════════════════════════════

def _check_signup(username: str, password: str, email: str | None) -> None:
    if not USERNAME_RE.match(username or ""):
        raise AuthError("아이디는 3~32자의 한글·영문·숫자·_.- 만 쓸 수 있습니다.")
    if len(password or "") < PASSWORD_MIN:
        raise AuthError(f"비밀번호는 {PASSWORD_MIN}자 이상이어야 합니다.")
    if password.lower() in {"password", "12345678", "qwerty123"} or password == username:
        raise AuthError("너무 쉬운 비밀번호입니다.")
    if email and not EMAIL_RE.match(email):
        raise AuthError("이메일 형식이 올바르지 않습니다.")


# ══════════════════════════════════════════════════════════════
# 회원가입 / 로그인 / 로그아웃
# ══════════════════════════════════════════════════════════════

def register(username: str, password: str,
             display_name: str | None = None,
             email: str | None = None) -> dict:
    username = (username or "").strip()
    display_name = (display_name or "").strip() or username
    email = (email or "").strip() or None
    _check_signup(username, password, email)

    db.require()
    if db.one("SELECT id FROM users WHERE username = %s", (username,)):
        raise AuthError("이미 쓰고 있는 아이디입니다.", 409)
    if email and db.one("SELECT id FROM users WHERE email = %s", (email,)):
        raise AuthError("이미 등록된 이메일입니다.", 409)

    uid = db.execute(
        """INSERT INTO users (username, email, display_name, password_hash)
           VALUES (%s, %s, %s, %s)""",
        (username, email, display_name, hash_password(password)))
    return {"id": uid, "username": username,
            "display_name": display_name, "email": email}


def _recent_failures(username: str) -> int:
    row = db.one(
        """SELECT COUNT(*) AS n FROM login_attempts
            WHERE username = %s AND ok = 0
              AND created_at > (NOW() - INTERVAL %s MINUTE)""",
        (username, FAIL_WINDOW_MIN))
    return int((row or {}).get("n", 0))


def _record_attempt(username: str, ok: bool, reason: str | None, ip: str | None) -> None:
    db.try_write(
        """INSERT INTO login_attempts (username, ok, reason, ip)
           VALUES (%s, %s, %s, %s)""",
        (username[:32], 1 if ok else 0, reason, ip))


def login(username: str, password: str,
          ip: str | None = None, user_agent: str | None = None) -> tuple[str, dict]:
    """성공하면 (쿠키에 넣을 토큰, 사용자) 반환."""
    username = (username or "").strip()
    if not username or not password:
        raise AuthError("아이디와 비밀번호를 입력하세요.")

    db.require()
    if _recent_failures(username) >= FAIL_LIMIT:
        _record_attempt(username, False, "locked", ip)
        raise AuthError(
            f"로그인 실패가 많습니다. {FAIL_WINDOW_MIN}분 뒤에 다시 시도하세요.", 429)

    user = db.one(
        """SELECT id, username, display_name, email, password_hash, is_active
             FROM users WHERE username = %s""", (username,))
    if not user or not verify_password(password, user["password_hash"]):
        _record_attempt(username, False, "bad_credentials", ip)
        # 아이디 존재 여부를 알려주지 않는다
        raise AuthError("아이디 또는 비밀번호가 맞지 않습니다.", 401)
    if not user["is_active"]:
        _record_attempt(username, False, "inactive", ip)
        raise AuthError("사용이 중지된 계정입니다.", 403)

    token = secrets.token_urlsafe(32)
    db.execute(
        """INSERT INTO user_sessions (token_hash, user_id, expires_at, ip, user_agent)
           VALUES (%s, %s, (NOW() + INTERVAL %s DAY), %s, %s)""",
        (_token_hash(token), user["id"], SESSION_DAYS, ip,
         (user_agent or "")[:255] or None))
    db.try_write(
        """UPDATE users SET last_login_at = NOW(), login_count = login_count + 1
            WHERE id = %s""", (user["id"],))
    _record_attempt(username, True, None, ip)

    return token, {"id": user["id"], "username": user["username"],
                   "display_name": user["display_name"], "email": user["email"]}


def logout(token: str | None) -> bool:
    if not token:
        return False
    n = db.try_write(
        """UPDATE user_sessions SET revoked_at = NOW()
            WHERE token_hash = %s AND revoked_at IS NULL""",
        (_token_hash(token),))
    return bool(n)


def user_for_token(token: str | None) -> dict | None:
    """세션 쿠키 → 사용자. 만료·로그아웃·DB 부재면 None."""
    if not token:
        return None
    try:
        row = db.one(
            """SELECT u.id, u.username, u.display_name, u.email,
                      s.expires_at, s.created_at
                 FROM user_sessions s
                 JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = %s
                  AND s.revoked_at IS NULL
                  AND s.expires_at > NOW()
                  AND u.is_active = 1""",
            (_token_hash(token),))
    except Exception:                                             # noqa: BLE001
        return None
    if not row:
        return None
    db.try_write("UPDATE user_sessions SET last_seen_at = NOW() WHERE token_hash = %s",
                 (_token_hash(token),))
    return {"id": row["id"], "username": row["username"],
            "display_name": row["display_name"], "email": row["email"],
            "session_expires_at": _iso(row["expires_at"])}


def purge_expired() -> int:
    """만료 세션·오래된 로그인 시도 정리. 서버 시작 때 한 번 부른다."""
    n = 0
    for sql in ("DELETE FROM user_sessions WHERE expires_at < NOW() - INTERVAL 7 DAY",
                "DELETE FROM login_attempts WHERE created_at < NOW() - INTERVAL 30 DAY"):
        n += db.try_write(sql) or 0
    return n


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(sep=" ", timespec="seconds") if dt else None
