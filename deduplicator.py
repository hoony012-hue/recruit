from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Optional

from dashboard_utils import is_deadline_expired
from database import JobDatabase

logger = logging.getLogger(__name__)

POSITION_PRIORITY: dict[str, int] = {
    "임원/C-Level": 0,
    "팀장/리드": 1,
    "차장/부장": 2,
    "수석/책임/시니어": 3,
    "일반/미지정": 4,
}

STATUS_PRIORITY: dict[str, int] = {
    "면접진행": 3,
    "서류검토중": 2,
    "보류/탈락": 1,
    "미지원": 0,
}

# 헤드헌팅/서치펌 대행 또는 비공개 사명 판별 토큰 (오병합 방지용, 제외/필터링 아님)
AGENCY_KEYWORDS: tuple[str, ...] = (
    "헤드헌팅",
    "헤드헌터",
    "비공개",
    "미기재",
    "미공개",
    "익명",
    "서치",
    "써치",
    "스카우트",
    "커리어솔루션",
    "피플워크",
    "리크루팅",
    "search",
    "scout",
    "recruiting",
    "headhunt",
)

NOISE_BRACKET_PATTERN = re.compile(
    r"[\[\(【]\s*(?:채용|경력|경력직|경력채용|정규직|급구|긴급|수시|수시채용|상시|상시채용|"
    r"단독|대기업|중견기업|상장사|코스피상장사|코스닥상장사|코스피|코스닥|주|유|사|재)\s*[\]\)】]",
    re.IGNORECASE,
)

CORP_SUFFIX_PATTERN = re.compile(
    r"(?:\(\s*[주유사재합]\s*\)|주식회사|유한회사|사단법인|재단법인|[㈜㈔]|"
    r"\bco\.?\s*,?\s*ltd\.?\b|\binc\.?\b|\bltd\.?\b|\bcorp\.?\b|\bcorporation\b|\bllc\b)",
    re.IGNORECASE,
)


def is_agency_or_private_company(company: str) -> bool:
    """헤드헌팅(서치펌) 대행 공고 또는 기업명 비공개 공고 여부 판별.

    주의: 헤드헌팅 공고를 필터링/제외하지 않으며, 서로 다른 고객사 공고가
    동일 서치펌명으로 오병합되는 것만 방지해 URL 기준 개별 공고로 보존합니다.
    """
    raw = (company or "").strip()
    if not raw:
        return True
    lowered = raw.lower()
    if raw.startswith("[헤드헌팅]"):
        return True
    return any(tok in lowered for tok in AGENCY_KEYWORDS)


def _strip_company_raw(company: str) -> str:
    if not company:
        return ""
    text = company.strip()
    text = re.sub(r"^\[헤드헌팅\]\s*", "", text)
    text = CORP_SUFFIX_PATTERN.sub("", text)
    text = re.sub(r"[^0-9a-zA-Z가-힣]", "", text)
    return text.lower()


def build_alias_lookup(company_aliases: Optional[dict[str, str]]) -> dict[str, str]:
    """config.yaml의 company_aliases를 정규화된 key -> 표준 사명 맵으로 변환."""
    lookup: dict[str, str] = {}
    if not isinstance(company_aliases, dict):
        return lookup
    for raw_k, raw_v in company_aliases.items():
        norm_k = _strip_company_raw(str(raw_k or ""))
        norm_v = _strip_company_raw(str(raw_v or ""))
        if norm_k and norm_v:
            lookup[norm_k] = norm_v
    return lookup


def normalize_company(
    company: str,
    company_aliases: Optional[dict[str, str]] = None,
) -> str:
    """기업명에서 법인 표기/공백/특수문자를 제거하고, 한·영 사명 별칭(company_aliases)을 표준 사명으로 통합."""
    norm = _strip_company_raw(company)
    if not norm or not company_aliases:
        return norm

    lookup = build_alias_lookup(company_aliases)
    # 최대 2단계 별칭 체인 해석 (예: skbiopharmaceuticals -> sk바이오팜)
    for _ in range(2):
        mapped = lookup.get(norm)
        if not mapped or mapped == norm:
            break
        norm = mapped
    return norm


def normalize_title(
    title: str,
    norm_company: str = "",
    company_aliases: Optional[dict[str, str]] = None,
) -> str:
    """공고 제목에서 말머리/괄호 태그, 중복 회사명 접두사, 공백 및 특수문자를 제거해 핵심 제목 추출."""
    if not title:
        return ""
    text = title.strip()
    text = NOISE_BRACKET_PATTERN.sub(" ", text)
    text = CORP_SUFFIX_PATTERN.sub(" ", text)

    if norm_company:
        leading_bracket = re.match(r"^\s*[\[\(【]([^\]\)】]{1,25})[\]\)】]\s*", text)
        if leading_bracket:
            inner_norm = normalize_company(leading_bracket.group(1), company_aliases=company_aliases)
            if inner_norm and (inner_norm in norm_company or norm_company in inner_norm):
                text = text[leading_bracket.end() :]

    text = re.sub(r"(?:경력\s*)?(?:수시\s*|상시\s*)?(?:채용\s*공고|채용|모집)\s*$", "", text)
    text = re.sub(r"[^0-9a-zA-Z가-힣]", "", text)
    return text.lower()


def build_dedup_key(
    company: str,
    title: str,
    url: str,
    company_aliases: Optional[dict[str, str]] = None,
) -> str:
    """교차 중복 판별용 정규화 키 생성 (`정규화기업명::정규화공고핵심제목`)."""
    if is_agency_or_private_company(company):
        return f"url::{url.strip()}"

    norm_comp = normalize_company(company, company_aliases=company_aliases)
    norm_title = normalize_title(title, norm_company=norm_comp, company_aliases=company_aliases)
    if not norm_comp or not norm_title:
        return f"url::{url.strip()}"

    return f"{norm_comp}::{norm_title}"


def title_similarity(norm_title_a: str, norm_title_b: str) -> float:
    """정규화된 두 공고 핵심 제목 간 유사도(0.0 ~ 1.0) 계산."""
    if not norm_title_a or not norm_title_b:
        return 0.0
    if norm_title_a == norm_title_b:
        return 1.0
    return SequenceMatcher(None, norm_title_a, norm_title_b).ratio()


def _is_active_for_dedup(
    job: dict[str, Any],
    *,
    cutoff_dt: datetime,
    ref_dt: datetime,
) -> bool:
    """최근 active_window_days 이내 수집되었거나 미마감 상태인 활성 공고 여부 판별."""
    deadline = str(job.get("deadline") or "")
    if not is_deadline_expired(deadline, ref_date=ref_dt):
        return True

    raw_collected = str(job.get("collected_at") or "").strip()
    if raw_collected:
        try:
            collected_dt = datetime.strptime(raw_collected[:19], "%Y-%m-%d %H:%M:%S")
            if collected_dt >= cutoff_dt:
                return True
        except ValueError:
            try:
                collected_dt = datetime.strptime(raw_collected[:10], "%Y-%m-%d")
                if collected_dt >= cutoff_dt:
                    return True
            except ValueError:
                return True
    return False


def _parse_url_map(record: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    raw = (record.get("all_urls") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if k and v:
                        result[str(k).strip()] = str(v).strip()
        except ValueError:
            pass
    src = (record.get("source") or "미지정").strip()
    url = (record.get("url") or "").strip()
    if src and url and src not in result:
        result[src] = url
    return result


def _parse_sources(record: dict[str, Any]) -> list[str]:
    sources: list[str] = []
    raw = (record.get("all_sources") or "").strip()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in sources:
            sources.append(cleaned)
    primary = (record.get("source") or "").strip()
    if primary and primary not in sources:
        sources.append(primary)
    return sources


def _pick_better_deadline(deadlines: list[str]) -> str:
    cleaned = [d.strip() for d in deadlines if d and d.strip()]
    if not cleaned:
        return "상시채용"
    for d in cleaned:
        if re.search(r"\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[./]\d{1,2}|D-\d+|오늘마감|내일마감", d):
            return d
    return cleaned[0]


def _merge_cluster(cluster: list[dict[str, Any]], dedup_key: str) -> tuple[dict[str, Any], list[int]]:
    """동일 공고 클러스터를 1건의 대표 레코드로 병합하고 삭제할 중복 ID 목록 반환."""
    ordered = sorted(
        cluster,
        key=lambda r: (
            -(len((r.get("description") or "").strip())),
            0 if r.get("career_min") is not None else 1,
            int(r["id"]),
        ),
    )
    primary = dict(ordered[0])
    delete_ids = [int(r["id"]) for r in ordered[1:]]

    all_sources: list[str] = []
    all_urls: dict[str, str] = {}
    keywords: list[str] = []
    memos: list[str] = []
    best_desc = ""
    best_career_min = None
    best_career_text = ""
    best_pos = "일반/미지정"
    best_loc = ""
    deadlines: list[str] = []
    latest_collected = ""
    any_bookmarked = 0
    all_hidden = True
    best_status = "미지원"

    for rec in ordered:
        for s in _parse_sources(rec):
            if s not in all_sources:
                all_sources.append(s)

        for plat, u in _parse_url_map(rec).items():
            if plat not in all_urls:
                all_urls[plat] = u

        for kw in (rec.get("matched_keyword") or "").split(","):
            k = kw.strip()
            if k and k not in keywords:
                keywords.append(k)

        memo_val = (rec.get("memo") or "").strip()
        if memo_val and memo_val not in memos:
            memos.append(memo_val)

        desc = (rec.get("description") or "").strip()
        if len(desc) > len(best_desc):
            best_desc = desc

        c_min = rec.get("career_min")
        c_txt = (rec.get("career_text") or "").strip()
        if best_career_min is None and c_min is not None:
            best_career_min = int(c_min)
            best_career_text = c_txt
        elif not best_career_text and c_txt:
            best_career_text = c_txt

        pos = (rec.get("position_level") or "일반/미지정").strip()
        if POSITION_PRIORITY.get(pos, 99) < POSITION_PRIORITY.get(best_pos, 99):
            best_pos = pos

        loc = (rec.get("location") or "").strip()
        if len(loc) > len(best_loc):
            best_loc = loc

        if rec.get("deadline"):
            deadlines.append(str(rec["deadline"]))

        col_at = str(rec.get("collected_at") or "")
        if col_at > latest_collected:
            latest_collected = col_at

        if int(rec.get("is_bookmarked") or 0) == 1:
            any_bookmarked = 1

        if int(rec.get("is_hidden") or 0) == 0:
            all_hidden = False

        st_val = (rec.get("status") or "미지원").strip()
        if STATUS_PRIORITY.get(st_val, 0) > STATUS_PRIORITY.get(best_status, 0):
            best_status = st_val

    primary.update(
        {
            "career_text": best_career_text or primary.get("career_text", ""),
            "career_min": best_career_min,
            "position_level": best_pos,
            "matched_keyword": ", ".join(keywords),
            "location": best_loc or primary.get("location", ""),
            "deadline": _pick_better_deadline(deadlines),
            "collected_at": latest_collected or primary.get("collected_at", ""),
            "description": best_desc,
            "is_bookmarked": any_bookmarked,
            "memo": " / ".join(memos),
            "is_hidden": 1 if all_hidden else 0,
            "status": best_status,
            "dedup_key": dedup_key,
            "all_sources": ", ".join(all_sources),
            "all_urls": json.dumps(all_urls, ensure_ascii=False),
        }
    )
    return primary, delete_ids


def deduplicate_database(
    db: JobDatabase,
    similarity_threshold: float = 0.85,
    company_aliases: Optional[dict[str, str]] = None,
    active_window_days: int = 30,
    ref_date: Optional[datetime] = None,
) -> dict[str, Any]:
    """활성 공고(최근 active_window_days 이내 수집 또는 미마감) 중심 교차 중복 병합 수행.

    - 한·영 사명 별칭(company_aliases)을 적용해 동일 기업 공고를 표준 사명으로 묶음
    - 오래된 마감 공고(아카이브)는 O(N^2) 비교에서 제외해 DB 누적 시에도 성능 유지
    """
    all_jobs = db.get_all_jobs()
    before_count = len(all_jobs)

    if not all_jobs:
        return {
            "before_count": 0,
            "after_count": 0,
            "active_compared_count": 0,
            "skipped_archived_count": 0,
            "merged_groups": 0,
            "removed_duplicates": 0,
            "multi_platform_count": 0,
            "merged_samples": [],
        }

    now = ref_date or datetime.now()
    cutoff_dt = now - timedelta(days=max(1, int(active_window_days)))

    company_groups: dict[str, list[dict[str, Any]]] = {}
    updates: list[dict[str, Any]] = []
    delete_ids: list[int] = []
    merged_groups = 0
    merged_samples: list[dict[str, Any]] = []
    active_compared_count = 0
    skipped_archived_count = 0

    for job in all_jobs:
        company = str(job.get("company") or "")
        title = str(job.get("title") or "")
        url = str(job.get("url") or "")
        dkey = build_dedup_key(company, title, url, company_aliases=company_aliases)

        # 오래된 마감 공고는 유사도 클러스터링 대상에서 제외 (필요 시 dedup_key/all_sources만 보정)
        if not _is_active_for_dedup(job, cutoff_dt=cutoff_dt, ref_dt=now):
            skipped_archived_count += 1
            if not (job.get("dedup_key") or "").strip():
                rec = dict(job)
                rec["dedup_key"] = dkey
                rec["all_sources"] = ", ".join(_parse_sources(job))
                rec["all_urls"] = json.dumps(_parse_url_map(job), ensure_ascii=False)
                updates.append(rec)
            continue

        active_compared_count += 1

        if dkey.startswith("url::"):
            rec = dict(job)
            rec["dedup_key"] = dkey
            rec["all_sources"] = ", ".join(_parse_sources(job))
            rec["all_urls"] = json.dumps(_parse_url_map(job), ensure_ascii=False)
            updates.append(rec)
            continue

        norm_comp = normalize_company(company, company_aliases=company_aliases)
        company_groups.setdefault(norm_comp, []).append(job)

    for norm_comp, group_jobs in company_groups.items():
        clusters: list[tuple[str, list[dict[str, Any]]]] = []
        for job in group_jobs:
            norm_t = normalize_title(
                str(job.get("title") or ""),
                norm_company=norm_comp,
                company_aliases=company_aliases,
            )
            matched_idx = -1
            best_sim = 0.0
            for idx, (rep_title, _) in enumerate(clusters):
                sim = title_similarity(rep_title, norm_t)
                if sim >= similarity_threshold and sim > best_sim:
                    best_sim = sim
                    matched_idx = idx
            if matched_idx >= 0:
                clusters[matched_idx][1].append(job)
            else:
                clusters.append((norm_t, [job]))

        for rep_title, cluster in clusters:
            dkey = f"{norm_comp}::{rep_title}"
            merged_rec, del_ids = _merge_cluster(cluster, dedup_key=dkey)
            updates.append(merged_rec)
            if del_ids:
                merged_groups += 1
                delete_ids.extend(del_ids)
                merged_samples.append(
                    {
                        "company": merged_rec.get("company", ""),
                        "title": merged_rec.get("title", ""),
                        "all_sources": merged_rec.get("all_sources", ""),
                        "merged_count": len(cluster),
                    }
                )

    db.apply_dedup_updates(updates=updates, delete_ids=delete_ids)
    after_count = db.get_total_count()
    multi_platform_count = int(db.get_summary_stats().get("multi_platform_count", 0))

    logger.info(
        "교차 중복 병합 완료: %d건 -> %d건 (활성 비교 %d건, 아카이브 스킵 %d건, 병합 그룹 %d개, 중복 제거 %d건, 다중 플랫폼 %d건)",
        before_count,
        after_count,
        active_compared_count,
        skipped_archived_count,
        merged_groups,
        len(delete_ids),
        multi_platform_count,
    )

    return {
        "before_count": before_count,
        "after_count": after_count,
        "active_compared_count": active_compared_count,
        "skipped_archived_count": skipped_archived_count,
        "merged_groups": merged_groups,
        "removed_duplicates": len(delete_ids),
        "multi_platform_count": multi_platform_count,
        "merged_samples": merged_samples,
    }
