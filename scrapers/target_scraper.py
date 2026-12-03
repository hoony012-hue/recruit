from __future__ import annotations

import logging
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from scrapers.base_scraper import BaseScraper, JobPosting

logger = logging.getLogger(__name__)


class SaraminScraper(BaseScraper):
    """사람인(Saramin) 공개 검색 페이지 기반 경력직 채용공고 수집기.

    - 목록 검색: `https://www.saramin.co.kr/zf_user/search/recruit` (`div.item_recruit` 파싱)
    - 상세 본문: `https://www.saramin.co.kr/zf_user/jobs/relay/view-detail` (신규 URL 한정)
    """

    BASE_URL = "https://www.saramin.co.kr"
    SEARCH_URL = "https://www.saramin.co.kr/zf_user/search/recruit"
    DETAIL_URL = "https://www.saramin.co.kr/zf_user/jobs/relay/view-detail"

    @property
    def source_name(self) -> str:
        return "사람인"

    def search(
        self,
        keyword: str,
        max_pages: Optional[int] = None,
        existing_urls: Optional[set[str]] = None,
        missing_description_urls: Optional[set[str]] = None,
    ) -> list[JobPosting]:
        """키워드에 대해 최대 max_pages 페이지까지 검색 결과를 수집."""
        pages_limit = max_pages if max_pages is not None else self.max_pages_per_keyword
        known_urls = existing_urls if existing_urls is not None else set()
        missing_desc = missing_description_urls if missing_description_urls is not None else set()
        results: list[JobPosting] = []

        for page in range(1, pages_limit + 1):
            params = {
                "searchType": "search",
                "searchword": keyword,
                "recruitPage": page,
                "recruitPageCount": self.page_size,
                "exp_cd": "2",  # 경력직 채용공고 필터
            }
            logger.info(
                "[%s] 키워드='%s' %d/%d 페이지 요청 중...",
                self.source_name,
                keyword,
                page,
                pages_limit,
            )

            response = self.fetch(
                self.SEARCH_URL,
                params=params,
                extra_headers={"Referer": self.SEARCH_URL},
            )
            page_jobs, raw_count, new_on_page, backfill_on_page = self._parse_search_page(
                response.text,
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

            if raw_count < self.page_size:
                break

        return results

    def _parse_search_page(
        self,
        html: str,
        matched_keyword: str,
        known_urls: set[str],
        missing_desc: set[str],
    ) -> tuple[list[JobPosting], int, int, int]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("div.item_recruit")
        jobs: list[JobPosting] = []
        new_count = 0
        backfill_count = 0

        for card in cards:
            parsed, is_new, is_backfill = self._parse_job_card(card, matched_keyword, known_urls, missing_desc)
            if is_new:
                new_count += 1
            elif is_backfill:
                backfill_count += 1
            if parsed is not None:
                jobs.append(parsed)

        return jobs, len(cards), new_count, backfill_count

    def _parse_job_card(
        self,
        card: Tag,
        matched_keyword: str,
        known_urls: set[str],
        missing_desc: set[str],
    ) -> tuple[Optional[JobPosting], bool, bool]:
        title_link = card.select_one("h2.job_tit a")
        if not title_link:
            return None, False, False

        title = self.clean_text(title_link.get_text())
        href = str(title_link.get("href", "")).strip()
        rec_idx, url = self._normalize_job_url(href, card.get("value"))
        if not url or not title:
            return None, False, False

        is_new = url not in known_urls
        is_backfill = (not is_new) and (url in missing_desc)

        company_el = card.select_one("strong.corp_name a") or card.select_one("strong.corp_name span")
        company = self.clean_text(company_el.get_text()) if company_el else "미기재"

        location, career_text = self._parse_conditions(card)

        deadline_el = card.select_one("div.job_date span.date")
        deadline = self.clean_text(deadline_el.get_text()) if deadline_el else "상시채용"

        sector_tags = [
            self.clean_text(el.get_text())
            for el in card.select("div.job_sector a")
        ]
        summary = ", ".join(tag for tag in sector_tags if tag)

        description = ""
        if self.needs_detail_fetch(url, known_urls, missing_desc) and rec_idx and not self.is_excluded(title):
            description = self._fetch_detail(rec_idx, url)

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
        return job, is_new, is_backfill

    def _normalize_job_url(self, href: str, card_value: Any) -> tuple[Optional[str], str]:
        """검색 파라미터를 제거한 공고 고유 URL과 rec_idx 반환."""
        rec_idx: Optional[str] = None
        if href:
            qs = parse_qs(urlparse(href).query)
            if "rec_idx" in qs and qs["rec_idx"]:
                rec_idx = qs["rec_idx"][0]

        if not rec_idx and card_value:
            rec_idx = str(card_value).strip()

        if rec_idx:
            return rec_idx, f"{self.BASE_URL}/zf_user/jobs/relay/view?rec_idx={rec_idx}"

        return None, urljoin(self.BASE_URL, href) if href else ""

    def _parse_conditions(self, card: Tag) -> tuple[str, str]:
        """div.job_condition 영역에서 근무지(location)와 경력 표기(career_text)를 분리 추출."""
        spans = [
            self.clean_text(span.get_text(" ", strip=True))
            for span in card.select("div.job_condition > span")
        ]
        spans = [text for text in spans if text]

        location = ""
        career_text = ""

        for text in spans:
            if not career_text and ("경력" in text or "신입" in text):
                career_text = text
            elif not location and not any(
                token in text for token in ("경력", "신입", "학력", "졸", "정규직", "계약직", "인턴", "만원")
            ):
                location = text

        if not location and len(spans) >= 1:
            location = spans[0]
        if not career_text and len(spans) >= 2:
            career_text = spans[1]

        return location, career_text

    def _fetch_detail(self, rec_idx: str, referer: str) -> str:
        """사람인 상세 본문(view-detail) 텍스트 추출."""
        try:
            resp = self.fetch(
                self.DETAIL_URL,
                params={
                    "rec_idx": rec_idx,
                    "rec_seq": "0",
                    "t_category": "non-service",
                    "t_content": "generic",
                },
                extra_headers={"Referer": referer},
                is_detail=True,
            )
            soup = BeautifulSoup(resp.text, "lxml")
            for tag in soup(["script", "style", "noscript", "iframe"]):
                tag.decompose()
            return soup.get_text("\n", strip=True)
        except Exception as exc:
            logger.warning("[%s] 상세 본문 조회 실패 (rec_idx=%s): %s", self.source_name, rec_idx, exc)
            return ""


def create_scraper(config: dict[str, Any], site_name: Optional[str] = None) -> BaseScraper:
    """단일 플랫폼명에 해당하는 스크래퍼 인스턴스 생성."""
    from scrapers.incruit_scraper import IncruitScraper
    from scrapers.jobkorea_scraper import JobKoreaScraper
    from scrapers.linkedin_scraper import LinkedInScraper
    from scrapers.remember_scraper import RememberScraper
    from scrapers.wanted_scraper import WantedScraper

    raw_site = site_name if site_name is not None else config.get("target_site", "사람인")
    normalized = str(raw_site).strip().lower()

    if normalized in ("사람인", "saramin"):
        return SaraminScraper(config)
    if normalized in ("원티드", "wanted"):
        return WantedScraper(config)
    if normalized in ("잡코리아", "jobkorea"):
        return JobKoreaScraper(config)
    if normalized in ("인크루트", "incruit"):
        return IncruitScraper(config)
    if normalized in ("링크드인", "linkedin"):
        return LinkedInScraper(config)
    if normalized in ("리멤버", "remember"):
        return RememberScraper(config)

    raise ValueError(
        f"지원하지 않는 플랫폼입니다: '{raw_site}'. "
        "지원 목록: '원티드', '사람인', '잡코리아', '인크루트', '링크드인', '리멤버'"
    )


def create_scrapers(
    config: dict[str, Any],
    site_names: Optional[list[str]] = None,
) -> list[BaseScraper]:
    """config.yaml의 active_sites 목록에 해당하는 스크래퍼 리스트 생성."""
    if site_names:
        sites = site_names
    else:
        sites = list(config.get("active_sites") or [])
        if not sites:
            sites = [str(config.get("target_site", "사람인"))]

    scrapers: list[BaseScraper] = []
    seen: set[str] = set()
    for site in sites:
        scraper = create_scraper(config, site_name=site)
        if scraper.source_name not in seen:
            scrapers.append(scraper)
            seen.add(scraper.source_name)
    return scrapers
