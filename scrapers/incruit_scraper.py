from __future__ import annotations

import logging
import re
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from scrapers.base_scraper import BaseScraper, JobPosting

logger = logging.getLogger(__name__)


class IncruitScraper(BaseScraper):
    """인크루트(Incruit) 공개 검색 페이지 및 상세 본문 수집기.

    - 목록 검색: `https://search.incruit.com/list/search.asp` (`ul.c_row` 파싱, CP949/EUC-KR 대응)
    - 상세 본문: `https://job.incruit.com/jobdb_info/jobpost.asp?job={job_id}` 및
      내부 본문 iframe(`jobpostcont.asp`)에서 주요업무/자격요건 추출 (신규 또는 본문 누락 공고 한정)
    """

    BASE_URL = "https://job.incruit.com"
    SEARCH_URL = "https://search.incruit.com/list/search.asp"
    DETAIL_URL = "https://job.incruit.com/jobdb_info/jobpost.asp"
    INCRUIT_PAGE_SIZE = 30

    REGION_PREFIXES = (
        "서울", "경기", "인천", "부산", "대구", "대전", "광주", "울산",
        "세종", "강원", "충북", "충남", "전북", "전남", "경북", "경남",
        "제주", "전국", "해외",
    )

    @property
    def source_name(self) -> str:
        return "인크루트"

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
            startno = (page - 1) * self.INCRUIT_PAGE_SIZE
            params = {
                "col": "job",
                "kw": keyword,
                "startno": startno,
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
                extra_headers={"Referer": "https://search.incruit.com/"},
            )
            html_text = self._decode_response(response)
            page_jobs, raw_count, new_on_page, backfill_on_page = self._parse_search_page(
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

            if raw_count < self.INCRUIT_PAGE_SIZE:
                break

        return results

    @staticmethod
    def _decode_response(response: Any) -> str:
        """인크루트 EUC-KR/CP949 및 UTF-8 응답 인코딩 안전 디코딩."""
        raw_bytes: bytes = response.content
        head = raw_bytes[:1500].lower()
        if b"euc-kr" in head or b"ks_c_5601" in head or b"cp949" in head:
            return raw_bytes.decode("cp949", errors="replace")
        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return raw_bytes.decode("cp949", errors="replace")

    def _parse_search_page(
        self,
        html_text: str,
        matched_keyword: str,
        known_urls: set[str],
        missing_desc: set[str],
    ) -> tuple[list[JobPosting], int, int, int]:
        soup = BeautifulSoup(html_text, "lxml")
        rows = soup.select("ul.c_row")
        jobs: list[JobPosting] = []
        valid_cards = 0
        new_count = 0
        backfill_count = 0

        for row in rows:
            parsed, is_new, is_backfill = self._parse_job_row(row, matched_keyword, known_urls, missing_desc)
            if parsed is None:
                continue
            valid_cards += 1
            if is_new:
                new_count += 1
            elif is_backfill:
                backfill_count += 1
            jobs.append(parsed)

        return jobs, valid_cards, new_count, backfill_count

    def _parse_job_row(
        self,
        row: Tag,
        matched_keyword: str,
        known_urls: set[str],
        missing_desc: set[str],
    ) -> tuple[Optional[JobPosting], bool, bool]:
        title_link = row.select_one(".cell_mid .cl_top a[href*='jobpost.asp']") or row.select_one(
            "a[href*='jobpost.asp']"
        )
        if not title_link:
            return None, False, False

        title = self.clean_text(title_link.get_text())
        href = str(title_link.get("href", "")).strip()
        job_id, url = self._normalize_job_url(href)
        if not url or not title:
            return None, False, False

        is_new = url not in known_urls
        is_backfill = (not is_new) and (url in missing_desc)

        company_el = (
            row.select_one(".cell_first .cl_top a.cpname")
            or row.select_one(".cell_first .cl_top a")
            or row.select_one(".cell_first a")
        )
        company = self.clean_text(company_el.get_text()) if company_el else "미기재"

        location, career_text = self._extract_conditions(row)
        deadline = self._extract_deadline(row)

        btm_spans = [
            self.clean_text(s.get_text())
            for s in row.select(".cell_mid .cl_btm span")
            if self.clean_text(s.get_text())
        ]
        summary = ", ".join(btm_spans)

        description = ""
        if self.needs_detail_fetch(url, known_urls, missing_desc) and job_id and not self.is_excluded(title):
            description = self._fetch_detail(job_id, url)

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
        """트래킹 파라미터(`src=...`)를 제거한 인크루트 공고 고유 job_id 및 URL 반환."""
        if not href:
            return None, ""
        full_url = urljoin(self.BASE_URL, href)
        parsed = urlparse(full_url)
        qs = parse_qs(parsed.query)
        job_id = qs.get("job", [None])[0]
        if job_id:
            return job_id, f"{self.BASE_URL}/jobdb_info/jobpost.asp?job={job_id}"
        return None, full_url

    def _fetch_detail(self, job_id: str, referer: str) -> str:
        """인크루트 상세 페이지 및 내부 본문 iframe(`jobpostcont.asp`)에서 주요업무/자격요건 추출."""
        try:
            resp = self.fetch(
                self.DETAIL_URL,
                params={"job": job_id},
                extra_headers={"Referer": "https://search.incruit.com/"},
                is_detail=True,
            )
            html_text = self._decode_response(resp)
            soup = BeautifulSoup(html_text, "lxml")

            # 인크루트 상세 본문은 대부분 jobpostcont.asp iframe 내부에 로드됨
            iframe = soup.select_one("iframe[src*='jobpostcont']") or soup.select_one("iframe[src*='jobpost']")
            if iframe and iframe.get("src"):
                iframe_url = urljoin(self.BASE_URL, str(iframe["src"]).strip())
                iframe_resp = self.fetch(
                    iframe_url,
                    extra_headers={"Referer": referer},
                    is_detail=True,
                )
                iframe_html = self._decode_response(iframe_resp)
                iframe_soup = BeautifulSoup(iframe_html, "lxml")
                for tag in iframe_soup(["script", "style", "noscript", "iframe"]):
                    tag.decompose()
                iframe_text = iframe_soup.get_text("\n", strip=True)
                if iframe_text and len(iframe_text) >= 40:
                    return iframe_text

            # iframe이 없거나 본문이 비어 있으면 메인 상세 페이지 본문 영역에서 직접 추출
            for tag in soup(["script", "style", "noscript", "iframe", "header", "footer", "nav"]):
                tag.decompose()
            container = (
                soup.select_one("div.jobpost_view")
                or soup.select_one("div#job_view_wrap")
                or soup.select_one("div.view_content")
                or soup.select_one("main")
            )
            if container:
                return container.get_text("\n", strip=True)
            return soup.get_text("\n", strip=True)
        except Exception as exc:
            logger.warning("[%s] 상세 본문 조회 실패 (job=%s): %s", self.source_name, job_id, exc)
            return ""

    def _extract_conditions(self, row: Tag) -> tuple[str, str]:
        """`.cell_mid .cl_md` 영역에서 근무지(location)와 경력 조건(career_text) 추출."""
        spans = [
            self.clean_text(s.get_text())
            for s in row.select(".cell_mid .cl_md span")
            if self.clean_text(s.get_text())
        ]
        if not spans:
            spans = [
                self.clean_text(s.get_text())
                for s in row.select(".cell_mid span")
                if self.clean_text(s.get_text())
            ]

        location = ""
        career_text = ""

        for txt in spans:
            if not career_text and ("경력" in txt or "신입" in txt):
                career_text = txt
                continue
            if not location and (
                txt.startswith(self.REGION_PREFIXES)
                or any(tok in txt for tok in ("구", "시", "군", "전지역"))
            ) and not any(tok in txt for tok in ("경력", "신입", "정규직", "계약직", "졸", "학사", "석사", "박사")):
                location = txt

        if not location and spans:
            first = spans[0]
            if not any(tok in first for tok in ("경력", "신입")):
                location = first

        return location, career_text

    def _extract_deadline(self, row: Tag) -> str:
        """`.cell_last` 영역에서 마감일 표기 추출 (예: '~12.23 (수)', '상시채용')."""
        candidates = [
            self.clean_text(s.get_text())
            for s in row.select(".cell_last .cl_btm span, .cell_last span")
            if self.clean_text(s.get_text())
        ]
        for txt in candidates:
            if "등록" in txt or "수정" in txt:
                continue
            if (
                re.search(r"~\s*\d{1,2}[./]\d{1,2}", txt)
                or any(tok in txt for tok in ("상시", "채용시", "마감", "오늘", "내일", "D-"))
            ):
                return txt
        return "상시채용"
