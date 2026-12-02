from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

APPLICATION_STATUSES: tuple[str, ...] = (
    "미지원",
    "서류검토중",
    "면접진행",
    "보류/탈락",
)


class JobDatabase:
    """SQLite(`data/jobs.db`) 기반 채용공고 저장, 안전 마이그레이션, 실행 이력 및 사용자 관리 모듈."""

    MIGRATION_COLUMNS: dict[str, str] = {
        "description": "TEXT DEFAULT ''",
        "is_bookmarked": "INTEGER DEFAULT 0",
        "memo": "TEXT DEFAULT ''",
        "is_hidden": "INTEGER DEFAULT 0",
        "status": "TEXT DEFAULT '미지원'",
    }

    JOB_SELECT_COLUMNS: str = (
        "id, url, source, company, title, career_text, career_min, "
        "position_level, matched_keyword, location, deadline, "
        "collected_at, description, is_bookmarked, memo, is_hidden, status"
    )

    def __init__(self, db_path: str | Path = "data/jobs.db") -> None:
        self.db_path = Path(db_path)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        """데이터베이스 디렉토리, jobs / crawl_logs 테이블, 안전한 컬럼 마이그레이션 및 인덱스 초기화."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT UNIQUE NOT NULL,
                    source TEXT,
                    company TEXT,
                    title TEXT,
                    career_text TEXT,
                    career_min INTEGER,
                    position_level TEXT,
                    matched_keyword TEXT,
                    location TEXT,
                    deadline TEXT,
                    collected_at TEXT,
                    description TEXT DEFAULT '',
                    is_bookmarked INTEGER DEFAULT 0,
                    memo TEXT DEFAULT '',
                    is_hidden INTEGER DEFAULT 0,
                    status TEXT DEFAULT '미지원'
                )
                """
            )

            # 기존 DB 데이터 유실 없이 신규 컬럼 안전 마이그레이션
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            for col_name, col_def in self.MIGRATION_COLUMNS.items():
                if col_name not in existing_cols:
                    logger.info("DB 마이그레이션: jobs 테이블에 '%s' 컬럼 추가", col_name)
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

            # NULL 값 기본값 보정
            conn.execute("UPDATE jobs SET description = '' WHERE description IS NULL")
            conn.execute("UPDATE jobs SET is_bookmarked = 0 WHERE is_bookmarked IS NULL")
            conn.execute("UPDATE jobs SET memo = '' WHERE memo IS NULL")
            conn.execute("UPDATE jobs SET is_hidden = 0 WHERE is_hidden IS NULL")
            conn.execute("UPDATE jobs SET status = '미지원' WHERE status IS NULL OR TRIM(status) = ''")

            # 수집 실행 이력 테이블 (3단계)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS crawl_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total_fetched INTEGER DEFAULT 0,
                    new_added INTEGER DEFAULT 0,
                    error_message TEXT DEFAULT ''
                )
                """
            )

            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_source ON jobs(source)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_career_min ON jobs(career_min)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_position_level ON jobs(position_level)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_bookmarked ON jobs(is_bookmarked)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_hidden ON jobs(is_hidden)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_collected_at ON jobs(collected_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_logs_run_at ON crawl_logs(run_at)")
            conn.commit()

    # ------------------------------------------------------------------
    # URL 중복 조회 및 Upsert
    # ------------------------------------------------------------------
    def exists_by_url(self, url: str) -> bool:
        """URL 기준 중복 여부 확인."""
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM jobs WHERE url = ? LIMIT 1", (url,)).fetchone()
            return row is not None

    def get_existing_urls(self) -> set[str]:
        """DB에 이미 저장된 모든 공고 URL 집합 반환."""
        with self._connect() as conn:
            rows = conn.execute("SELECT url FROM jobs").fetchall()
            return {row["url"] for row in rows}

    @staticmethod
    def _merge_keywords(existing: Optional[str], incoming: Optional[str]) -> str:
        """동일 공고가 여러 키워드에서 검색된 경우 matched_keyword를 중복 없이 병합."""
        tokens: list[str] = []
        for raw in (existing or "", incoming or ""):
            for part in raw.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in tokens:
                    tokens.append(cleaned)
        return ", ".join(tokens)

    def upsert_job(self, job: dict[str, Any]) -> str:
        """단일 공고를 URL 기준으로 중복 체크 후 INSERT 또는 UPDATE 수행."""
        with self._connect() as conn:
            status = self._upsert_single(conn, job)
            conn.commit()
            return status

    def upsert_jobs(self, jobs: list[dict[str, Any]]) -> dict[str, Any]:
        """다건의 공고를 단일 트랜잭션으로 Upsert하고 삽입/갱신 건수 및 신규 공고 목록 반환."""
        inserted = 0
        updated = 0
        inserted_jobs: list[dict[str, Any]] = []
        with self._connect() as conn:
            for job in jobs:
                result = self._upsert_single(conn, job)
                if result == "inserted":
                    inserted += 1
                    inserted_jobs.append(job)
                else:
                    updated += 1
            conn.commit()
        return {
            "inserted": inserted,
            "updated": updated,
            "inserted_jobs": inserted_jobs,
        }

    def _upsert_single(self, conn: sqlite3.Connection, job: dict[str, Any]) -> str:
        existing = conn.execute(
            "SELECT id, matched_keyword, description, career_min, position_level, location, deadline "
            "FROM jobs WHERE url = ?",
            (job["url"],),
        ).fetchone()

        if existing is None:
            conn.execute(
                """
                INSERT INTO jobs (
                    url, source, company, title, career_text, career_min,
                    position_level, matched_keyword, location, deadline,
                    collected_at, description, is_bookmarked, memo, is_hidden, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', 0, '미지원')
                """,
                (
                    job["url"],
                    job.get("source", ""),
                    job.get("company", ""),
                    job.get("title", ""),
                    job.get("career_text", ""),
                    job.get("career_min"),
                    job.get("position_level", "일반/미지정"),
                    job.get("matched_keyword", ""),
                    job.get("location", ""),
                    job.get("deadline", ""),
                    job.get("collected_at", ""),
                    job.get("description", ""),
                ),
            )
            return "inserted"

        # 기존 레코드 갱신 시 사용자 데이터(is_bookmarked, memo, is_hidden, status)와 기존 본문 보존
        merged_keyword = self._merge_keywords(existing["matched_keyword"], job.get("matched_keyword"))
        incoming_desc = (job.get("description") or "").strip()
        final_desc = incoming_desc if incoming_desc else (existing["description"] or "")

        incoming_career = job.get("career_min")
        final_career = incoming_career if incoming_career is not None else existing["career_min"]

        incoming_pos = job.get("position_level", "일반/미지정")
        final_pos = (
            incoming_pos
            if incoming_pos and incoming_pos != "일반/미지정"
            else (existing["position_level"] or "일반/미지정")
        )

        incoming_loc = (job.get("location") or "").strip()
        final_loc = incoming_loc if incoming_loc else (existing["location"] or "")

        incoming_deadline = (job.get("deadline") or "").strip()
        final_deadline = incoming_deadline if incoming_deadline else (existing["deadline"] or "")

        conn.execute(
            """
            UPDATE jobs
               SET source = ?,
                   company = ?,
                   title = ?,
                   career_text = ?,
                   career_min = ?,
                   position_level = ?,
                   matched_keyword = ?,
                   location = ?,
                   deadline = ?,
                   collected_at = ?,
                   description = ?
             WHERE url = ?
            """,
            (
                job.get("source", ""),
                job.get("company", ""),
                job.get("title", ""),
                job.get("career_text", ""),
                final_career,
                final_pos,
                merged_keyword,
                final_loc,
                final_deadline,
                job.get("collected_at", ""),
                final_desc,
                job["url"],
            ),
        )
        return "updated"

    # ------------------------------------------------------------------
    # 사용자 관리 컬럼 업데이트 (즐겨찾기, 메모, 숨김, 지원 상태)
    # ------------------------------------------------------------------
    def toggle_bookmark(self, job_id: int, is_bookmarked: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET is_bookmarked = ? WHERE id = ?",
                (1 if is_bookmarked else 0, job_id),
            )
            conn.commit()

    def update_memo(self, job_id: int, memo: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET memo = ? WHERE id = ?",
                (memo.strip(), job_id),
            )
            conn.commit()

    def set_hidden(self, job_id: int, is_hidden: bool) -> None:
        """공고 숨김 / 숨김 해제 처리."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET is_hidden = ? WHERE id = ?",
                (1 if is_hidden else 0, job_id),
            )
            conn.commit()

    def update_application_status(self, job_id: int, status: str) -> None:
        """공고 진행 상태('미지원', '서류검토중', '면접진행', '보류/탈락') 업데이트."""
        normalized = status if status in APPLICATION_STATUSES else "미지원"
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ? WHERE id = ?",
                (normalized, job_id),
            )
            conn.commit()

    def update_user_fields(
        self,
        job_id: int,
        is_bookmarked: bool,
        memo: str,
        status: Optional[str] = None,
        is_hidden: Optional[bool] = None,
    ) -> None:
        """즐겨찾기, 메모, 지원 상태, 숨김 여부를 한 번에 저장."""
        with self._connect() as conn:
            if status is not None and is_hidden is not None:
                norm_status = status if status in APPLICATION_STATUSES else "미지원"
                conn.execute(
                    "UPDATE jobs SET is_bookmarked = ?, memo = ?, status = ?, is_hidden = ? WHERE id = ?",
                    (1 if is_bookmarked else 0, memo.strip(), norm_status, 1 if is_hidden else 0, job_id),
                )
            elif status is not None:
                norm_status = status if status in APPLICATION_STATUSES else "미지원"
                conn.execute(
                    "UPDATE jobs SET is_bookmarked = ?, memo = ?, status = ? WHERE id = ?",
                    (1 if is_bookmarked else 0, memo.strip(), norm_status, job_id),
                )
            elif is_hidden is not None:
                conn.execute(
                    "UPDATE jobs SET is_bookmarked = ?, memo = ?, is_hidden = ? WHERE id = ?",
                    (1 if is_bookmarked else 0, memo.strip(), 1 if is_hidden else 0, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET is_bookmarked = ?, memo = ? WHERE id = ?",
                    (1 if is_bookmarked else 0, memo.strip(), job_id),
                )
            conn.commit()

    # ------------------------------------------------------------------
    # 수집 실행 이력 (crawl_logs)
    # ------------------------------------------------------------------
    def insert_crawl_log(
        self,
        *,
        status: str,
        total_fetched: int,
        new_added: int,
        error_message: str = "",
        run_at: Optional[str] = None,
    ) -> int:
        """수집 실행 결과를 crawl_logs 테이블에 기록하고 log id 반환."""
        timestamp = run_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        normalized_status = status.upper() if status.upper() in ("SUCCESS", "PARTIAL", "FAILED") else "FAILED"
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO crawl_logs (run_at, status, total_fetched, new_added, error_message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    normalized_status,
                    int(total_fetched),
                    int(new_added),
                    (error_message or "")[:1000],
                ),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)

    def get_recent_crawl_logs(self, limit: int = 10) -> list[dict[str, Any]]:
        """최근 N회의 수집 실행 이력 조회."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, run_at, status, total_fetched, new_added, error_message
                  FROM crawl_logs
                 ORDER BY id DESC
                 LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 공고 조회 및 통계
    # ------------------------------------------------------------------
    def get_all_jobs(self) -> list[dict[str, Any]]:
        """대시보드 표시 및 필터링용 전체 공고 목록 조회."""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {self.JOB_SELECT_COLUMNS}
                  FROM jobs
                 ORDER BY collected_at DESC, id DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def get_jobs_collected_on(self, date_prefix: Optional[str] = None) -> list[dict[str, Any]]:
        """특정 날짜(기본: 오늘 YYYY-MM-DD)에 수집된 비숨김 공고 목록 조회."""
        prefix = date_prefix or datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {self.JOB_SELECT_COLUMNS}
                  FROM jobs
                 WHERE collected_at LIKE ?
                   AND COALESCE(is_hidden, 0) = 0
                 ORDER BY collected_at DESC, id DESC
                """,
                (f"{prefix}%",),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_job_by_id(self, job_id: int) -> Optional[dict[str, Any]]:
        """단일 공고 상세 조회."""
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {self.JOB_SELECT_COLUMNS} FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_total_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM jobs").fetchone()
            return int(row["cnt"]) if row else 0

    def get_top_jobs(self, limit: int = 5) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {self.JOB_SELECT_COLUMNS}
                  FROM jobs
                 ORDER BY collected_at DESC, id DESC
                 LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_summary_stats(self, min_career_years: Optional[int] = None) -> dict[str, Any]:
        """플랫폼별/직급별 분포, 오늘 수집 건수, 즐겨찾기, 숨김 건수 등 요약 통계 반환."""
        today_prefix = datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
            hidden_count = int(
                conn.execute("SELECT COUNT(*) FROM jobs WHERE COALESCE(is_hidden, 0) = 1").fetchone()[0]
            )
            today_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE collected_at LIKE ?",
                    (f"{today_prefix}%",),
                ).fetchone()[0]
            )
            bookmarked_count = int(
                conn.execute("SELECT COUNT(*) FROM jobs WHERE is_bookmarked = 1").fetchone()[0]
            )
            desc_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE description IS NOT NULL AND TRIM(description) != ''"
                ).fetchone()[0]
            )
            career_parsed_count = int(
                conn.execute("SELECT COUNT(*) FROM jobs WHERE career_min IS NOT NULL").fetchone()[0]
            )

            source_rows = conn.execute(
                """
                SELECT COALESCE(source, '미지정') AS source, COUNT(*) AS cnt
                  FROM jobs
                 GROUP BY source
                 ORDER BY cnt DESC
                """
            ).fetchall()
            by_source = {row["source"]: int(row["cnt"]) for row in source_rows}

            level_rows = conn.execute(
                """
                SELECT COALESCE(position_level, '일반/미지정') AS position_level, COUNT(*) AS cnt
                  FROM jobs
                 GROUP BY position_level
                 ORDER BY cnt DESC
                """
            ).fetchall()
            by_level = {row["position_level"]: int(row["cnt"]) for row in level_rows}

            min_career_match_count = None
            if min_career_years is not None:
                min_career_match_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE career_min >= ?",
                        (min_career_years,),
                    ).fetchone()[0]
                )

        return {
            "total": total,
            "active_total": total - hidden_count,
            "hidden_count": hidden_count,
            "today_count": today_count,
            "bookmarked_count": bookmarked_count,
            "description_count": desc_count,
            "career_parsed_count": career_parsed_count,
            "min_career_match_count": min_career_match_count,
            "by_source": by_source,
            "by_position_level": by_level,
        }
