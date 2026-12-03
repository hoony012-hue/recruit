from __future__ import annotations

import logging
import random
import re
import time
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

from scrapers.base_scraper import BaseScraper, JobPosting

logger = logging.getLogger(__name__)


class LinkedInScraper(BaseScraper):
    """링크드인(LinkedIn) 비로그인 공개 채용 검색 및 선택적 상세 본문 수집기.

    - 계정 정지 방지를 위해 로그인/쿠키 인증을 일체 사용하지 않음
    - 공개 게스트 API(`/jobs-guest/jobs/api/seeMoreJobPostings/search`) 우선 호출,
      1페이지 속도 제한 시 공개 검색 페이지(`/jobs/search`)로 자동 폴백
    - 429 방지를 위해 요청 간 4~6초 랜덤 딜레이 강제 적용
    - 상세 본문(`/jobs-guest/jobs/api/jobPosting/{job_id}`)은 제목/1차 분류에서 직급 또는
      핵심 키워드가 매칭된 신규(또는 본문 누락) 공고에 한해 선별 조회하며,
      429/403 발생 시 상세 조회만 즉시 중단하고 기존 목록 데이터는 안전하게 보존함
    """

    GUEST_SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    PUBLIC_SEARCH_URL = "https://www.linkedin.com/jobs/search"
    GUEST_DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
    CANONICAL_JOB_URL = "https://www.linkedin.com/jobs/view/{job_id}/"
    DEFAULT_LOCATION = "South Korea"
    GUEST_PAGE_SIZE = 10

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        # 링크드인 429 방지를 위해 최소 4.0 ~ 6.0초의 넉넉한 랜덤 딜레이 강제 적용
        self.delay_min = max(4.0, float(self.delay_min))
        self.delay_max = max(6.0, float(self.delay_max))
        if self.delay_max < self.delay_min:
            self.delay_max = self.delay_min + 2.0
        self._blocked_in_run: bool = False
        self._detail_blocked_in_run: bool = False
        self._priority_keywords: list[str] = self._collect_priority_keywords(config)

    @staticmethod
    def _collect_priority_keywords(config: dict[str, Any]) -> list[str]:
        """상세 본문 선별 조회 여부를 결정할 핵심 키워드 목록 수집."""
        kws: list[str] = []
        scoring = config.get("scoring_rules") or {}
        kw_cfg = scoring.get("keyword_weights") or {}
        if isinstance(kw_cfg, dict):
            for group_name in ("high_priority", "general_interest"):
                grp = kw_cfg.get(group_name)
                if isinstance(grp, dict):
                    kws.extend(str(k).strip() for k in (grp.get("keywords") or []) if str(k).strip())
        kws.extend(str(k).strip() for k in (config.get("search_keywords") or []) if str(k).strip())
        # 중복 제거
        seen: set[str] = set()
        unique: list[str] = []
        for k in kws:
            if k.lower() not in seen:
                unique.append(k)
                seen.add(k.lower())
        return unique

    @property
    def source_name(self) -> str:
        return "링크드인"

    def search(
        self,
        keyword: str,
        max_pages: Optional[int] = None,
        existing_urls: Optional[set[str]] = None,
        missing_description_urls: Optional[set[str]] = None,
    ) -> list[JobPosting]:
        if self._blocked_in_run:
            logger.warning(
                "[%s] 이전 요청에서 차단/속도 제한이 감지되어 키워드='%s' 수집을 건너뜁니다.",
                self.source_name,
                keyword,
            )
            return []

        pages_limit = max_pages if max_pages is not None else self.max_pages_per_keyword
        known_urls = existing_urls if existing_urls is not None else set()
        missing_desc = missing_description_urls if missing_description_urls is not None else set()
        results: list[JobPosting] = []

        for page in range(1, pages_limit + 1):
            start = (page - 1) * self.GUEST_PAGE_SIZE
            logger.info(
                "[%s] 키워드='%s' %d/%d 페이지 공개 검색 요청 중 (location=%s)...",
                self.source_name,
                keyword,
                page,
                pages_limit,
                self.DEFAULT_LOCATION,
            )

            html_text = self._fetch_search_html(keyword=keyword, start=start, page=page)
            if html_text is None:
                self._blocked_in_run = True
                logger.warning(
                    "[%s] 속도 제한 또는 차단 응답으로 인해 나머지 수집을 안전하게 건너뜁니다.",
                    self.source_name,
                )
                break

            page_jobs, raw_count, new_on_page, backfill_on_page = self._parse_search_html(
                html_text,
                keyword,
                known_urls,
                missing_desc,
            )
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

            if raw_count == 0:
                break

            if self.stop_when_no_new_jobs and known_urls and new_on_page == 0 and backfill_on_page == 0:
                logger.info(
                    "[%s] 키워드='%s' %d페이지에 신규/본문 보완 공고 없음 — 조기 중단",
                    self.source_name,
                    keyword,
                    page,
                )
                break

            if page == 1 and raw_count > self.GUEST_PAGE_SIZE:
                break

            if raw_count < self.GUEST_PAGE_SIZE:
                break

        return results

    def _fetch_search_html(self, *, keyword: str, start: int, page: int) -> Optional[str]:
        """비로그인 게스트 API 요청 + 429 백오프 재시도 + 1페이지 공개 URL 폴백."""
        endpoints: list[tuple[str, dict[str, Any]]] = [
            (
                self.GUEST_SEARCH_URL,
                {
                    "keywords": keyword,
                    "location": self.DEFAULT_LOCATION,
                    "start": start,
                },
            )
        ]
        if page == 1:
            endpoints.append(
                (
                    self.PUBLIC_SEARCH_URL,
                    {
                        "keywords": keyword,
                        "location": self.DEFAULT_LOCATION,
                        "start": 0,
                    },
                )
            )

        for ep_idx, (url, params) in enumerate(endpoints):
            attempts = 2 if ep_idx == 0 else 1
            for attempt in range(1, attempts + 1):
                self._random_delay(is_detail=False)
                headers = {
                    "User-Agent": random.choice(self.USER_AGENTS),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                    "Cache-Control": "no-cache",
                }
                try:
                    resp = requests.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=self.timeout,
                    )
                    if resp.status_code == 200 and resp.text.strip():
                        return resp.text

                    if resp.status_code in (429, 403, 999):
                        wait_sec = random.uniform(4.5, 6.5) * attempt
                        logger.warning(
                            "[%s] HTTP %s 응답 (%s, 시도 %d/%d). %.1f초 대기 후 재시도/폴백...",
                            self.source_name,
                            resp.status_code,
                            urlparse(url).path,
                            attempt,
                            attempts,
                            wait_sec,
                        )
                        time.sleep(wait_sec)
                        continue

                    logger.warning("[%s] 예상치 못한 HTTP %s 응답 (%s)", self.source_name, resp.status_code, url)
                except requests.RequestException as exc:
                    wait_sec = random.uniform(4.0, 6.0)
                    logger.warning(
                        "[%s] 네트워크 오류 (%s, 시도 %d/%d): %s. %.1f초 대기...",
                        self.source_name,
                        urlparse(url).path,
                        attempt,
                        attempts,
                        exc,
                        wait_sec,
                    )
                    time.sleep(wait_sec)

        return None

    def _is_detail_worthy(self, title: str) -> bool:
        """제목 1차 분류에서 핵심 직급 또는 주요 키워드가 매칭된 공고인지 판별."""
        if self.classify_position_level(title) != self.DEFAULT_POSITION_LEVEL:
            return True
        title_lower = title.lower()
        for kw in self._priority_keywords:
            if kw.isascii():
                if re.search(rf"(?<![A-Za-z]){re.escape(kw)}(?![A-Za-z])", title, re.IGNORECASE):
                    return True
            elif kw.lower() in title_lower:
                return True
        return False

    def _fetch_detail(self, job_id: str) -> str:
        """링크드인 비로그인 게스트 상세 API 조회 (4~6초 딜레이, 429/403 시 상세 조회만 즉시 중단)."""
        if self._detail_blocked_in_run or not job_id:
            return ""

        self._random_delay(is_detail=False)  # 4~6초 랜덤 딜레이 적용
        url = self.GUEST_DETAIL_URL.format(job_id=job_id)
        headers = {
            "User-Agent": random.choice(self.USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
            "Cache-Control": "no-cache",
        }
        try:
            resp = requests.get(url, headers=headers, timeout=self.timeout)
            if resp.status_code in (429, 403, 999):
                self._detail_blocked_in_run = True
                logger.warning(
                    "[%s] 상세 조회 HTTP %s 응답(job_id=%s) — 상세 수집만 중단하고 목록 데이터는 안전 보존합니다.",
                    self.source_name,
                    resp.status_code,
                    job_id,
                )
                return ""
            if resp.status_code != 200 or not resp.text.strip():
                return ""

            soup = BeautifulSoup(resp.text, "lxml")
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()

            sections: list[str] = []
            markup = soup.select_one("div.show-more-less-html__markup") or soup.select_one("div.description__text")
            if markup:
                body_text = markup.get_text("\n", strip=True)
                if body_text:
                    sections.append(body_text)

            criteria_items = [
                self.clean_text(li.get_text(" ", strip=True))
                for li in soup.select("ul.description__job-criteria-list li")
                if self.clean_text(li.get_text(" ", strip=True))
            ]
            if criteria_items:
                sections.append("[채용 조건]\n" + " · ".join(criteria_items))

            return "\n\n".join(sections)
        except requests.RequestException as exc:
            logger.warning("[%s] 상세 조회 네트워크 오류(job_id=%s): %s", self.source_name, job_id, exc)
            return ""

    def _parse_search_html(
        self,
        html_text: str,
        matched_keyword: str,
        known_urls: set[str],
        missing_desc: set[str],
    ) -> tuple[list[JobPosting], int, int, int]:
        soup = BeautifulSoup(html_text, "lxml")
        cards = soup.select("div.base-search-card, div.job-search-card")
        if not cards:
            cards = soup.select("li")

        jobs: list[JobPosting] = []
        seen_urls: set[str] = set()
        valid_cards = 0
        new_count = 0
        backfill_count = 0

        for card in cards:
            parsed, is_new, is_backfill = self._parse_card(card, matched_keyword, known_urls, missing_desc)
            if parsed is None or parsed.url in seen_urls:
                continue
            seen_urls.add(parsed.url)
            valid_cards += 1
            if is_new:
                new_count += 1
            elif is_backfill:
                backfill_count += 1
            jobs.append(parsed)

        return jobs, valid_cards, new_count, backfill_count

    def _parse_card(
        self,
        card: Tag,
        matched_keyword: str,
        known_urls: set[str],
        missing_desc: set[str],
    ) -> tuple[Optional[JobPosting], bool, bool]:
        title_el = card.select_one("h3.base-search-card__title")
        link_el = card.select_one("a.base-card__full-link") or card.select_one("a[href*='/jobs/view/']")
        if not title_el or not link_el:
            return None, False, False

        title = self.clean_text(title_el.get_text())
        href = str(link_el.get("href", "")).strip()
        entity_urn = str(card.get("data-entity-urn") or "")
        job_id, url = self._normalize_job_url(href, entity_urn)
        if not title or not url:
            return None, False, False

        if title.replace("*", "").strip() == "":
            return None, False, False

        is_new = url not in known_urls
        is_backfill = (not is_new) and (url in missing_desc)

        company_el = card.select_one("h4.base-search-card__subtitle a") or card.select_one(
            "h4.base-search-card__subtitle"
        )
        company = self.clean_text(company_el.get_text()) if company_el else "미기재"
        if company.replace("*", "").strip() == "":
            company = "미기재"

        loc_el = card.select_one("span.job-search-card__location")
        location = self.clean_text(loc_el.get_text()) if loc_el else self.DEFAULT_LOCATION

        time_el = card.select_one("time")
        posted_dt = str(time_el.get("datetime") or "").strip() if time_el else ""
        posted_txt = self.clean_text(time_el.get_text()) if time_el else ""
        if posted_dt:
            deadline = f"게시일 {posted_dt[:10]}"
        elif posted_txt:
            deadline = f"게시일 ({posted_txt})"
        else:
            deadline = "상시채용"

        career_text = self._infer_career_text(title)

        description = ""
        if (
            not self._detail_blocked_in_run
            and self.needs_detail_fetch(url, known_urls, missing_desc)
            and job_id
            and not self.is_excluded(title)
            and self._is_detail_worthy(title)
        ):
            description = self._fetch_detail(job_id)

        job = self.normalize_job(
            url=url,
            company=company,
            title=title,
            career_text=career_text,
            matched_keyword=matched_keyword,
            location=location,
            deadline=deadline,
            description=description,
        )
        return job, is_new, is_backfill

    def _normalize_job_url(self, href: str, entity_urn: str = "") -> tuple[Optional[str], str]:
        """링크드인 공고 고유 ID 추출 및 `https://www.linkedin.com/jobs/view/{id}/` 정규화."""
        job_id: Optional[str] = None

        urn_match = re.search(r"jobPosting:(\d+)", entity_urn)
        if urn_match:
            job_id = urn_match.group(1)

        if not job_id and href:
            path = urlparse(href).path
            id_match = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
            if id_match:
                job_id = id_match.group(1)

        if job_id:
            return job_id, self.CANONICAL_JOB_URL.format(job_id=job_id)

        if href:
            clean_href = urljoin("https://www.linkedin.com", href).split("?")[0]
            return None, clean_href
        return None, ""

    @staticmethod
    def _infer_career_text(title: str) -> str:
        if not title:
            return "경력 (링크드인)"
        m_ko = re.search(r"(\d{1,2}\s*[~\-]\s*\d{1,2}\s*년|\d{1,2}\s*년\s*(?:이상|↑|\+))", title)
        if m_ko:
            return f"경력 {m_ko.group(1)}"
        m_en = re.search(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)", title, re.IGNORECASE)
        if m_en:
            return f"경력 {m_en.group(1)}년 이상"
        return "경력 (링크드인)"
