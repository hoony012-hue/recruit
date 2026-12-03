from __future__ import annotations

import logging
import random
import time
from typing import Any, Optional

import requests

from scrapers.base_scraper import BaseScraper, JobPosting

logger = logging.getLogger(__name__)


class RememberScraper(BaseScraper):
    """리멤버(Remember) 채용 공개 JSON 검색 API 기반 경력직 공고 수집기.

    - 공개 검색 API(`POST https://career-api.rememberapp.co.kr/job_postings/search`)에서
      목록과 상세 본문(주요업무/자격요건/우대사항/포지션소개)을 단일 요청으로 직접 수집
    - 서치펌/헤드헌팅 대행 공고(`organization.headhunter=True` 또는 `job_posting_type`에
      headhunter 포함)는 기업명 앞에 `[헤드헌팅]` 태그를 자동 부착
    - 요청 간 3~5초 랜덤 딜레이 및 차단/속도제한 시 안전 건너뜀 처리 적용
    """

    SEARCH_API_URL = "https://career-api.rememberapp.co.kr/job_postings/search"
    JOB_WEB_URL = "https://career.rememberapp.co.kr/job/posting/{job_id}"
    ORIGIN_URL = "https://career.rememberapp.co.kr"
    REFERER_URL = "https://career.rememberapp.co.kr/job/postings"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        # 리멤버 차단 방지를 위해 요청 간 최소 3.0 ~ 5.0초 랜덤 딜레이 적용
        self.delay_min = max(3.0, float(self.delay_min))
        self.delay_max = max(5.0, float(self.delay_max))
        if self.delay_max < self.delay_min:
            self.delay_max = self.delay_min + 2.0
        self._blocked_in_run: bool = False

    @property
    def source_name(self) -> str:
        return "리멤버"

    def search(
        self,
        keyword: str,
        max_pages: Optional[int] = None,
        existing_urls: Optional[set[str]] = None,
        missing_description_urls: Optional[set[str]] = None,
    ) -> list[JobPosting]:
        if self._blocked_in_run:
            logger.warning(
                "[%s] 이전 요청에서 차단/오류가 감지되어 키워드='%s' 수집을 건너뜁니다.",
                self.source_name,
                keyword,
            )
            return []

        pages_limit = max_pages if max_pages is not None else self.max_pages_per_keyword
        known_urls = existing_urls if existing_urls is not None else set()
        missing_desc = missing_description_urls if missing_description_urls is not None else set()
        results: list[JobPosting] = []

        for page in range(1, pages_limit + 1):
            logger.info(
                "[%s] 키워드='%s' %d/%d 페이지 공개 API 요청 중...",
                self.source_name,
                keyword,
                page,
                pages_limit,
            )
            payload = self._fetch_page(keyword=keyword, page=page)
            if payload is None:
                self._blocked_in_run = True
                logger.warning(
                    "[%s] 차단 또는 지속 오류로 인해 나머지 수집을 안전하게 건너뜁니다.",
                    self.source_name,
                )
                break

            items = payload.get("data") or []
            if not items:
                logger.info("[%s] 키워드='%s' %d페이지 결과 없음 — 중단", self.source_name, keyword, page)
                break

            new_on_page = 0
            backfill_on_page = 0
            page_jobs: list[JobPosting] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                parsed, is_new = self._parse_item(item, keyword, known_urls)
                if parsed is None:
                    continue
                if is_new:
                    new_on_page += 1
                elif parsed.url in missing_desc:
                    backfill_on_page += 1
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

            meta = payload.get("meta") or {}
            total_pages = int(meta.get("total_pages") or meta.get("total_page") or 0)
            if (total_pages and page >= total_pages) or len(items) < self.page_size:
                break

        return results

    def _fetch_page(self, *, keyword: str, page: int) -> Optional[dict[str, Any]]:
        """리멤버 공개 검색 API POST 호출 (3~5초 랜덤 딜레이 + 403/429/5xx 예외 처리)."""
        body = {
            "page": page,
            "per": self.page_size,
            "search": {
                "keywords": [keyword],
            },
        }
        headers = {
            "User-Agent": random.choice(self.USER_AGENTS),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
            "Content-Type": "application/json",
            "Origin": self.ORIGIN_URL,
            "Referer": self.REFERER_URL,
        }

        for attempt in range(1, self.max_retries + 1):
            self._random_delay(is_detail=False)
            try:
                resp = self.session.post(
                    self.SEARCH_API_URL,
                    json=body,
                    headers=headers,
                    timeout=self.timeout,
                )
                if resp.status_code == 200:
                    return resp.json()

                if resp.status_code in (403, 429, 500, 502, 503, 504):
                    if attempt < self.max_retries:
                        backoff = random.uniform(3.0, 5.0) * attempt
                        logger.warning(
                            "[%s] HTTP %s 응답 (시도 %d/%d). %.1f초 대기 후 재시도...",
                            self.source_name,
                            resp.status_code,
                            attempt,
                            self.max_retries,
                            backoff,
                        )
                        time.sleep(backoff)
                        continue
                    logger.warning("[%s] HTTP %s 지속 응답으로 수집 건너뜀", self.source_name, resp.status_code)
                    return None

                logger.warning("[%s] 예상치 못한 HTTP %s 응답", self.source_name, resp.status_code)
                return None
            except (requests.RequestException, ValueError) as exc:
                if attempt < self.max_retries:
                    backoff = random.uniform(3.0, 5.0) * attempt
                    logger.warning(
                        "[%s] 요청/파싱 오류 (시도 %d/%d): %s. %.1f초 대기 후 재시도...",
                        self.source_name,
                        attempt,
                        self.max_retries,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
                else:
                    logger.warning("[%s] 최대 재시도 초과로 건너뜀: %s", self.source_name, exc)
                    return None

        return None

    def _parse_item(
        self,
        item: dict[str, Any],
        matched_keyword: str,
        known_urls: set[str],
    ) -> tuple[Optional[JobPosting], bool]:
        job_id = item.get("id")
        title = self.clean_text(str(item.get("title") or ""))
        if not job_id or not title:
            return None, False

        url = self.JOB_WEB_URL.format(job_id=job_id)
        is_new = url not in known_urls

        org = item.get("organization") or {}
        comp_obj = item.get("company") or {}
        raw_company = self.clean_text(str(org.get("name") or comp_obj.get("name") or "미기재"))

        is_headhunting = self._is_headhunting_posting(item, org)
        if is_headhunting and "[헤드헌팅]" not in raw_company:
            company = f"[헤드헌팅] {raw_company}"
        else:
            company = raw_company

        career_text = self._format_experience(item.get("min_experience"), item.get("max_experience"))
        location = self._extract_location(item)
        deadline = self._extract_deadline(item)
        summary = self._extract_summary(item)
        description = self._extract_description(item)

        job = self.normalize_job(
            url=url,
            company=company,
            title=title,
            career_text=career_text,
            matched_keyword=matched_keyword,
            location=location,
            deadline=deadline,
            summary=summary,
            description=description,
        )
        return job, is_new

    @staticmethod
    def _is_headhunting_posting(item: dict[str, Any], org: dict[str, Any]) -> bool:
        """서치펌(헤드헌팅) 대행 공고 여부 판별."""
        if bool(org.get("headhunter")):
            return True
        posting_type = str(item.get("job_posting_type") or "").lower()
        if any(tok in posting_type for tok in ("headhunt", "search_firm", "agency")):
            return True
        account_type = str(org.get("account_type") or "").lower()
        if "headhunt" in account_type:
            return True
        return False

    @staticmethod
    def _format_experience(min_exp: Any, max_exp: Any) -> str:
        try:
            start = int(min_exp) if min_exp is not None else None
        except (TypeError, ValueError):
            start = None
        try:
            end = int(max_exp) if max_exp is not None else None
        except (TypeError, ValueError):
            end = None

        if start is None and end is None:
            return "경력무관"
        if start is not None and start <= 0 and (end is None or end <= 0):
            return "경력무관"
        if start is not None and start > 0 and end is not None and end >= start:
            return f"경력 {start}~{end}년"
        if start is not None and start > 0:
            return f"경력 {start}년 이상"
        if end is not None and end > 0:
            return f"경력 ~{end}년"
        return "경력"

    def _extract_location(self, item: dict[str, Any]) -> str:
        norm = item.get("normalized_address") or {}
        parts = [p for p in (norm.get("level1"), norm.get("level2")) if p]
        if parts:
            return self.clean_text(" ".join(str(p) for p in parts))

        addresses = item.get("addresses") or []
        if addresses and isinstance(addresses[0], dict):
            addr = addresses[0]
            fallback_parts = [p for p in (addr.get("address_level1"), addr.get("address_level2")) if p]
            if fallback_parts:
                return self.clean_text(" ".join(str(p) for p in fallback_parts))
        return ""

    @staticmethod
    def _extract_deadline(item: dict[str, Any]) -> str:
        ends_at = item.get("ends_at")
        if ends_at:
            return str(ends_at)[:10]
        return "상시채용"

    def _extract_summary(self, item: dict[str, Any]) -> str:
        tokens: list[str] = []
        for field in ("job_role", "job_rank_category"):
            val = self.clean_text(str(item.get(field) or ""))
            if val:
                tokens.append(val)

        if bool(item.get("leader_position")) and not any(t in " ".join(tokens) for t in ("팀장", "리더", "임원")):
            tokens.append("리더")

        for cat in item.get("job_categories") or []:
            if isinstance(cat, dict):
                lvl2 = self.clean_text(str(cat.get("level2") or ""))
                if lvl2 and lvl2 not in tokens:
                    tokens.append(lvl2)

        return ", ".join(tokens)

    @staticmethod
    def _extract_description(item: dict[str, Any]) -> str:
        sections: list[str] = []
        for label, field in (
            ("주요업무", "job_description"),
            ("자격요건", "qualifications"),
            ("우대사항", "preferred_qualifications"),
            ("포지션 소개", "introduction"),
        ):
            content = str(item.get(field) or "").strip()
            if content:
                sections.append(f"[{label}]\n{content}")
        return "\n\n".join(sections)
