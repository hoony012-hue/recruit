from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

from database import JobDatabase

logger = logging.getLogger(__name__)

DEFAULT_POSITION_WEIGHTS: dict[str, int] = {
    "임원/C-Level": 35,
    "팀장/리드": 30,
    "차장/부장": 25,
    "수석/책임/시니어": 20,
    "일반/미지정": 5,
}

DEFAULT_HIGH_KEYWORDS: list[str] = ["전략", "신사업", "총괄", "R&D", "기획"]
DEFAULT_GENERAL_KEYWORDS: list[str] = ["사업개발", "BD", "프로젝트", "글로벌"]


def _round_half_up(value: float) -> int:
    """표준 사사오입 반올림 정수 변환 (예: 22.5 -> 23)."""
    return int(math.floor(value + 0.5))


def _keyword_in_text(keyword: str, text: str) -> bool:
    """키워드 매칭 (영문 약어 BD/R&D 등은 단어 경계 보호, 한국어는 부분 일치)."""
    if not keyword or not text:
        return False
    if keyword.isascii():
        if len(keyword) <= 3:
            pattern = rf"(?<![A-Za-z]){re.escape(keyword)}(?![A-Za-z])"
        else:
            pattern = rf"(?<![A-Za-z]){re.escape(keyword)}"
        return bool(re.search(pattern, text, re.IGNORECASE))
    return keyword.lower() in text.lower()


def _count_platforms(job: dict[str, Any]) -> int:
    """공고가 게재된 고유 플랫폼 수 계산 (all_urls / all_sources 기준)."""
    platforms: set[str] = set()
    raw_urls = (job.get("all_urls") or "").strip()
    if raw_urls and raw_urls != "{}":
        try:
            parsed = json.loads(raw_urls)
            if isinstance(parsed, dict):
                for k in parsed.keys():
                    if str(k).strip():
                        platforms.add(str(k).strip())
        except ValueError:
            pass

    raw_sources = (job.get("all_sources") or job.get("source") or "").strip()
    for part in raw_sources.split(","):
        cleaned = part.strip()
        if cleaned:
            platforms.add(cleaned)

    return max(1, len(platforms))


def _extract_keyword_groups(scoring_cfg: dict[str, Any]) -> list[tuple[str, int, list[str]]]:
    """config.yaml의 keyword_weights 설정을 (라벨, 기본 가중치, 키워드 리스트) 튜플로 정규화."""
    kw_cfg = scoring_cfg.get("keyword_weights")
    if not isinstance(kw_cfg, dict):
        return [
            ("핵심", 15, DEFAULT_HIGH_KEYWORDS),
            ("관심", 10, DEFAULT_GENERAL_KEYWORDS),
        ]

    groups: list[tuple[str, int, list[str]]] = []

    if "high_priority" in kw_cfg or "general_interest" in kw_cfg:
        high = kw_cfg.get("high_priority") or {}
        if isinstance(high, dict):
            groups.append(
                (
                    "핵심",
                    int(high.get("weight", 15)),
                    list(high.get("keywords") or []),
                )
            )
        general = kw_cfg.get("general_interest") or {}
        if isinstance(general, dict):
            groups.append(
                (
                    "관심",
                    int(general.get("weight", 10)),
                    list(general.get("keywords") or []),
                )
            )
        return groups

    by_weight: dict[int, list[str]] = {}
    for kw, w in kw_cfg.items():
        try:
            weight = int(w)
        except (TypeError, ValueError):
            continue
        by_weight.setdefault(weight, []).append(str(kw))

    for weight in sorted(by_weight.keys(), reverse=True):
        label = "핵심" if weight >= 15 else "관심"
        groups.append((label, weight, by_weight[weight]))

    return groups


def score_job(job: dict[str, Any], config: dict[str, Any]) -> tuple[int, str]:
    """단일 공고의 매칭 적합도 점수(`match_score`)와 산출 근거(`score_details`) 계산.

    - 제목 포함 키워드: 기본 가중치의 1.5배(반올림 정수)
    - 본문 전용 키워드: 기본 가중치의 1.0배
    - 키워드 합산 상한선(`max_keyword_score`, 기본 60점) 적용으로 과도한 점수 편향 방지
    - 헤드헌팅(서치펌) 공고도 일반 공고와 동일한 기준으로 공정하게 점수화
    """
    scoring_cfg = config.get("scoring_rules") or {}
    min_career_years = int(config.get("min_career_years", 5))
    title_multiplier = float(scoring_cfg.get("title_keyword_multiplier", 1.5))
    max_keyword_score = int(scoring_cfg.get("max_keyword_score", 60))

    total_score = 0
    reasons: list[str] = []

    # 1) 직급 가중치
    pos_weights = scoring_cfg.get("position_weights") or DEFAULT_POSITION_WEIGHTS
    pos_level = str(job.get("position_level") or "일반/미지정").strip()
    pos_score = int(pos_weights.get(pos_level, pos_weights.get("일반/미지정", 5)))
    if pos_score:
        total_score += pos_score
        reasons.append(f"직급:{pos_level}(+{pos_score})")

    # 2) 키워드 가중치 (제목 1.5배 vs 본문 1.0배, 항목당 1회, 합산 상한선 적용)
    title_text = str(job.get("title") or "")
    desc_text = str(job.get("description") or "")

    keyword_hits: list[tuple[int, int, str]] = []  # (points, is_title_flag, reason_str)
    seen_kw: set[str] = set()
    for label, base_weight, keywords in _extract_keyword_groups(scoring_cfg):
        if base_weight <= 0:
            continue
        for kw in keywords:
            kw_clean = str(kw).strip()
            if not kw_clean or kw_clean.lower() in seen_kw:
                continue
            in_title = _keyword_in_text(kw_clean, title_text)
            if in_title:
                seen_kw.add(kw_clean.lower())
                pts = _round_half_up(base_weight * title_multiplier)
                keyword_hits.append((pts, 1, f"제목{label}:{kw_clean}(+{pts})"))
            elif _keyword_in_text(kw_clean, desc_text):
                seen_kw.add(kw_clean.lower())
                pts = base_weight
                keyword_hits.append((pts, 0, f"본문{label}:{kw_clean}(+{pts})"))

    # 고점수·제목 매칭 키워드 우선 반영 후 상한선(max_keyword_score) 적용
    keyword_hits.sort(key=lambda item: (item[0], item[1]), reverse=True)
    raw_kw_sum = sum(item[0] for item in keyword_hits)
    applied_kw_sum = 0
    for pts, _, reason_str in keyword_hits:
        if max_keyword_score > 0 and applied_kw_sum >= max_keyword_score:
            break
        if max_keyword_score > 0 and applied_kw_sum + pts > max_keyword_score:
            applied_kw_sum = max_keyword_score
            reasons.append(reason_str)
            break
        applied_kw_sum += pts
        reasons.append(reason_str)

    if max_keyword_score > 0 and raw_kw_sum > max_keyword_score:
        reasons.append(f"키워드상한({max_keyword_score}점)")

    total_score += applied_kw_sum

    # 3) 경력 적합도 보너스
    career_cfg = scoring_cfg.get("career_fit_bonus")
    if isinstance(career_cfg, dict):
        meets_bonus = int(career_cfg.get("meets_min_career", 15))
        unspec_bonus = int(career_cfg.get("unspecified_career", 5))
    else:
        meets_bonus = int(career_cfg) if career_cfg is not None else 15
        unspec_bonus = 5

    career_min = job.get("career_min")
    if career_min is not None:
        try:
            if int(career_min) >= min_career_years:
                total_score += meets_bonus
                reasons.append(f"경력충족({int(career_min)}년↑,+{meets_bonus})")
        except (TypeError, ValueError):
            pass
    else:
        if unspec_bonus:
            total_score += unspec_bonus
            reasons.append(f"경력미표기(+{unspec_bonus})")

    # 4) 다중 플랫폼 동시 게재 검증 보너스
    multi_bonus = int(scoring_cfg.get("multi_platform_bonus", 5))
    platform_count = _count_platforms(job)
    if platform_count >= 2 and multi_bonus:
        total_score += multi_bonus
        reasons.append(f"다중플랫폼({platform_count}곳,+{multi_bonus})")

    return total_score, ", ".join(reasons)


def recalculate_all_scores(db: JobDatabase, config: dict[str, Any]) -> dict[str, Any]:
    """config.yaml의 scoring_rules 기준으로 DB 전체 공고의 match_score와 score_details 일괄 재계산."""
    all_jobs = db.get_all_jobs()
    if not all_jobs:
        return {
            "updated_count": 0,
            "avg_score": 0.0,
            "max_score": 0,
            "top_jobs": [],
        }

    score_rows: list[tuple[int, str, int]] = []
    scores: list[int] = []
    for job in all_jobs:
        score, details = score_job(job, config)
        score_rows.append((score, details, int(job["id"])))
        scores.append(score)

    db.update_scores_bulk(score_rows)
    avg_score = round(sum(scores) / len(scores), 1)
    max_score = max(scores)
    top_jobs = db.get_top_jobs(limit=5, order_by_score=True)

    logger.info(
        "매칭 점수 일괄 재계산 완료: %d건 (평균 %.1f점, 최고 %d점)",
        len(score_rows),
        avg_score,
        max_score,
    )

    return {
        "updated_count": len(score_rows),
        "avg_score": avg_score,
        "max_score": max_score,
        "top_jobs": top_jobs,
    }
