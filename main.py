from __future__ import annotations

import argparse
import copy
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import yaml
from tabulate import tabulate

from database import JobDatabase
from deduplicator import build_dedup_key, deduplicate_database
from notifier import notify_daily_summary
from scorer import recalculate_all_scores
from scrapers import create_scrapers

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
DB_PATH = BASE_DIR / "data" / "jobs.db"


def configure_console_encoding() -> None:
    """Windows 터미널 및 서브프로세스 파이프에서 한글 출력 깨짐 방지."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """config.yaml 설정 파일 로드."""
    if not path.exists():
        raise FileNotFoundError(f"설정 파일을 찾을 수 없습니다: {path}")
    with path.open("r", encoding="utf-8") as fh:
        config = yaml.safe_load(fh)
    if not isinstance(config, dict):
        raise ValueError("config.yaml 형식이 올바르지 않습니다.")
    return config


def truncate_text(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="경력직 채용공고 다중 사이트 수집·교차 중복 병합·매칭 점수화 파이프라인 (4단계)"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=CONFIG_PATH,
        help="설정 파일 경로 (기본값: config.yaml)",
    )
    parser.add_argument(
        "--sites",
        nargs="+",
        default=None,
        help="수집할 플랫폼 지정 (예: --sites 원티드 사람인 잡코리아 인크루트 링크드인 리멤버)",
    )
    parser.add_argument(
        "--keywords",
        nargs="+",
        default=None,
        help="검색 키워드 오버라이드 (예: --keywords 바이오 스마트팜)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="키워드당 최대 페이지 수 오버라이드",
    )
    parser.add_argument(
        "--no-details",
        action="store_true",
        help="상세 본문 수집 생략 (빠른 목록 수집 모드)",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="수집 완료 후 일일 HTML 리포트/이메일 알림 생성 생략",
    )
    parser.add_argument(
        "--maintenance-only",
        action="store_true",
        help="신규 수집 없이 기존 DB의 교차 중복 병합 및 매칭 점수 일괄 재계산만 수행",
    )
    return parser.parse_args(argv)


def _reclassify_positions_from_rules(config: dict[str, Any], db: JobDatabase) -> int:
    """개선된 직급 오분류 방지 규칙(협업/보고/유관부서/파트너 제외)을 기존 DB 레코드에 반영."""
    from scrapers.target_scraper import SaraminScraper

    classifier = SaraminScraper(config)
    all_jobs = db.get_all_jobs()
    changed_rows: list[tuple[str, int]] = []
    for job in all_jobs:
        new_level = classifier.classify_position_level(
            str(job.get("title") or ""),
            "",
            str(job.get("description") or ""),
        )
        if new_level != (job.get("position_level") or "일반/미지정"):
            changed_rows.append((new_level, int(job["id"])))

    if changed_rows:
        with db._connect() as conn:
            conn.executemany("UPDATE jobs SET position_level = ? WHERE id = ?", changed_rows)
            conn.commit()
        logging.info("직급 오분류 방지 규칙 재적용 완료: %d건 보정", len(changed_rows))
    return len(changed_rows)


def run_maintenance(config: dict[str, Any], db: JobDatabase) -> tuple[dict[str, Any], dict[str, Any]]:
    """기존 DB 전체 직급 보정 + 활성 공고 교차 중복 병합 + 매칭 점수 일괄 재계산 실행."""
    _reclassify_positions_from_rules(config, db)
    dedup_cfg = config.get("dedup_options") or {}
    threshold = float(dedup_cfg.get("similarity_threshold", 0.85))
    active_days = int(dedup_cfg.get("active_window_days", 30))
    company_aliases = dedup_cfg.get("company_aliases") or {}
    dedup_result = deduplicate_database(
        db,
        similarity_threshold=threshold,
        company_aliases=company_aliases,
        active_window_days=active_days,
    )
    score_result = recalculate_all_scores(db, config)
    return dedup_result, score_result


def run_pipeline(
    *,
    config_path: Path = CONFIG_PATH,
    sites_override: Optional[list[str]] = None,
    keywords_override: Optional[list[str]] = None,
    max_pages_override: Optional[int] = None,
    no_details: bool = False,
    no_notify: bool = False,
    maintenance_only: bool = False,
) -> dict[str, Any]:
    configure_console_encoding()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
        force=True,
    )

    run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db = JobDatabase(DB_PATH)
    config = copy.deepcopy(load_config(config_path))

    if maintenance_only:
        print("=" * 78, flush=True)
        print("기존 DB 교차 중복 병합 및 매칭 점수 일괄 재계산 실행", flush=True)
        print("=" * 78, flush=True)
        dedup_result, score_result = run_maintenance(config, db)
        _print_dedup_and_score_summary(dedup_result, score_result)
        return {"dedup": dedup_result, "score": score_result}

    try:
        crawl_opts = config.setdefault("crawl_options", {})
        if max_pages_override is not None:
            crawl_opts["max_pages_per_keyword"] = max_pages_override
        if no_details:
            crawl_opts["fetch_details"] = False

        keywords: list[str] = list(keywords_override or config.get("search_keywords", []))
        exclude_keywords: list[str] = list(config.get("exclude_keywords", []))
        min_career_years: int = int(config.get("min_career_years", 5))
        max_pages: int = int(crawl_opts.get("max_pages_per_keyword", 10))
        fetch_details: bool = bool(crawl_opts.get("fetch_details", True))

        scrapers = create_scrapers(config, site_names=sites_override)
        active_names = [s.source_name for s in scrapers]
    except Exception as exc:
        err_msg = f"초기화 오류: {exc}"
        logging.exception(err_msg)
        db.insert_crawl_log(
            run_at=run_at,
            status="FAILED",
            total_fetched=0,
            new_added=0,
            error_message=err_msg,
        )
        raise

    existing_urls = db.get_existing_urls()
    missing_description_urls = db.get_urls_missing_description()
    company_aliases = (config.get("dedup_options") or {}).get("company_aliases") or {}
    initial_total = len(existing_urls)

    print("=" * 78, flush=True)
    print("경력직 채용공고 다중 사이트 수집 파이프라인 (4단계 고도화)", flush=True)
    print(f"- 실행 일시          : {run_at}", flush=True)
    print(f"- 활성 플랫폼        : {', '.join(active_names)}", flush=True)
    print(f"- 검색 키워드        : {', '.join(keywords)}", flush=True)
    print(f"- 제외 키워드        : {', '.join(exclude_keywords)}", flush=True)
    print(f"- 키워드당 최대 페이지: {max_pages} (신규/본문 보완 대상 없으면 자동 중단)", flush=True)
    print(f"- 상세 본문 수집     : {'활성화 (신규 + 본문 누락 보완)' if fetch_details else '비활성화'}", flush=True)
    print(f"- 기존 누적 URL 수   : {initial_total}건 (본문 누락 보완 대상 {len(missing_description_urls)}건)", flush=True)
    print("=" * 78, flush=True)

    total_fetched = 0
    total_excluded = 0
    total_inserted = 0
    total_updated = 0
    success_tasks = 0
    failed_tasks = 0
    error_messages: list[str] = []
    newly_inserted_jobs: list[dict[str, Any]] = []
    per_site_summary: dict[str, dict[str, int]] = {}

    for scraper in scrapers:
        site_fetched = 0
        site_excluded = 0
        site_inserted = 0
        site_updated = 0

        print(f"\n>>> [{scraper.source_name}] 수집 시작", flush=True)
        for keyword in keywords:
            try:
                raw_jobs = scraper.search(
                    keyword,
                    max_pages=max_pages,
                    existing_urls=existing_urls,
                    missing_description_urls=missing_description_urls,
                )
            except Exception as exc:
                failed_tasks += 1
                msg = f"[{scraper.source_name}/{keyword}] {exc}"
                error_messages.append(msg)
                logging.error("수집 오류 발생: %s", msg)
                continue

            success_tasks += 1
            site_fetched += len(raw_jobs)
            filtered_jobs: list[dict[str, Any]] = []
            excluded_for_kw = 0
            for job in raw_jobs:
                if scraper.is_excluded(job.title):
                    excluded_for_kw += 1
                    continue
                job_dict = job.to_dict()
                job_dict["dedup_key"] = build_dedup_key(
                    job_dict.get("company", ""),
                    job_dict.get("title", ""),
                    job_dict.get("url", ""),
                    company_aliases=company_aliases,
                )
                filtered_jobs.append(job_dict)

            site_excluded += excluded_for_kw
            upsert_result = db.upsert_jobs(filtered_jobs)
            site_inserted += upsert_result["inserted"]
            site_updated += upsert_result["updated"]
            newly_inserted_jobs.extend(upsert_result.get("inserted_jobs", []))

            for job_dict in filtered_jobs:
                existing_urls.add(job_dict["url"])
                if (job_dict.get("description") or "").strip():
                    missing_description_urls.discard(job_dict["url"])

            print(
                f"  [{scraper.source_name} | {keyword}] 수집 {len(raw_jobs)}건 | "
                f"제외 {excluded_for_kw}건 | 신규 {upsert_result['inserted']}건 | "
                f"갱신 {upsert_result['updated']}건",
                flush=True,
            )

        per_site_summary[scraper.source_name] = {
            "fetched": site_fetched,
            "excluded": site_excluded,
            "inserted": site_inserted,
            "updated": site_updated,
        }
        total_fetched += site_fetched
        total_excluded += site_excluded
        total_inserted += site_inserted
        total_updated += site_updated

    # 수집 완료 후 교차 중복 병합 및 매칭 점수 일괄 재계산 자동 실행
    dedup_result, score_result = run_maintenance(config, db)

    # 실행 상태 판정 및 crawl_logs 기록
    if failed_tasks == 0 and success_tasks > 0:
        run_status = "SUCCESS"
    elif success_tasks > 0 and failed_tasks > 0:
        run_status = "PARTIAL"
    else:
        run_status = "FAILED"

    error_summary = " | ".join(error_messages[:5])
    log_id = db.insert_crawl_log(
        run_at=run_at,
        status=run_status,
        total_fetched=total_fetched,
        new_added=total_inserted,
        error_message=error_summary,
    )

    stats = db.get_summary_stats(min_career_years=min_career_years)

    print("\n" + "=" * 78, flush=True)
    print("수집 및 DB 저장 검증 요약", flush=True)
    print("=" * 78, flush=True)
    print(f"- 실행 이력 기록           : crawl_logs #{log_id} ({run_status})", flush=True)
    print(f"- DB 파일 경로             : {DB_PATH}", flush=True)
    print(f"- 원시 수집 건수           : {total_fetched}건", flush=True)
    print(f"- 제외 키워드 필터링 건수  : {total_excluded}건", flush=True)
    print(f"- 신규 추가 건수           : {total_inserted}건", flush=True)
    print(f"- 중복 갱신 건수           : {total_updated}건", flush=True)
    print(f"- DB 총 누적 공고 수       : {stats['total']}건 (숨김 {stats['hidden_count']}건, 다중 플랫폼 {stats['multi_platform_count']}건)", flush=True)
    print(f"- 상세 본문 보유 공고      : {stats['description_count']}건", flush=True)
    print(f"- 최소 경력 연수 추출 성공 : {stats['career_parsed_count']}건", flush=True)
    print(f"- 경력 {min_career_years}년 이상 공고        : {stats['min_career_match_count']}건", flush=True)
    print("- 플랫폼별 이번 실행 요약  :", flush=True)
    for src, s_info in per_site_summary.items():
        print(
            f"    * {src}: 조회 {s_info['fetched']}건 | 제외 {s_info['excluded']}건 | "
            f"신규 {s_info['inserted']}건 | 갱신 {s_info['updated']}건",
            flush=True,
        )
    print("- 플랫폼별 누적 현황       :", flush=True)
    for src, cnt in stats["by_source"].items():
        print(f"    * {src}: {cnt}건", flush=True)
    print("- 직급별 분류 현황         :", flush=True)
    for level, cnt in stats["by_position_level"].items():
        print(f"    * {level}: {cnt}건", flush=True)

    _print_dedup_and_score_summary(dedup_result, score_result)

    summary = {
        "log_id": log_id,
        "run_at": run_at,
        "status": run_status,
        "fetched": total_fetched,
        "excluded": total_excluded,
        "inserted": total_inserted,
        "updated": total_updated,
        "total": stats["total"],
        "per_site": per_site_summary,
        "dedup": dedup_result,
        "score": score_result,
        "error_message": error_summary,
    }

    if not no_notify:
        today_jobs = db.get_jobs_collected_on(run_at[:10])
        notif_result = notify_daily_summary(
            config,
            newly_inserted_jobs=newly_inserted_jobs,
            today_jobs=today_jobs,
            crawl_summary=summary,
            base_dir=BASE_DIR,
        )
        summary["notification"] = notif_result

    return summary


def _print_dedup_and_score_summary(
    dedup_result: dict[str, Any],
    score_result: dict[str, Any],
) -> None:
    print("\n" + "=" * 78, flush=True)
    print("교차 중복 병합 및 매칭 점수화 요약", flush=True)
    print("=" * 78, flush=True)
    print(
        f"- 교차 중복 병합 결과      : {dedup_result['before_count']}건 → {dedup_result['after_count']}건 "
        f"(활성 비교 {dedup_result.get('active_compared_count', 0)}건 / 아카이브 스킵 {dedup_result.get('skipped_archived_count', 0)}건, "
        f"병합 그룹 {dedup_result['merged_groups']}개, 중복 제거 {dedup_result['removed_duplicates']}건)",
        flush=True,
    )
    print(f"- 다중 플랫폼 동시 게재    : {dedup_result['multi_platform_count']}건", flush=True)
    print(
        f"- 매칭 점수 재계산         : {score_result['updated_count']}건 "
        f"(평균 {score_result['avg_score']}점 / 최고 {score_result['max_score']}점)",
        flush=True,
    )

    samples = dedup_result.get("merged_samples") or []
    if samples:
        print("- 병합된 중복 공고 예시    :", flush=True)
        for sample in samples[:5]:
            print(
                f"    * [{sample['all_sources']}] {sample['company']} — {sample['title']} "
                f"({sample['merged_count']}건 병합)",
                flush=True,
            )

    top_jobs = score_result.get("top_jobs") or []
    print("\n" + "=" * 78, flush=True)
    print("상위 매칭 점수 공고 5건 (match_score DESC)", flush=True)
    print("=" * 78, flush=True)
    if top_jobs:
        table_rows = [
            [
                idx,
                f"{job.get('match_score', 0)}점",
                truncate_text(job.get("all_sources") or job.get("source") or "-", 16),
                truncate_text(job.get("company") or "-", 16),
                truncate_text(job.get("title") or "-", 30),
                job.get("position_level") or "일반/미지정",
                truncate_text(job.get("score_details") or "-", 44),
            ]
            for idx, job in enumerate(top_jobs, start=1)
        ]
        headers = ["No", "점수", "통합 플랫폼", "회사명", "공고명", "직급", "점수 산출 근거"]
        print(tabulate(table_rows, headers=headers, tablefmt="github"), flush=True)
    else:
        print("저장된 공고가 없습니다.", flush=True)


def main() -> None:
    args = parse_args()
    run_pipeline(
        config_path=args.config,
        sites_override=args.sites,
        keywords_override=args.keywords,
        max_pages_override=args.max_pages,
        no_details=args.no_details,
        no_notify=args.no_notify,
        maintenance_only=args.maintenance_only,
    )


if __name__ == "__main__":
    main()
