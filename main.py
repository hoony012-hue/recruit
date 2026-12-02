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
from notifier import notify_daily_summary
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
        description="경력직 채용공고 다중 사이트 자동 수집 및 리포트 파이프라인 (3단계)"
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
        help="수집할 플랫폼 지정 (예: --sites 원티드 사람인 잡코리아)",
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
    return parser.parse_args(argv)


def run_pipeline(
    *,
    config_path: Path = CONFIG_PATH,
    sites_override: Optional[list[str]] = None,
    keywords_override: Optional[list[str]] = None,
    max_pages_override: Optional[int] = None,
    no_details: bool = False,
    no_notify: bool = False,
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

    try:
        config = copy.deepcopy(load_config(config_path))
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
    initial_total = len(existing_urls)

    print("=" * 76, flush=True)
    print("경력직 채용공고 다중 사이트 수집 파이프라인 (3단계)", flush=True)
    print(f"- 실행 일시          : {run_at}", flush=True)
    print(f"- 활성 플랫폼        : {', '.join(active_names)}", flush=True)
    print(f"- 검색 키워드        : {', '.join(keywords)}", flush=True)
    print(f"- 제외 키워드        : {', '.join(exclude_keywords)}", flush=True)
    print(f"- 키워드당 최대 페이지: {max_pages} (신규 공고 없으면 자동 중단)", flush=True)
    print(f"- 상세 본문 수집     : {'활성화 (신규 URL만)' if fetch_details else '비활성화'}", flush=True)
    print(f"- 기존 누적 공고 수  : {initial_total}건", flush=True)
    print("=" * 76, flush=True)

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
                filtered_jobs.append(job.to_dict())

            site_excluded += excluded_for_kw
            upsert_result = db.upsert_jobs(filtered_jobs)
            site_inserted += upsert_result["inserted"]
            site_updated += upsert_result["updated"]
            newly_inserted_jobs.extend(upsert_result.get("inserted_jobs", []))

            for job_dict in filtered_jobs:
                existing_urls.add(job_dict["url"])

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
    top_jobs = db.get_top_jobs(limit=5)

    print("\n" + "=" * 76, flush=True)
    print("수집 및 DB 저장 검증 요약", flush=True)
    print("=" * 76, flush=True)
    print(f"- 실행 이력 기록           : crawl_logs #{log_id} ({run_status})", flush=True)
    print(f"- DB 파일 경로             : {DB_PATH}", flush=True)
    print(f"- 원시 수집 건수           : {total_fetched}건", flush=True)
    print(f"- 제외 키워드 필터링 건수  : {total_excluded}건", flush=True)
    print(f"- 신규 추가 건수           : {total_inserted}건", flush=True)
    print(f"- 중복 갱신 건수           : {total_updated}건", flush=True)
    print(f"- DB 총 누적 공고 수       : {stats['total']}건 (숨김 {stats['hidden_count']}건)", flush=True)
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

    print("\n" + "=" * 76, flush=True)
    print("최근 저장 상위 5건 (data/jobs.db)", flush=True)
    print("=" * 76, flush=True)
    if top_jobs:
        table_rows = [
            [
                idx,
                job["source"] or "-",
                truncate_text(job["company"] or "-", 16),
                truncate_text(job["title"] or "-", 34),
                f"{job['career_min']}년" if job["career_min"] is not None else "NULL",
                job["position_level"] or "일반/미지정",
                "있음" if (job.get("description") or "").strip() else "-",
                job["deadline"] or "-",
            ]
            for idx, job in enumerate(top_jobs, start=1)
        ]
        headers = ["No", "플랫폼", "회사명", "공고명", "최소경력", "분류 직급", "본문", "마감일"]
        print(tabulate(table_rows, headers=headers, tablefmt="github"), flush=True)
    else:
        print("저장된 공고가 없습니다.", flush=True)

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


def main() -> None:
    args = parse_args()
    run_pipeline(
        config_path=args.config,
        sites_override=args.sites,
        keywords_override=args.keywords,
        max_pages_override=args.max_pages,
        no_details=args.no_details,
        no_notify=args.no_notify,
    )


if __name__ == "__main__":
    main()
