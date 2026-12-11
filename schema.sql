-- =============================================================
--  제주 여행 사진 합성 — MySQL 스키마
-- =============================================================
--  적용:  mysql -u root -p < schema.sql
--  또는:  python import_csv.py --schema   (이 파일을 읽어 실행)
--
--  MySQL 8.0 기준. 한글 관광지명·소개문을 담으므로 utf8mb4 고정.
--  ※ MySQL 8에서 RANK 는 예약어라 순위 컬럼은 rank_no 로 둔다.
-- =============================================================

CREATE DATABASE IF NOT EXISTS jeju_travel
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE jeju_travel;


-- ─────────────────────────────────────────────────────────────
-- 1. spots — 제주도 공공데이터 관광지 1,046곳
--    출처: 제주특별자치도_관내_관광지데이터_20251231.csv (18컬럼)
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS spots (
  id              INT UNSIGNED    NOT NULL AUTO_INCREMENT,
  csv_seq         INT UNSIGNED    NOT NULL                COMMENT '연번',
  name            VARCHAR(150)    NOT NULL                COMMENT '관광지명',
  field           VARCHAR(30)         NULL                COMMENT '관광지 분야 (자연/문화/오름/축제…)',
  kind            VARCHAR(30)         NULL                COMMENT '관광지 구분',
  road_address    VARCHAR(255)        NULL                COMMENT '소재지도로명주소',
  lot_address     VARCHAR(255)        NULL                COMMENT '소재지지번주소',
  lat             DECIMAL(10, 7)      NULL                COMMENT '위도',
  lon             DECIMAL(10, 7)      NULL                COMMENT '경도',
  area_m2         BIGINT UNSIGNED     NULL                COMMENT '면적',
  public_facility VARCHAR(255)        NULL                COMMENT '공공편익시설정보',
  lodging_info    VARCHAR(255)        NULL                COMMENT '숙박시설정보',
  designated_on   DATE                NULL                COMMENT '지정일자',
  capacity        INT UNSIGNED        NULL                COMMENT '수용인원수',
  parking_slots   INT UNSIGNED        NULL                COMMENT '주차가능수',
  intro           TEXT                NULL                COMMENT '관광지소개',
  manager_tel     VARCHAR(50)         NULL                COMMENT '관리기관전화번호',
  manager_name    VARCHAR(100)        NULL                COMMENT '관리기관명',
  data_base_date  DATE                NULL                COMMENT '데이터기준일자',
  created_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP
                                  ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uq_spots_csv_seq (csv_seq),
  UNIQUE KEY uq_spots_name    (name),
  KEY ix_spots_field (field),
  KEY ix_spots_geo   (lat, lon)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = '제주 관광지 공공데이터';

-- 한글은 토큰 분리가 안 되므로 ngram 파서로 전문 검색 인덱스를 따로 만든다.
-- (CREATE TABLE 안에 두면 재실행 시 중복 오류가 나므로 분리)
-- ALTER TABLE spots ADD FULLTEXT KEY ft_spots_text (name, intro) WITH PARSER ngram;


-- ─────────────────────────────────────────────────────────────
-- 2. clip_spots — CLIP 이미지 인덱스(0..38) ↔ spots 매핑
--    data/<폴더명>/ 이 공공데이터 관광지명과 정확히 일치하지 않아
--    (예: '금오름 오름·분화구' → '금오름') 매칭 근거를 함께 남긴다.
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS clip_spots (
  clip_idx     INT UNSIGNED NOT NULL                      COMMENT 'spot_index.json 순번',
  spot_id      INT UNSIGNED     NULL                      COMMENT 'spots.id (못 찾으면 NULL)',
  folder_name  VARCHAR(150) NOT NULL                      COMMENT 'data/ 아래 폴더명 = CLIP이 쓰는 이름',
  match_method ENUM('exact', 'prefix', 'startswith', 'manual', 'none')
                            NOT NULL DEFAULT 'none'       COMMENT '어떻게 매칭했는지',
  image_path   VARCHAR(255)     NULL                      COMMENT '대표 이미지 상대경로',
  caption_cnt  TINYINT UNSIGNED NOT NULL DEFAULT 0        COMMENT '보유 캡션 수',
  PRIMARY KEY (clip_idx),
  UNIQUE KEY uq_clip_spots_spot (spot_id),
  CONSTRAINT fk_clip_spots_spot FOREIGN KEY (spot_id)
    REFERENCES spots (id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = 'CLIP 학습 이미지 ↔ 공공데이터 관광지 매핑';


-- ─────────────────────────────────────────────────────────────
-- 3. users — 웹 로그인 계정
--    password_hash 형식: scrypt$<n>$<r>$<p>$<b64 salt>$<b64 dk>
--    (해시 파라미터를 같이 저장해 두면 나중에 비용을 올려도 기존 계정이 깨지지 않는다)
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS users (
  id            INT UNSIGNED NOT NULL AUTO_INCREMENT,
  username      VARCHAR(32)  NOT NULL                     COMMENT '로그인 아이디',
  email         VARCHAR(190)     NULL,
  display_name  VARCHAR(50)      NULL,
  password_hash VARCHAR(255) NOT NULL,
  is_active     TINYINT(1)   NOT NULL DEFAULT 1,
  login_count   INT UNSIGNED NOT NULL DEFAULT 0,
  created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  last_login_at DATETIME         NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_users_username (username),
  UNIQUE KEY uq_users_email    (email)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = '웹 사용자';


-- ─────────────────────────────────────────────────────────────
-- 4. user_sessions — 로그인 세션
--    쿠키에는 원본 토큰을 주고 DB에는 sha256만 저장한다.
--    DB가 새도 쿠키를 위조할 수 없게 하기 위한 것.
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS user_sessions (
  token_hash   CHAR(64)     NOT NULL                      COMMENT 'sha256(쿠키 토큰) hex',
  user_id      INT UNSIGNED NOT NULL,
  created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  expires_at   DATETIME     NOT NULL,
  last_seen_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                            ON UPDATE CURRENT_TIMESTAMP,
  revoked_at   DATETIME         NULL                      COMMENT '로그아웃 시각',
  ip           VARCHAR(45)      NULL,
  user_agent   VARCHAR(255)     NULL,
  PRIMARY KEY (token_hash),
  KEY ix_sessions_user    (user_id),
  KEY ix_sessions_expires (expires_at),
  CONSTRAINT fk_sessions_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = '로그인 세션';


-- ─────────────────────────────────────────────────────────────
-- 5. login_attempts — 로그인 시도 기록 (연속 실패 차단용)
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS login_attempts (
  id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  username   VARCHAR(32)     NOT NULL,
  ok         TINYINT(1)      NOT NULL,
  reason     VARCHAR(50)         NULL                     COMMENT '실패 사유',
  ip         VARCHAR(45)         NULL,
  created_at DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY ix_attempts_user (username, created_at),
  KEY ix_attempts_ip   (ip, created_at)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = '로그인 시도 로그';


-- ─────────────────────────────────────────────────────────────
-- 6. recommend_logs — 추천 요청 1건
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS recommend_logs (
  id         BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT,
  user_id    INT UNSIGNED         NULL                    COMMENT '비로그인은 NULL',
  query_text VARCHAR(500)         NULL,
  has_image  TINYINT(1)       NOT NULL DEFAULT 0          COMMENT '참고 사진을 같이 올렸는지',
  top_k      TINYINT UNSIGNED NOT NULL DEFAULT 5,
  mode       VARCHAR(20)          NULL                    COMMENT 'clip / demo',
  device     VARCHAR(20)          NULL                    COMMENT 'cuda / cpu',
  checkpoint VARCHAR(100)         NULL,
  took_ms    INT UNSIGNED         NULL,
  ok         TINYINT(1)       NOT NULL DEFAULT 1,
  error      VARCHAR(255)         NULL,
  ip         VARCHAR(45)          NULL,
  created_at DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY ix_rlog_user    (user_id, created_at),
  KEY ix_rlog_created (created_at),
  CONSTRAINT fk_rlog_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = '추천 요청 로그';


-- ─────────────────────────────────────────────────────────────
-- 7. recommend_hits — 추천 결과로 "뜬" 관광지 (요청 1건 × top_k 행)
--    '제일 많이 뜬 관광지'는 이 테이블을 spot_id 로 group by 하면 나온다.
--    기간 집계를 조인 없이 하려고 created_at 을 일부러 중복 저장했다.
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS recommend_hits (
  id         BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT,
  log_id     BIGINT UNSIGNED  NOT NULL,
  clip_idx   INT UNSIGNED     NOT NULL,
  spot_id    INT UNSIGNED         NULL,
  rank_no    TINYINT UNSIGNED NOT NULL                    COMMENT '1 = 1순위',
  score      FLOAT            NOT NULL                    COMMENT 'CLIP 코사인 유사도',
  created_at DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY ix_hits_spot    (spot_id, created_at),
  KEY ix_hits_clip    (clip_idx, created_at),
  KEY ix_hits_log     (log_id),
  KEY ix_hits_rank    (rank_no, created_at),
  CONSTRAINT fk_hits_log FOREIGN KEY (log_id)
    REFERENCES recommend_logs (id) ON DELETE CASCADE ON UPDATE CASCADE,
  CONSTRAINT fk_hits_spot FOREIGN KEY (spot_id)
    REFERENCES spots (id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = '추천 결과에 노출된 관광지';


-- ─────────────────────────────────────────────────────────────
-- 8. compose_logs — 합성 요청 1건
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS compose_logs (
  id           BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT,
  user_id      INT UNSIGNED         NULL,
  clip_idx     INT UNSIGNED         NULL,
  spot_id      INT UNSIGNED         NULL,
  bg_source    ENUM('spot', 'upload') NOT NULL DEFAULT 'spot',
  quality      TINYINT UNSIGNED     NULL,
  took_ms      INT UNSIGNED         NULL,
  result_w     SMALLINT UNSIGNED    NULL,
  result_h     SMALLINT UNSIGNED    NULL,
  result_bytes INT UNSIGNED         NULL,
  ok           TINYINT(1)       NOT NULL DEFAULT 1,
  error        VARCHAR(255)         NULL,
  ip           VARCHAR(45)          NULL,
  created_at   DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY ix_clog_user    (user_id, created_at),
  KEY ix_clog_spot    (spot_id, created_at),
  KEY ix_clog_created (created_at),
  CONSTRAINT fk_clog_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE SET NULL ON UPDATE CASCADE,
  CONSTRAINT fk_clog_spot FOREIGN KEY (spot_id)
    REFERENCES spots (id) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci
  COMMENT = '합성 요청 로그';


-- ─────────────────────────────────────────────────────────────
-- 9. 집계 뷰
-- ─────────────────────────────────────────────────────────────

-- 관광지별 인기도: 몇 번 추천에 떴고, 몇 번 1순위였고, 몇 번 합성까지 갔는지
CREATE OR REPLACE VIEW v_spot_popularity AS
SELECT
    cs.clip_idx                                   AS clip_idx,
    cs.folder_name                                AS folder_name,
    s.id                                          AS spot_id,
    COALESCE(s.name, cs.folder_name)              AS name,
    s.field                                       AS field,
    COUNT(rh.id)                                  AS shown_cnt,
    SUM(CASE WHEN rh.rank_no = 1 THEN 1 ELSE 0 END) AS top1_cnt,
    ROUND(AVG(rh.score), 4)                       AS avg_score,
    MAX(rh.created_at)                            AS last_shown_at,
    (SELECT COUNT(*) FROM compose_logs cl
      WHERE cl.clip_idx = cs.clip_idx AND cl.ok = 1) AS composed_cnt
FROM clip_spots cs
LEFT JOIN spots s          ON s.id = cs.spot_id
LEFT JOIN recommend_hits rh ON rh.clip_idx = cs.clip_idx
GROUP BY cs.clip_idx, cs.folder_name, s.id, s.name, s.field;

-- 일자별 사용량
CREATE OR REPLACE VIEW v_daily_usage AS
SELECT
    DATE(created_at)                 AS day,
    COUNT(*)                         AS recommend_cnt,
    COUNT(DISTINCT user_id)          AS user_cnt,
    SUM(has_image)                   AS with_image_cnt,
    ROUND(AVG(took_ms))              AS avg_took_ms
FROM recommend_logs
GROUP BY DATE(created_at);

-- 사용자별 활동
CREATE OR REPLACE VIEW v_user_activity AS
SELECT
    u.id                                                  AS user_id,
    u.username                                            AS username,
    u.display_name                                        AS display_name,
    u.last_login_at                                       AS last_login_at,
    u.login_count                                         AS login_count,
    (SELECT COUNT(*) FROM recommend_logs rl WHERE rl.user_id = u.id) AS recommend_cnt,
    (SELECT COUNT(*) FROM compose_logs  cl WHERE cl.user_id = u.id AND cl.ok = 1) AS compose_cnt
FROM users u;
