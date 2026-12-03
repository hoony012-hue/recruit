from __future__ import annotations

import logging
from typing import Any, Optional

from scrapers.base_scraper import BaseScraper, JobPosting

logger = logging.getLogger(__name__)


class WantedScraper(BaseScraper):
    """원티드(Wanted) 공개 JSON API 기반 경력직 채용공고 수집기.

    - 목록 검색: `/api/chaos/search/v1/position`
    - 상세 본문/근무지/마감일: `/api/v4/jobs/{id}` (DB에 없는 신규 URL에 한해 요청)
    """

    SEARCH_API_URL = "https://www.wanted.co.kr/api/chaos/search/v1/position"
    DETAIL_API_URL = "https://www.wanted.co.kr/api/v4/jobs/{job_id}"
    JOB_WEB_URL = "https://www.wanted.co.kr/wd/{job_id}"

    @property
    def source_name(self) -> str:
        return "원티드"

    def search(
        self,
        keyword: str,
        max_pages: Optional[int] = None,
        existing_urls: Optional[set[str]] = None,
        missing_description_urls: Optional[set[str]] = None,
    ) -> list[JobPosting]:
        pages_limit = max_pages if max_pages is not None else self.max_pages_per_keyword
        known_urls = existing_urls if existing_urls is not None else set()
        missing_desc = missing_description_urls if missing_description_urls is not None else set()
        results: list[JobPosting] = []

        for page in range(1, pages_limit + 1):
            offset = (page - 1) * self.page_size
            params = {
                "query": keyword,
                "country": "kr",
                "years": "-1",
                "locations": "all",
                "limit": self.page_size,
                "offset": offset,
            }
            logger.info(
                "[%s] 키워드='%s' %d/%d 페이지 요청 중...",
                self.source_name,
                keyword,
                page,
                pages_limit,
            )
            response = self.fetch(
                self.SEARCH_API_URL,
                params=params,
                extra_headers={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://www.wanted.co.kr/",
                },
            )
            payload = response.json()
            items = payload.get("data", []) or []
            if not items:
                logger.info("[%s] 키워드='%s' %d페이지 결과 없음 — 중단", self.source_name, keyword, page)
                break

            new_on_page = 0
            backfill_on_page = 0
            page_jobs: list[JobPosting] = []
            for item in items:
                job_id = item.get("id")
                if not job_id:
                    continue
                url = self.JOB_WEB_URL.format(job_id=job_id)
                is_new = url not in known_urls
                is_backfill = (not is_new) and (url in missing_desc)
                if is_new:
                    new_on_page += 1
                elif is_backfill:
                    backfill_on_page += 1

                parsed = self._parse_item(
                    item,
                    keyword,
                    url=url,
                    fetch_detail=self.needs_detail_fetch(url, known_urls, missing_desc),
                )
                if parsed is not None:
                    page_jobs.append(parsed)

            logger.info(
                "[%s] 키워드='%s' %d페이지 파싱 완료: %d건 (신규 URL %d건, 본문 보완 %d건)",
                self.source_name,
                keyword,
                page,
                len(page_jobs),
                new_on_page,
                backfill_on_page,
            )
            results.extend(page_jobs)

            if self.stop_when_no_new_jobs and known_urls and new_on_page == 0 and backfill_on_page == 0:
                logger.info(
                    "[%s] 키워드='%s' %d페이지에 신규/본문 보완 공고 없음 — 조기 중단",
                    self.source_name,
                    keyword,
                    page,
                )
                break

            has_next = bool((payload.get("links") or {}).get("next"))
            if not has_next or len(items) < self.page_size:
                break

        return results

    def _parse_item(
        self,
        item: dict[str, Any],
        matched_keyword: str,
        *,
        url: str,
        fetch_detail: bool,
    ) -> Optional[JobPosting]:
        job_id = item.get("id")
        title = self.clean_text(str(item.get("position") or ""))
        company = self.clean_text(str((item.get("company") or {}).get("name") or "미기재"))
        if not title:
            return None

        career_text = self._format_annual(item.get("annual_from"), item.get("annual_to"))
        location = ""
        deadline = "상시채용"
        description = ""

        # 제외 대상이거나 이미 DB에 있는 공고는 상세 API 호출을 생략해 속도 향상
        if self.fetch_details and fetch_detail and not self.is_excluded(title):
            detail_info = self._fetch_detail(job_id)
            location = detail_info.get("location", "")
            deadline = detail_info.get("deadline", "상시채용")
            description = detail_info.get("description", "")

        return self.normalize_job(
            url=url,
            company=company,
            title=title,
            career_text=career_text,
            matched_keyword=matched_keyword,
            location=location,
            deadline=deadline,
            description=description,
        )

    @staticmethod
    def _format_annual(annual_from: Any, annual_to: Any) -> str:
        try:
            start = int(annual_from) if annual_from is not None else None
            end = int(annual_to) if annual_to is not None else None
        except (TypeError, ValueError):
            return "경력"

        if start is None:
            return "경력"
        if start <= 0 and (end is None or end >= 99):
            return "경력무관"
        if start > 0 and (end is None or end >= 99):
            return f"경력 {start}년 이상"
        if start > 0 and end is not None:
            return f"경력 {start}~{end}년"
        if end is not None and end > 0:
            return f"신입~{end}년"
        return "경력무관"

    def _fetch_detail(self, job_id: Any) -> dict[str, str]:
        try:
            resp = self.fetch(
                self.DETAIL_API_URL.format(job_id=job_id),
                extra_headers={
                    "Accept": "application/json, text/plain, */*",
                    "Referer": self.JOB_WEB_URL.format(job_id=job_id),
                },
                is_detail=True,
            )
            job = (resp.json() or {}).get("job") or {}
            address = job.get("address") or {}
            loc_parts = [p for p in (address.get("location"), address.get("district")) if p]
            location = " ".join(loc_parts) or str(address.get("full_location") or "")

            due_time = job.get("due_time")
            deadline = str(due_time)[:10] if due_time else "상시채용"

            detail = job.get("detail") or {}
            sections: list[str] = []
            for label, field in (
                ("주요업무", "main_tasks"),
                ("자격요건", "requirements"),
                ("우대사항", "preferred_points"),
                ("포지션 소개", "intro"),
            ):
                content = (detail.get(field) or "").strip()
                if content:
                    sections.append(f"[{label}]\n{content}")

            return {
                "location": self.clean_text(location),
                "deadline": self.clean_text(deadline) or "상시채용",
                "description": "\n\n".join(sections),
            }
        except Exception as exc:
            logger.warning("[%s] 상세 조회 실패 (id=%s): %s", self.source_name, job_id, exc)
            return {"location": "", "deadline": "상시채용", "description": ""}
