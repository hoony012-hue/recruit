from __future__ import annotations

import io
import json
import re
from datetime import datetime, timedelta
from typing import Any, Optional

import pandas as pd

POSITION_LEVEL_ORDER: list[str] = [
    "임원/C-Level",
    "팀장/리드",
    "차장/부장",
    "수석/책임/시니어",
    "일반/미지정",
]

APPLICATION_STATUS_OPTIONS: list[str] = [
    "미지원",
    "서류검토중",
    "면접진행",
    "보류/탈락",
]

SORT_OPTIONS: list[str] = [
    "매칭 점수 높은순",
    "수집일 최신순",
    "마감일 임박순",
    "요구 경력 높은순",
]


def parse_all_sources(row: Any) -> list[str]:
    """공고 행에서 통합 플랫폼 목록(all_sources)을 리스트로 파싱."""
    raw = str(row.get("all_sources") or "").strip() if hasattr(row, "get") else ""
    sources = [part.strip() for part in raw.split(",") if part.strip()]
    primary = str(row.get("source") or "").strip() if hasattr(row, "get") else ""
    if primary and primary not in sources:
        sources.insert(0, primary)
    return sources or ["미지정"]


def parse_all_urls(row: Any) -> dict[str, str]:
    """공고 행에서 플랫폼별 URL 매핑(all_urls JSON)을 딕셔너리로 파싱."""
    result: dict[str, str] = {}
    raw = str(row.get("all_urls") or "").strip() if hasattr(row, "get") else ""
    if raw and raw != "{}":
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if k and v:
                        result[str(k).strip()] = str(v).strip()
        except ValueError:
            pass
    primary_src = str(row.get("source") or "원본").strip() if hasattr(row, "get") else "원본"
    primary_url = str(row.get("url") or "").strip() if hasattr(row, "get") else ""
    if primary_url and primary_src not in result:
        result[primary_src] = primary_url
    return result


def tokenize_keywords(raw: str) -> list[str]:
    """공백 또는 쉼표로 구분된 검색어 문자열을 소문자 토큰 리스트로 분리."""
    if not raw or not raw.strip():
        return []
    tokens = [tok.strip().lower() for tok in re.split(r"[,\s]+", raw.strip()) if tok.strip()]
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        if tok not in seen:
            unique.append(tok)
            seen.add(tok)
    return unique


def is_deadline_expired(deadline: str, ref_date: Optional[datetime] = None) -> bool:
    """마감일 문자열이 현재 날짜보다 이전인지 판별."""
    now = ref_date or datetime.now()
    today = now.date()
    text = (deadline or "").strip()
    if not text:
        return False

    if (
        "오늘마감" in text
        or "내일마감" in text
        or "상시" in text
        or "채용시" in text
        or "게시일" in text
        or "등록일" in text
        or re.search(r"\d{1,2}시\s*마감", text)
        or re.search(r"D\s*-\s*\d+", text, re.IGNORECASE)
    ):
        return False

    if text in ("마감", "마감됨", "채용마감", "접수마감", "종료"):
        return True

    ymd_match = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", text)
    if ymd_match:
        try:
            target = datetime(
                int(ymd_match.group(1)),
                int(ymd_match.group(2)),
                int(ymd_match.group(3)),
            ).date()
            return target < today
        except ValueError:
            return False

    md_match = re.search(r"(\d{1,2})\s*[./]\s*(\d{1,2})", text)
    if md_match:
        month, day = int(md_match.group(1)), int(md_match.group(2))
        year = today.year
        try:
            target = datetime(year, month, day).date()
            delta_days = (target - today).days
            if delta_days < -180:
                target = datetime(year + 1, month, day).date()
            elif delta_days > 180:
                target = datetime(year - 1, month, day).date()
            return target < today
        except ValueError:
            return False

    return False


def parse_deadline_sort_key(deadline: str, ref_date: Optional[datetime] = None) -> int:
    """마감일 문자열을 정렬용 정수(남은 일수 근사값, 임박할수록 작음)로 변환."""
    now = ref_date or datetime.now()
    today = now.date()
    text = (deadline or "").strip()
    if not text:
        return 9999

    if "오늘마감" in text or re.search(r"\d{1,2}시\s*마감", text):
        return 0
    if "내일마감" in text:
        return 1

    d_match = re.search(r"D\s*-\s*(\d+)", text, re.IGNORECASE)
    if d_match:
        return int(d_match.group(1))

    if "게시일" in text or "등록일" in text:
        return 7000

    ymd_match = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", text)
    if ymd_match:
        try:
            target = datetime(
                int(ymd_match.group(1)),
                int(ymd_match.group(2)),
                int(ymd_match.group(3)),
            ).date()
            delta = (target - today).days
            return delta if delta >= 0 else 10000 + abs(delta)
        except ValueError:
            pass

    md_match = re.search(r"(\d{1,2})\s*[./]\s*(\d{1,2})", text)
    if md_match:
        month, day = int(md_match.group(1)), int(md_match.group(2))
        year = today.year
        try:
            target = datetime(year, month, day).date()
            if (target - today).days < -180:
                target = datetime(year + 1, month, day).date()
            elif (target - today).days > 180:
                target = datetime(year - 1, month, day).date()
            delta = (target - today).days
            return delta if delta >= 0 else 10000 + abs(delta)
        except ValueError:
            pass

    if "채용시" in text:
        return 5000
    if "상시" in text:
        return 8000
    if text in ("마감", "마감됨", "채용마감", "접수마감", "종료"):
        return 15000
    return 9999


def filter_and_sort_jobs(
    df: pd.DataFrame,
    *,
    search_query: str = "",
    search_mode: str = "AND",
    exclude_query: str = "",
    selected_positions: Optional[list[str]] = None,
    career_range: tuple[int, int] = (0, 20),
    include_null_career: bool = True,
    selected_sources: Optional[list[str]] = None,
    selected_statuses: Optional[list[str]] = None,
    min_match_score: int = 0,
    bookmarked_only: bool = False,
    recent_7_days_only: bool = False,
    exclude_expired: bool = True,
    show_hidden: bool = False,
    sort_by: str = "매칭 점수 높은순",
    ref_date: Optional[datetime] = None,
) -> pd.DataFrame:
    """대시보드 사이드바 필터와 정렬 옵션을 DataFrame에 적용."""
    if df.empty:
        return df.copy()

    filtered = df.copy()

    if "is_hidden" not in filtered.columns:
        filtered["is_hidden"] = 0
    if "status" not in filtered.columns:
        filtered["status"] = "미지원"
    if "match_score" not in filtered.columns:
        filtered["match_score"] = 0
    if "all_sources" not in filtered.columns:
        filtered["all_sources"] = filtered["source"].fillna("")

    filtered["_is_expired"] = filtered["deadline"].fillna("").map(
        lambda d: is_deadline_expired(str(d), ref_date=ref_date)
    )

    # 0) 숨김 공고 필터 (기본: 숨김 제외)
    if not show_hidden:
        filtered = filtered[filtered["is_hidden"].fillna(0).astype(int) == 0]

    # 0-1) 마감 공고 제외 필터 (기본: 제외)
    if exclude_expired and not filtered.empty:
        filtered = filtered[~filtered["_is_expired"]]

    # 0-2) 최소 매칭 점수 필터
    if min_match_score > 0 and not filtered.empty:
        score_vals = pd.to_numeric(filtered["match_score"], errors="coerce").fillna(0)
        filtered = filtered[score_vals >= min_match_score]

    # 1) 키워드 검색 (제목, 기업명, 본문, 매칭 키워드 대상)
    include_tokens = tokenize_keywords(search_query)
    if include_tokens and not filtered.empty:
        search_corpus = (
            filtered["title"].fillna("")
            + " "
            + filtered["company"].fillna("")
            + " "
            + filtered["description"].fillna("")
            + " "
            + filtered["matched_keyword"].fillna("")
        ).str.lower()

        if search_mode == "OR":
            mask = pd.Series(False, index=filtered.index)
            for tok in include_tokens:
                mask = mask | search_corpus.str.contains(re.escape(tok), regex=True)
        else:
            mask = pd.Series(True, index=filtered.index)
            for tok in include_tokens:
                mask = mask & search_corpus.str.contains(re.escape(tok), regex=True)
        filtered = filtered[mask]

    # 2) 제외 키워드 필터
    exclude_tokens = tokenize_keywords(exclude_query)
    if exclude_tokens and not filtered.empty:
        excl_corpus = (
            filtered["title"].fillna("")
            + " "
            + filtered["company"].fillna("")
            + " "
            + filtered["description"].fillna("")
        ).str.lower()
        excl_mask = pd.Series(False, index=filtered.index)
        for tok in exclude_tokens:
            excl_mask = excl_mask | excl_corpus.str.contains(re.escape(tok), regex=True)
        filtered = filtered[~excl_mask]

    # 3) 직급 필터
    if selected_positions is not None and not filtered.empty:
        filtered = filtered[filtered["position_level"].isin(selected_positions)]

    # 4) 최소 요구 경력 범위 필터
    if not filtered.empty:
        min_yr, max_yr = career_range
        career_vals = pd.to_numeric(filtered["career_min"], errors="coerce")
        is_null = career_vals.isna()

        if max_yr >= 20:
            in_range = career_vals >= min_yr
        else:
            in_range = (career_vals >= min_yr) & (career_vals <= max_yr)

        if include_null_career:
            filtered = filtered[in_range | is_null]
        else:
            filtered = filtered[in_range & (~is_null)]

    # 5) 플랫폼 필터 (병합된 all_sources 중 하나라도 선택된 플랫폼에 포함되면 노출)
    if selected_sources is not None and not filtered.empty:
        selected_set = set(selected_sources)
        if not selected_set:
            filtered = filtered.iloc[0:0]
        else:
            src_mask = filtered.apply(
                lambda r: bool(set(parse_all_sources(r)) & selected_set),
                axis=1,
            )
            filtered = filtered[src_mask]

    # 6) 지원 진행 상태 필터
    if selected_statuses is not None and not filtered.empty:
        filtered = filtered[filtered["status"].fillna("미지원").isin(selected_statuses)]

    # 7) 상태 필터: 즐겨찾기만
    if bookmarked_only and not filtered.empty:
        filtered = filtered[filtered["is_bookmarked"].fillna(0).astype(int) == 1]

    # 8) 상태 필터: 최근 7일 이내 수집 공고만
    if recent_7_days_only and not filtered.empty:
        cutoff = (ref_date or datetime.now()) - timedelta(days=7)
        collected_dt = pd.to_datetime(filtered["collected_at"], errors="coerce")
        filtered = filtered[collected_dt >= cutoff]

    if filtered.empty:
        return filtered.drop(columns=["_is_expired"], errors="ignore")

    # 9) 정렬 (기본: 매칭 점수 높은순 → 최신 수집순)
    if sort_by == "매칭 점수 높은순":
        filtered = filtered.assign(
            _score_rank=pd.to_numeric(filtered["match_score"], errors="coerce").fillna(0)
        ).sort_values(by=["_score_rank", "collected_at", "id"], ascending=[False, False, False])
        filtered = filtered.drop(columns=["_score_rank"])
    elif sort_by == "마감일 임박순":
        filtered = filtered.assign(
            _deadline_rank=filtered["deadline"].fillna("").map(
                lambda d: parse_deadline_sort_key(str(d), ref_date=ref_date)
            )
        ).sort_values(by=["_deadline_rank", "collected_at", "id"], ascending=[True, False, False])
        filtered = filtered.drop(columns=["_deadline_rank"])
    elif sort_by == "요구 경력 높은순":
        filtered = filtered.assign(
            _career_rank=pd.to_numeric(filtered["career_min"], errors="coerce").fillna(-1)
        ).sort_values(by=["_career_rank", "collected_at", "id"], ascending=[False, False, False])
        filtered = filtered.drop(columns=["_career_rank"])
    else:
        filtered = filtered.sort_values(by=["collected_at", "id"], ascending=[False, False])

    return filtered.drop(columns=["_is_expired"], errors="ignore").reset_index(drop=True)


def prepare_export_df(df: pd.DataFrame) -> pd.DataFrame:
    """엑셀/CSV 다운로드용 한글 컬럼 DataFrame 생성."""
    export_cols = [
        ("match_score", "매칭 점수"),
        ("score_details", "점수 근거"),
        ("all_sources", "통합 플랫폼"),
        ("company", "기업명"),
        ("title", "공고 제목"),
        ("career_text", "원본 경력"),
        ("career_min", "최소 경력(년)"),
        ("position_level", "분류 직급"),
        ("matched_keyword", "매칭 키워드"),
        ("location", "근무지"),
        ("deadline", "마감일"),
        ("is_bookmarked", "즐겨찾기"),
        ("status", "지원 상태"),
        ("memo", "개인 메모"),
        ("is_hidden", "숨김 여부"),
        ("url", "대표 공고 링크"),
        ("all_urls", "플랫폼별 전체 링크(JSON)"),
        ("collected_at", "수집 일시"),
        ("description", "상세 본문"),
    ]
    out = pd.DataFrame()
    for src_col, label in export_cols:
        if src_col in df.columns:
            if src_col in ("is_bookmarked", "is_hidden"):
                out[label] = df[src_col].map(lambda v: "Y" if int(v or 0) == 1 else "N")
            else:
                out[label] = df[src_col]
    return out


def to_excel_bytes(df: pd.DataFrame) -> bytes:
    """필터링된 DataFrame을 Excel(.xlsx) 바이트로 변환."""
    export_df = prepare_export_df(df)
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        export_df.to_excel(writer, index=False, sheet_name="채용공고")
        ws = writer.sheets["채용공고"]
        col_widths = {
            "A": 10, "B": 36, "C": 18, "D": 22, "E": 44, "F": 15,
            "G": 12, "H": 15, "I": 16, "J": 16, "K": 14, "L": 10,
            "M": 12, "N": 26, "O": 10, "P": 40, "Q": 48, "R": 20, "S": 60,
        }
        for col_letter, width in col_widths.items():
            ws.column_dimensions[col_letter].width = width
    return buffer.getvalue()


def to_csv_bytes(df: pd.DataFrame) -> bytes:
    """필터링된 DataFrame을 Excel 호환 UTF-8 BOM CSV 바이트로 변환."""
    export_df = prepare_export_df(df)
    return export_df.to_csv(index=False).encode("utf-8-sig")
