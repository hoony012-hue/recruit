from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from scrapers.base_scraper import BaseScraper, JobPosting

logger = logging.getLogger(__name__)


class JobKoreaScraper(BaseScraper):
    """잡코리아(JobKorea) 공개 검색 페이지 기반 경력직 채용공고 수집기.

    - 목록 검색: `https://www.jobkorea.co.kr/Search/` (`CardJob` 파싱)
    - 상세 본문: `https://www.jobkorea.co.kr/Recruit/GI_Read_Comt_Ifrm?Gno={gno}` (신규 URL 한정)
    """

    BASE_URL = "https://www.jobkorea.co.kr"
    SEARCH_URL = "https://www.jobkorea.co.kr/Search/"
    DETAIL_URL = "https://www.jobkorea.co.kr/Recruit/GI_Read_Comt_Ifrm"

    REGION_PREFIXES = (
        "서울", "경기", "인천", "부산", "대구", "대전", "광주", "울산",
        "세종", "강원", "충북", "충남", "전북", "전남", "경북", "경남",
        "제주", "전국", "해외",
    )

    SKIP_BADGES = {
        "스크랩", "즉시 지원", "홈페이지 지원", "오늘 뜬 따끈한 공고",
        "신입 지원 가능", "•", "·",
    }

    @property
    def source_name(self) -> str:
        return "잡코리아"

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
            params = {
                "stext": keyword,
                "tabType": "recruit",
                "Page_No": page,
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
                extra_headers={"Referer": self.BASE_URL},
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
        cards = soup.select("div[data-sentry-component='CardJob']")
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
        gi_links = card.select("a[href*='GI_Read']")
        if not gi_links:
            return None, False, False

        href = str(gi_links[0].get("href", "")).strip()
        gno, url = self._normalize_job_url(href)
        if not url:
            return None, False, False

        is_new = url not in known_urls
        is_backfill = (not is_new) and (url in missing_desc)

        non_empty_texts = [
            self.clean_text(a.get_text())
            for a in gi_links
            if self.clean_text(a.get_text())
        ]
        if not non_empty_texts:
            return None, is_new, is_backfill

        title = non_empty_texts[0]
        company = non_empty_texts[1] if len(non_empty_texts) >= 2 else "미기재"

        location, career_text, deadline, summary = self._extract_card_metadata(card, title, company)

        description = ""
        if self.needs_detail_fetch(url, known_urls, missing_desc) and gno and not self.is_excluded(title):
            description = self._fetch_detail(gno, url)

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

    def _normalize_job_url(self, href: str) -> tuple[Optional[str], str]:
        match = re.search(r"GI_Read/(\d+)", href)
        if match:
            gno = match.group(1)
            return gno, f"{self.BASE_URL}/Recruit/GI_Read/{gno}"
        return None, urljoin(self.BASE_URL, href) if href else ""

    def _extract_card_metadata(
        self,
        card: Tag,
        title: str,
        company: str,
    ) -> tuple[str, str, str, str]:
        leaf_texts: list[str] = []
        for el in card.find_all(["span", "div", "p"]):
            if el.find(["span", "div", "p"]):
                continue
            txt = self.clean_text(el.get_text())
            if not txt or txt in self.SKIP_BADGES or txt == title or txt == company:
                continue
            if txt not in leaf_texts:
                leaf_texts.append(txt)

        location = ""
        career_text = ""
        deadline = ""
        summary_parts: list[str] = []

        for txt in leaf_texts:
            if not career_text and ("경력" in txt or "신입" in txt) and "지원 가능" not in txt:
                career_text = txt
                continue
            if not location and txt.startswith(self.REGION_PREFIXES):
                location = txt
                continue
            if not deadline and (
                re.search(r"~\s*\d{1,2}/\d{1,2}", txt)
                or re.search(r"D-\d+", txt)
                or any(tok in txt for tok in ("상시채용", "채용시", "오늘마감", "내일마감", "마감"))
            ):
                deadline = txt
                continue
            if not any(tok in txt for tok in ("만원", "연봉", "월급", "복지")):
                summary_parts.append(txt)

        return location, career_text, deadline or "상시채용", ", ".join(summary_parts[:2])

    def _fetch_detail(self, gno: str, referer: str) -> str:
        try:
            resp = self.fetch(
                self.DETAIL_URL,
                params={"Gno": gno},
                extra_headers={"Referer": referer},
                is_detail=True,
            )
            soup = BeautifulSoup(resp.text, "lxml")
            for tag in soup(["script", "style", "noscript", "iframe"]):
                tag.decompose()
            return soup.get_text("\n", strip=True)
        except Exception as exc:
            logger.warning("[%s] 상세 본문 조회 실패 (Gno=%s): %s", self.source_name, gno, exc)
            return ""
