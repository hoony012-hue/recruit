from __future__ import annotations

import json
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
    """SQLite(`data/jobs.db`) 기반 채용공고 저장, 안전 마이그레이션, 교차 중복 병합 및 점수 관리 모듈."""

    MIGRATION_COLUMNS: dict[str, str] = {
        "description": "TEXT DEFAULT ''",
        "is_bookmarked": "INTEGER DEFAULT 0",
        "memo": "TEXT DEFAULT ''",
        "is_hidden": "INTEGER DEFAULT 0",
        "status": "TEXT DEFAULT '미지원'",
        "dedup_key": "TEXT DEFAULT ''",
        "all_sources": "TEXT DEFAULT ''",
        "all_urls": "TEXT DEFAULT '{}'",
        "match_score": "INTEGER DEFAULT 0",
        "score_details": "TEXT DEFAULT ''",
    }

    JOB_SELECT_COLUMNS: str = (
        "id, url, source, company, title, career_text, career_min, "
        "position_level, matched_keyword, location, deadline, "
        "collected_at, description, is_bookmarked, memo, is_hidden, status, "
        "dedup_key, all_sources, all_urls, match_score, score_details"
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
                    status TEXT DEFAULT '미지원',
                    dedup_key TEXT DEFAULT '',
                    all_sources TEXT DEFAULT '',
                    all_urls TEXT DEFAULT '{}',
                    match_score INTEGER DEFAULT 0,
                    score_details TEXT DEFAULT ''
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
            conn.execute("UPDATE jobs SET dedup_key = '' WHERE dedup_key IS NULL")
            conn.execute("UPDATE jobs SET match_score = 0 WHERE match_score IS NULL")
            conn.execute("UPDATE jobs SET score_details = '' WHERE score_details IS NULL")

            # 기존 레코드의 all_sources / all_urls 초기 백필
            backfill_rows = conn.execute(
                "SELECT id, source, url, all_sources, all_urls FROM jobs "
                "WHERE all_sources IS NULL OR TRIM(all_sources) = '' "
                "   OR all_urls IS NULL OR TRIM(all_urls) = '' OR TRIM(all_urls) = '{}'"
            ).fetchall()
            for row in backfill_rows:
                src = (row["source"] or "미지정").strip()
                url = (row["url"] or "").strip()
                all_sources = (row["all_sources"] or "").strip() or src
                all_urls_raw = (row["all_urls"] or "").strip()
                if not all_urls_raw or all_urls_raw == "{}":
                    all_urls_raw = json.dumps({src: url}, ensure_ascii=False) if url else "{}"
                conn.execute(
                    "UPDATE jobs SET all_sources = ?, all_urls = ? WHERE id = ?",
                    (all_sources, all_urls_raw, row["id"]),
                )

            # 수집 실행 이력 테이블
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
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_dedup_key ON jobs(dedup_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_match_score ON jobs(match_score)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_logs_run_at ON crawl_logs(run_at)")
            conn.commit()

    # ------------------------------------------------------------------
    # URL 중복 조회 및 Upsert
    # ------------------------------------------------------------------
    def exists_by_url(self, url: str) -> bool:
        """URL 기준 중복 여부 확인 (all_urls에 병합된 URL도 포함)."""
        return url in self.get_existing_urls()

    def get_existing_urls(self) -> set[str]:
        """DB에 이미 저장된 모든 공고 URL 집합 반환 (병합된 all_urls 포함)."""
        urls: set[str] = set()
        with self._connect() as conn:
            rows = conn.execute("SELECT url, all_urls FROM jobs").fetchall()
            for row in rows:
                if row["url"]:
                    urls.add(row["url"])
                raw_map = row["all_urls"] or ""
                if raw_map and raw_map != "{}":
                    try:
                        parsed = json.loads(raw_map)
                        if isinstance(parsed, dict):
                            for u in parsed.values():
                                if u:
                                    urls.add(str(u))
                    except ValueError:
                        pass
        return urls

    def get_urls_missing_description(self) -> set[str]:
        """상세 본문(description)이 비어 있는 기존 공고의 URL 집합 반환 (병합된 all_urls 포함)."""
        urls: set[str] = set()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT url, all_urls
                  FROM jobs
                 WHERE description IS NULL OR TRIM(description) = ''
                """
            ).fetchall()
            for row in rows:
                if row["url"]:
                    urls.add(row["url"])
                raw_map = row["all_urls"] or ""
                if raw_map and raw_map != "{}":
                    try:
                        parsed = json.loads(raw_map)
                        if isinstance(parsed, dict):
                            for u in parsed.values():
                                if u:
                                    urls.add(str(u))
                    except ValueError:
                        pass
        return urls

    @staticmethod
    def _merge_csv_tokens(existing: Optional[str], incoming: Optional[str]) -> str:
        """쉼표 구분 문자열(matched_keyword, all_sources 등)을 순서 유지 중복 제거 병합."""
        tokens: list[str] = []
        for raw in (existing or "", incoming or ""):
            for part in raw.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in tokens:
                    tokens.append(cleaned)
        return ", ".join(tokens)

    @staticmethod
    def _merge_url_maps(
        existing_json: Optional[str],
        source: str,
        url: str,
        incoming_json: Optional[str] = None,
    ) -> str:
        merged: dict[str, str] = {}
        for raw in (existing_json, incoming_json):
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            if k and v:
                                merged[str(k)] = str(v)
                except ValueError:
                    pass
        if source and url and source not in merged:
            merged[source] = url
        return json.dumps(merged, ensure_ascii=False)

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
        src = (job.get("source") or "미지정").strip()
        url = (job.get("url") or "").strip()

        existing = conn.execute(
            "SELECT id, matched_keyword, description, career_min, position_level, "
            "location, deadline, all_sources, all_urls, dedup_key "
            "FROM jobs WHERE url = ?",
            (url,),
        ).fetchone()

        if existing is None:
            all_sources = (job.get("all_sources") or "").strip() or src
            all_urls = self._merge_url_maps(None, src, url, job.get("all_urls"))
            conn.execute(
                """
                INSERT INTO jobs (
                    url, source, company, title, career_text, career_min,
                    position_level, matched_keyword, location, deadline,
                    collected_at, description, is_bookmarked, memo, is_hidden, status,
                    dedup_key, all_sources, all_urls, match_score, score_details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', 0, '미지원', ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    src,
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
                    job.get("dedup_key", ""),
                    all_sources,
                    all_urls,
                    int(job.get("match_score") or 0),
                    job.get("score_details", ""),
                ),
            )
            return "inserted"

        merged_keyword = self._merge_csv_tokens(existing["matched_keyword"], job.get("matched_keyword"))
        merged_sources = self._merge_csv_tokens(existing["all_sources"], job.get("all_sources") or src)
        merged_urls = self._merge_url_maps(existing["all_urls"], src, url, job.get("all_urls"))

        incoming_desc = (job.get("description") or "").strip()
        existing_desc = (existing["description"] or "").strip()
        final_desc = incoming_desc if len(incoming_desc) > len(existing_desc) else existing_desc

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

        final_dedup_key = (job.get("dedup_key") or "").strip() or (existing["dedup_key"] or "")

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
                   description = ?,
                   dedup_key = ?,
                   all_sources = ?,
                   all_urls = ?
             WHERE url = ?
            """,
            (
                src,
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
                final_dedup_key,
                merged_sources,
                merged_urls,
                url,
            ),
        )
        return "updated"

    # ------------------------------------------------------------------
    # 교차 중복 병합 및 매칭 점수 일괄 업데이트
    # ------------------------------------------------------------------
    def apply_dedup_updates(
        self,
        *,
        updates: list[dict[str, Any]],
        delete_ids: list[int],
    ) -> None:
        """교차 중복 병합 결과를 단일 트랜잭션으로 안전 반영."""
        with self._connect() as conn:
            for item in updates:
                conn.execute(
                    """
                    UPDATE jobs
                       SET career_text = ?,
                           career_min = ?,
                           position_level = ?,
                           matched_keyword = ?,
                           location = ?,
                           deadline = ?,
                           collected_at = ?,
                           description = ?,
                           is_bookmarked = ?,
                           memo = ?,
                           is_hidden = ?,
                           status = ?,
                           dedup_key = ?,
                           all_sources = ?,
                           all_urls = ?
                     WHERE id = ?
                    """,
                    (
                        item.get("career_text", ""),
                        item.get("career_min"),
                        item.get("position_level", "일반/미지정"),
                        item.get("matched_keyword", ""),
                        item.get("location", ""),
                        item.get("deadline", ""),
                        item.get("collected_at", ""),
                        item.get("description", ""),
                        int(item.get("is_bookmarked") or 0),
                        item.get("memo", ""),
                        int(item.get("is_hidden") or 0),
                        item.get("status", "미지원"),
                        item.get("dedup_key", ""),
                        item.get("all_sources", ""),
                        item.get("all_urls", "{}"),
                        int(item["id"]),
                    ),
                )
            if delete_ids:
                placeholders = ",".join("?" for _ in delete_ids)
                conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", delete_ids)
            conn.commit()

    def update_scores_bulk(self, score_rows: list[tuple[int, str, int]]) -> int:
        """(match_score, score_details, job_id) 튜플 리스트로 점수 일괄 갱신."""
        with self._connect() as conn:
            conn.executemany(
                "UPDATE jobs SET match_score = ?, score_details = ? WHERE id = ?",
                score_rows,
            )
            conn.commit()
        return len(score_rows)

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
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET is_hidden = ? WHERE id = ?",
                (1 if is_hidden else 0, job_id),
            )
            conn.commit()

    def update_application_status(self, job_id: int, status: str) -> None:
        normalized = status if status in APPLICATION_STATUSES else "미지원"
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ? WHERE id = ?",
                (normalized, job_id),
            )
            conn.commit()

    def bulk_set_bookmark(self, job_ids: list[int], is_bookmarked: bool) -> int:
        """선택한 여러 공고의 즐겨찾기 상태를 일괄 변경."""
        clean_ids = [int(jid) for jid in job_ids]
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE jobs SET is_bookmarked = ? WHERE id IN ({placeholders})",
                [1 if is_bookmarked else 0, *clean_ids],
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def bulk_set_hidden(self, job_ids: list[int], is_hidden: bool) -> int:
        """선택한 여러 공고를 일괄 숨김 또는 복구 처리."""
        clean_ids = [int(jid) for jid in job_ids]
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE jobs SET is_hidden = ? WHERE id IN ({placeholders})",
                [1 if is_hidden else 0, *clean_ids],
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def bulk_update_status(self, job_ids: list[int], status: str) -> int:
        """선택한 여러 공고의 지원 진행 상태를 일괄 변경."""
        clean_ids = [int(jid) for jid in job_ids]
        if not clean_ids:
            return 0
        normalized = status if status in APPLICATION_STATUSES else "미지원"
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE jobs SET status = ? WHERE id IN ({placeholders})",
                [normalized, *clean_ids],
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def update_user_fields(
        self,
        job_id: int,
        is_bookmarked: bool,
        memo: str,
        status: Optional[str] = None,
        is_hidden: Optional[bool] = None,
    ) -> None:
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
        """대시보드 표시 및 필터링용 전체 공고 목록 조회 (매칭 점수 높은순 → 최신순)."""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {self.JOB_SELECT_COLUMNS}
                  FROM jobs
                 ORDER BY COALESCE(match_score, 0) DESC, collected_at DESC, id DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def get_jobs_collected_on(self, date_prefix: Optional[str] = None) -> list[dict[str, Any]]:
        prefix = date_prefix or datetime.now().strftime("%Y-%m-%d")
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {self.JOB_SELECT_COLUMNS}
                  FROM jobs
                 WHERE collected_at LIKE ?
                   AND COALESCE(is_hidden, 0) = 0
                 ORDER BY COALESCE(match_score, 0) DESC, collected_at DESC, id DESC
                """,
                (f"{prefix}%",),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_job_by_id(self, job_id: int) -> Optional[dict[str, Any]]:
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

    def get_top_jobs(self, limit: int = 5, order_by_score: bool = False) -> list[dict[str, Any]]:
        order_clause = (
            "COALESCE(match_score, 0) DESC, collected_at DESC, id DESC"
            if order_by_score
            else "collected_at DESC, id DESC"
        )
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {self.JOB_SELECT_COLUMNS}
                  FROM jobs
                 ORDER BY {order_clause}
                 LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_summary_stats(self, min_career_years: Optional[int] = None) -> dict[str, Any]:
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
            multi_platform_count = int(
                conn.execute("SELECT COUNT(*) FROM jobs WHERE all_sources LIKE '%,%'").fetchone()[0]
            )

            # 통합 플랫폼별 집계 (병합된 all_sources 기준 각 플랫폼 포함 건수)
            all_src_rows = conn.execute("SELECT source, all_sources FROM jobs").fetchall()
            by_source: dict[str, int] = {}
            for r in all_src_rows:
                raw_sources = (r["all_sources"] or r["source"] or "미지정").split(",")
                for s in {tok.strip() for tok in raw_sources if tok.strip()}:
                    by_source[s] = by_source.get(s, 0) + 1
            by_source = dict(sorted(by_source.items(), key=lambda kv: kv[1], reverse=True))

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
            "multi_platform_count": multi_platform_count,
            "min_career_match_count": min_career_match_count,
            "by_source": by_source,
            "by_position_level": by_level,
        }
