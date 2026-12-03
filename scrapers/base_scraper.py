from __future__ import annotations

import logging
import random
import re
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)


@dataclass
class JobPosting:
    """정규화된 채용공고 데이터 모델 (jobs 테이블 스키마와 1:1 매핑)."""

    url: str
    source: str
    company: str
    title: str
    career_text: str
    career_min: Optional[int]
    position_level: str
    matched_keyword: str
    location: str
    deadline: str
    collected_at: str
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BaseScraper(ABC):
    """채용 사이트 스크래퍼 공통 베이스 클래스.

    - 공통 HTTP 요청 헤더 및 User-Agent 로테이션
    - 요청 간 랜덤 딜레이(목록 2~4초, 상세 0.8~1.8초)
    - HTTP/네트워크 오류 자동 재시도 로직
    - 제목 + 본문(description) 기반 경력 연수 추출 및 직급 분류 정규화 인터페이스
    """

    USER_AGENTS: list[str] = [
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0"
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    ]

    DEFAULT_POSITION_LEVEL: str = "일반/미지정"

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        crawl_opts = config.get("crawl_options", {})
        self.max_pages_per_keyword: int = int(crawl_opts.get("max_pages_per_keyword", 10))
        self.stop_when_no_new_jobs: bool = bool(crawl_opts.get("stop_when_no_new_jobs", True))
        self.fetch_details: bool = bool(crawl_opts.get("fetch_details", True))
        self.max_detail_chars: int = int(crawl_opts.get("max_detail_chars", 2500))
        self.delay_min: float = float(crawl_opts.get("delay_min", 2.0))
        self.delay_max: float = float(crawl_opts.get("delay_max", 4.0))
        self.detail_delay_min: float = float(crawl_opts.get("detail_delay_min", 0.8))
        self.detail_delay_max: float = float(crawl_opts.get("detail_delay_max", 1.8))
        self.page_size: int = int(crawl_opts.get("page_size", 20))
        self.timeout: int = int(crawl_opts.get("timeout", 15))
        self.max_retries: int = int(crawl_opts.get("max_retries", 3))

        self.exclude_keywords: list[str] = list(config.get("exclude_keywords", []))
        self.position_rules: dict[str, list[str]] = dict(config.get("position_rules", {}))
        self.min_career_years: int = int(config.get("min_career_years", 0))

        self._has_requested: bool = False
        self.session: requests.Session = self._build_session()

    @property
    @abstractmethod
    def source_name(self) -> str:
        """채용 플랫폼명 반환 (예: '사람인', '원티드', '잡코리아')."""

    @abstractmethod
    def search(
        self,
        keyword: str,
        max_pages: Optional[int] = None,
        existing_urls: Optional[set[str]] = None,
        missing_description_urls: Optional[set[str]] = None,
    ) -> list[JobPosting]:
        """키워드 기반 채용공고 검색 및 정규화된 JobPosting 리스트 반환.

        - existing_urls에 없는 신규 공고와 missing_description_urls에 포함된 본문 누락 공고에 대해
          상세 본문 수집을 수행한다.
        - stop_when_no_new_jobs=True일 때 신규 및 본문 보완 대상이 모두 0건이면 조기 중단한다.
        """

    def needs_detail_fetch(
        self,
        url: str,
        known_urls: set[str],
        missing_desc_urls: set[str],
    ) -> bool:
        """신규 URL이거나 기존 DB에 본문이 누락된 URL이면 상세 수집 대상으로 판정."""
        if not self.fetch_details or not url:
            return False
        return (url not in known_urls) or (url in missing_desc_urls)

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry_strategy = Retry(
            total=self.max_retries,
            backoff_factor=1.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(self._build_headers())
        return session

    def _build_headers(self) -> dict[str, str]:
        return {
            "User-Agent": random.choice(self.USER_AGENTS),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "application/json;q=0.8,*/*;q=0.7"
            ),
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }

    def _random_delay(self, is_detail: bool = False) -> None:
        """차단 방지를 위해 요청 간 랜덤 딜레이를 적용."""
        if not self._has_requested:
            self._has_requested = True
            return
        low = self.detail_delay_min if is_detail else self.delay_min
        high = self.detail_delay_max if is_detail else self.delay_max
        delay = random.uniform(low, high)
        logger.debug("Sleeping %.2f seconds (detail=%s)...", delay, is_detail)
        time.sleep(delay)

    def fetch(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
        is_detail: bool = False,
    ) -> requests.Response:
        """랜덤 딜레이 및 재시도 로직이 적용된 HTTP GET 요청."""
        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            self._random_delay(is_detail=is_detail)
            headers = self._build_headers()
            if extra_headers:
                headers.update(extra_headers)
            try:
                response = self.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
                if response.status_code == 200:
                    return response
                if response.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    backoff = 2.0 * attempt
                    logger.warning(
                        "HTTP %s for %s (attempt %d/%d). Retrying in %.1fs...",
                        response.status_code,
                        url,
                        attempt,
                        self.max_retries,
                        backoff,
                    )
                    time.sleep(backoff)
                    continue
                response.raise_for_status()
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_retries:
                    backoff = 2.0 * attempt
                    logger.warning(
                        "Request error for %s (attempt %d/%d): %s. Retrying in %.1fs...",
                        url,
                        attempt,
                        self.max_retries,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
                else:
                    raise

        if last_error:
            raise last_error
        raise RuntimeError(f"Failed to fetch {url}")

    @staticmethod
    def clean_text(text: Optional[str]) -> str:
        """연속 공백 및 개행 문자를 단일 공백으로 정리."""
        if not text:
            return ""
        return re.sub(r"\s+", " ", text).strip()

    def truncate_description(self, text: str) -> str:
        """상세 본문 공백 정리 및 최대 길이 제한."""
        if not text:
            return ""
        # 줄바꿈은 유지하되 과도한 빈 줄/공백만 정리
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
        cleaned = "\n".join(line for line in lines if line)
        if len(cleaned) <= self.max_detail_chars:
            return cleaned
        return cleaned[: self.max_detail_chars].rstrip() + "..."

    @staticmethod
    def extract_career_min(career_text: str, description: str = "", title: str = "") -> Optional[int]:
        """원본 경력 표기 및 본문/제목에서 최소 요구 경력 연수(정수)를 정규표현식으로 추출.

        1) career_text 우선 추출 (예: "경력 5~10년" -> 5, "경력 7년 이상" -> 7, "경력10년↑" -> 10)
        2) career_text에서 추출 불가 시 제목/상세 본문의 명시적 경력 요건 패턴에서 보조 추출
        """
        def _parse_direct(text: str) -> Optional[int]:
            if not text:
                return None
            # 범위 패턴 우선 (예: "경력 5~10년", "5 ~ 15년", "5-10년")
            range_match = re.search(r"(\d{1,2})\s*[~\-]\s*\d{1,2}\s*년", text)
            if range_match:
                years = int(range_match.group(1))
                if 1 <= years <= 40:
                    return years

            # 단일 연수/이상 패턴 (단, "1년 미만" 제외)
            min_match = re.search(
                r"(\d{1,2})\s*년(?:\s*차)?(?!\s*미만)(?:\s*(?:이상|↑|\+|초과))?",
                text,
            )
            if min_match:
                years = int(min_match.group(1))
                if 1 <= years <= 40:
                    return years
            return None

        # 1차: 원본 경력 표기
        direct = _parse_direct((career_text or "").strip())
        if direct is not None:
            return direct

        # 2차: 제목 및 본문의 명시적 경력 문맥에서 보조 추출
        for extra in (title or "", description or ""):
            if not extra:
                continue
            contextual_patterns = [
                r"경력\s*[:：]?\s*(\d{1,2})\s*[~\-]\s*\d{1,2}\s*년",
                r"경력\s*[:：]?\s*(\d{1,2})\s*년\s*(?:이상|↑|\+|차)",
                r"(?:관련|유관|실무|해당|동종)[^\n]{0,12}?(\d{1,2})\s*년\s*(?:이상|↑|\+)",
                r"(\d{1,2})\s*년\s*(?:이상|↑|\+)(?:의)?\s*(?:유관|관련|실무|직무)?\s*경력",
                r"\(\s*(\d{1,2})\s*년\s*(?:이상|↑|\+)\s*\)",
            ]
            for pat in contextual_patterns:
                m = re.search(pat, extra)
                if m:
                    years = int(m.group(1))
                    if 1 <= years <= 40:
                        return years

        return None

    # 한국어 직급 오탐 방지용 정규식 예외 (예: 주차장/내부장비 등)
    KOREAN_BOUNDARY_PATTERNS: dict[str, str] = {
        "차장": r"(?<![주세승하정열폐])차장",
        "부장": r"(?<![내외일전세하상])부장",
    }

    def _match_position_rules(self, text: str) -> Optional[str]:
        if not text:
            return None
        text_lower = text.lower()
        for level, keywords in self.position_rules.items():
            for kw in keywords:
                if not kw:
                    continue
                if kw.isascii():
                    if len(kw) <= 3:
                        pattern = rf"(?<![A-Za-z]){re.escape(kw)}(?![A-Za-z])"
                    else:
                        pattern = rf"(?<![A-Za-z]){re.escape(kw)}"
                    if re.search(pattern, text, re.IGNORECASE):
                        return level
                elif kw in self.KOREAN_BOUNDARY_PATTERNS:
                    if re.search(self.KOREAN_BOUNDARY_PATTERNS[kw], text):
                        return level
                else:
                    if kw.lower() in text_lower:
                        return level
        return None

    # 본문 직급 탐색 시 타 부서/상급자 지칭 문맥(오분류 유발 라인) 제외 키워드
    DESC_POSITION_EXCLUDE_TOKENS: tuple[str, ...] = (
        "면접",
        "전형",
        "협업",
        "보고",
        "유관부서",
        "유관 부서",
        "파트너",
        "소통",
        "커뮤니케이션",
        "협의",
    )

    def classify_position_level(
        self,
        title: str,
        summary: str = "",
        description: str = "",
    ) -> str:
        """공고 제목, 요약 태그, 상세 본문에서 position_rules에 따라 직급 분류.

        1) 제목 + 요약 우선 매칭
        2) 미매칭 시 상세 본문에서 모집 직급/포지션 문맥 라인 탐색
           (단, '면접', '협업', '보고', '유관부서', '파트너' 등 오분류 문맥 라인 제외)
        3) 매칭 없으면 '일반/미지정' 반환
        """
        primary = f"{title or ''} {summary or ''}".strip()
        matched = self._match_position_rules(primary)
        if matched:
            return matched

        if description:
            relevant_lines = [
                line
                for line in description.splitlines()
                if not any(excl in line for excl in self.DESC_POSITION_EXCLUDE_TOKENS)
                and any(
                    hint in line
                    for hint in (
                        "모집", "직급", "직책", "직위", "포지션", "자격", "역할",
                        "담당", "리드", "팀장", "임원", "차장", "부장", "수석", "책임",
                    )
                )
            ]
            candidate_text = "\n".join(relevant_lines[:15]) if relevant_lines else ""
            matched_desc = self._match_position_rules(candidate_text)
            if matched_desc:
                return matched_desc

        return self.DEFAULT_POSITION_LEVEL

    def is_excluded(self, title: str) -> bool:
        """제목에 제외 키워드(exclude_keywords)가 포함되어 있는지 판별."""
        if not title:
            return False
        title_lower = title.lower()
        return any(kw.lower() in title_lower for kw in self.exclude_keywords if kw)

    def normalize_job(
        self,
        *,
        url: str,
        company: str,
        title: str,
        career_text: str,
        matched_keyword: str,
        location: str = "",
        deadline: str = "",
        summary: str = "",
        description: str = "",
    ) -> JobPosting:
        """사이트별 원시 파싱 데이터를 공통 JobPosting 스키마로 정규화."""
        cleaned_title = self.clean_text(title)
        cleaned_company = self.clean_text(company)
        cleaned_career = self.clean_text(career_text)
        cleaned_location = self.clean_text(location)
        cleaned_deadline = self.clean_text(deadline) or "상시채용"
        cleaned_summary = self.clean_text(summary)
        cleaned_desc = self.truncate_description(description)

        return JobPosting(
            url=url.strip(),
            source=self.source_name,
            company=cleaned_company,
            title=cleaned_title,
            career_text=cleaned_career,
            career_min=self.extract_career_min(cleaned_career, cleaned_desc, cleaned_title),
            position_level=self.classify_position_level(cleaned_title, cleaned_summary, cleaned_desc),
            matched_keyword=matched_keyword,
            location=cleaned_location,
            deadline=cleaned_deadline,
            collected_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            description=cleaned_desc,
        )
