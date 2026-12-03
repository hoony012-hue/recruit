from __future__ import annotations

import math
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
import yaml

from dashboard_utils import (
    APPLICATION_STATUS_OPTIONS,
    POSITION_LEVEL_ORDER,
    SORT_OPTIONS,
    filter_and_sort_jobs,
    is_deadline_expired,
    parse_all_sources,
    parse_all_urls,
    to_csv_bytes,
    to_excel_bytes,
)
from database import JobDatabase
from notifier import notify_daily_summary
from scorer import recalculate_all_scores

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
DB_PATH = BASE_DIR / "data" / "jobs.db"
MAIN_SCRIPT = BASE_DIR / "main.py"

st.set_page_config(
    page_title="경력직 채용공고 검색 대시보드",
    page_icon=":material/work:",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 세션 상태 초기화
st.session_state.setdefault("last_crawl_log", "")
st.session_state.setdefault("last_crawl_summary", "")
st.session_state.setdefault("card_page", 1)
st.session_state.setdefault("_visible_table_jobs", [])


def load_yaml_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@st.cache_data(ttl=30, show_spinner=False)
def load_jobs_data(db_path_str: str) -> tuple[pd.DataFrame, dict[str, Any]]:
    db = JobDatabase(db_path_str)
    rows = db.get_all_jobs()
    stats = db.get_summary_stats()
    if rows:
        df = pd.DataFrame(rows)
    else:
        df = pd.DataFrame(
            columns=[
                "id", "url", "source", "company", "title", "career_text",
                "career_min", "position_level", "matched_keyword", "location",
                "deadline", "collected_at", "description", "is_bookmarked",
                "memo", "is_hidden", "status", "dedup_key", "all_sources",
                "all_urls", "match_score", "score_details",
            ]
        )
    return df, stats


@st.cache_data(ttl=15, show_spinner=False)
def load_crawl_logs(db_path_str: str, limit: int = 10) -> list[dict[str, Any]]:
    db = JobDatabase(db_path_str)
    return db.get_recent_crawl_logs(limit=limit)


def refresh_data_cache() -> None:
    load_jobs_data.clear()
    load_crawl_logs.clear()


def save_user_job_update(
    job_id: int,
    is_bookmarked: bool,
    memo: str,
    status: str,
) -> None:
    db = JobDatabase(DB_PATH)
    db.update_user_fields(job_id, is_bookmarked=is_bookmarked, memo=memo, status=status)
    refresh_data_cache()


def toggle_job_hidden(job_id: int, is_hidden: bool) -> None:
    db = JobDatabase(DB_PATH)
    db.set_hidden(job_id, is_hidden=is_hidden)
    refresh_data_cache()


def reset_all_filters() -> None:
    """사이드바의 모든 필터 세션 상태를 제거해 기본값(전체 보기)으로 초기화."""
    for filter_key in (
        "filter_search_query",
        "filter_search_mode",
        "filter_exclude_query",
        "filter_min_match_score",
        "filter_positions",
        "filter_career_range",
        "filter_include_null_career",
        "filter_sources",
        "filter_statuses",
        "filter_exclude_expired",
        "filter_bookmarked_only",
        "filter_recent_7_days",
        "filter_show_hidden",
    ):
        st.session_state.pop(filter_key, None)


def handle_table_hide_click() -> None:
    """테이블 행의 숨김/복구 ButtonColumn 클릭 콜백."""
    click = st.session_state.get("row_hide_action")
    if not click:
        return
    row_idx = click.get("row")
    visible_jobs: list[tuple[int, int]] = st.session_state.get("_visible_table_jobs", [])
    if row_idx is None or not (0 <= row_idx < len(visible_jobs)):
        return
    job_id, current_hidden = visible_jobs[row_idx]
    next_hidden = not bool(current_hidden)
    toggle_job_hidden(job_id, next_hidden)
    st.toast(
        "공고를 숨김 처리했습니다." if next_hidden else "숨긴 공고를 복구했습니다.",
        icon=":material/visibility_off:" if next_hidden else ":material/visibility:",
    )


def run_crawler_subprocess(
    selected_sites: list[str],
    max_pages: int,
    fetch_details: bool,
    keywords: list[str] | None = None,
) -> tuple[int, str, int]:
    """main.py를 서브프로세스로 실행하고 실시간 로그와 신규 추가 건수를 반환."""
    cmd = [sys.executable, str(MAIN_SCRIPT), "--max-pages", str(max_pages)]
    if selected_sites:
        cmd.extend(["--sites", *selected_sites])
    if keywords:
        cmd.extend(["--keywords", *keywords])
    if not fetch_details:
        cmd.append("--no-details")

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    db_before = JobDatabase(DB_PATH).get_total_count()
    log_lines: list[str] = []

    with st.status("신규 채용공고를 수집하고 중복 병합 및 점수화를 진행 중입니다...", expanded=True) as status:
        log_box = st.empty()
        process = subprocess.Popen(
            cmd,
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        assert process.stdout is not None
        for raw_line in process.stdout:
            line = raw_line.rstrip()
            if line:
                log_lines.append(line)
                log_box.code("\n".join(log_lines[-25:]), language="text")

        return_code = process.wait()
        full_log = "\n".join(log_lines)

        db_after = JobDatabase(DB_PATH).get_total_count()
        new_count = max(0, db_after - db_before)
        m = re.search(r"신규 추가 건수\s*:\s*(\d+)건", full_log)
        if m:
            new_count = int(m.group(1))

        if return_code == 0:
            status.update(
                label=f"수집 완료 — 신규 공고 {new_count}건 추가 (병합 후 총 {db_after}건)",
                state="complete",
                expanded=False,
            )
        else:
            status.update(
                label=f"수집 중 오류가 발생했습니다 (종료 코드 {return_code})",
                state="error",
                expanded=True,
            )

    return return_code, full_log, new_count


def format_score_label(score_val: Any) -> str:
    try:
        score = int(score_val or 0)
    except (TypeError, ValueError):
        score = 0
    if score >= 60:
        return f"🔥 {score}점"
    if score >= 40:
        return f"⭐ {score}점"
    return f"{score}점"


def format_career_display(row: pd.Series) -> str:
    career_text = str(row.get("career_text") or "").strip()
    career_min = row.get("career_min")
    if pd.notna(career_min):
        yr = int(career_min)
        if career_text and str(yr) in career_text:
            return career_text
        return f"{career_text} ({yr}년↑)" if career_text else f"경력 {yr}년↑"
    return career_text or "미표기"


def format_deadline_display(deadline_val: Any) -> str:
    text = str(deadline_val or "").strip() or "상시채용"
    if is_deadline_expired(text):
        return f"[마감됨] {text}"
    return text


def list_report_files(report_dir: Path) -> list[Path]:
    if not report_dir.exists():
        return []
    return sorted(
        report_dir.glob("daily_report_*.html"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def render_job_detail_panel(job_row: pd.Series, key_prefix: str = "detail") -> None:
    """선택한 공고의 상세 정보, 매칭 점수 근거, 통합 플랫폼 배지·다중 링크, 즐겨찾기·진행상태·메모 관리 패널."""
    job_id = int(job_row["id"])
    sources = parse_all_sources(job_row)
    url_map = parse_all_urls(job_row)
    company = str(job_row.get("company") or "미기재")
    title = str(job_row.get("title") or "")
    position_level = str(job_row.get("position_level") or "일반/미지정")
    career_display = format_career_display(job_row)
    location = str(job_row.get("location") or "미기재")
    deadline = str(job_row.get("deadline") or "상시채용")
    expired = is_deadline_expired(deadline)
    matched_kw = str(job_row.get("matched_keyword") or "-")
    collected_at = str(job_row.get("collected_at") or "-")
    description = str(job_row.get("description") or "").strip()
    match_score = int(job_row.get("match_score") or 0)
    score_details = str(job_row.get("score_details") or "").strip()
    current_bookmarked = bool(int(job_row.get("is_bookmarked") or 0))
    current_memo = str(job_row.get("memo") or "")
    current_hidden = bool(int(job_row.get("is_hidden") or 0))
    raw_status = str(job_row.get("status") or "미지원")
    current_status = raw_status if raw_status in APPLICATION_STATUS_OPTIONS else "미지원"

    with st.container(border=True):
        top_left, top_right = st.columns([4.0, 1.0], vertical_alignment="center")
        with top_left:
            score_badge = (
                f":orange-badge[🔥 {match_score}점]"
                if match_score >= 60
                else (f":blue-badge[⭐ {match_score}점]" if match_score >= 40 else f":gray-badge[{match_score}점]")
            )
            platform_badges = [f":blue-badge[{src}]" for src in sources]
            badges = [
                score_badge,
                *platform_badges,
                f":violet-badge[{position_level}]",
                f":green-badge[{current_status}]" if current_status != "미지원" else f":gray-badge[{current_status}]",
            ]
            if expired:
                badges.append(":red-badge[마감됨]")
            if current_hidden:
                badges.append(":orange-badge[숨김됨]")
            st.markdown(" ".join(badges) + f"  **{company}**")
            st.subheader(title)
            if score_details:
                st.caption(f"매칭 점수 근거: {score_details}")

        with top_right:
            hide_label = "복구" if current_hidden else "숨김"
            hide_icon = ":material/visibility:" if current_hidden else ":material/visibility_off:"
            if st.button(
                hide_label,
                icon=hide_icon,
                type="secondary",
                width="stretch",
                key=f"{key_prefix}_hide_btn_{job_id}",
            ):
                toggle_job_hidden(job_id, not current_hidden)
                st.toast(
                    "숨긴 공고를 복구했습니다." if current_hidden else "공고를 숨김 처리했습니다.",
                    icon=hide_icon,
                )
                st.rerun()

        # 플랫폼별 원본 바로가기 링크 버튼 (교차 병합된 다중 플랫폼 링크 모두 제공)
        if url_map:
            with st.container(horizontal=True):
                for idx_u, (plat_name, plat_url) in enumerate(url_map.items()):
                    st.link_button(
                        f"{plat_name} 공고 바로가기",
                        plat_url,
                        icon=":material/open_in_new:",
                        type="primary" if idx_u == 0 else "secondary",
                    )

        meta_cols = st.columns(4)
        meta_cols[0].caption(f"요구 경력: **{career_display}**")
        meta_cols[1].caption(f"근무지: **{location}**")
        deadline_label = f":red[마감됨 ({deadline})]" if expired else f"**{deadline}**"
        meta_cols[2].caption(f"마감일: {deadline_label}")
        meta_cols[3].caption(f"매칭 키워드: **{matched_kw}** · 수집: {collected_at[:10]}")

        st.divider()

        # 즐겨찾기, 진행 상태 및 개인 메모 관리 (DB 즉시 반영)
        with st.form(key=f"{key_prefix}_user_form_{job_id}", border=False):
            form_col1, form_col2, form_col3 = st.columns(
                [1.1, 1.2, 2.7],
                vertical_alignment="bottom",
            )
            with form_col1:
                bm_val = st.toggle(
                    "관심 공고 즐겨찾기",
                    value=current_bookmarked,
                    key=f"{key_prefix}_bm_{job_id}",
                )
            with form_col2:
                status_val = st.selectbox(
                    "지원 진행 상태",
                    options=APPLICATION_STATUS_OPTIONS,
                    index=APPLICATION_STATUS_OPTIONS.index(current_status),
                    key=f"{key_prefix}_status_{job_id}",
                )
            with form_col3:
                memo_val = st.text_input(
                    "개인 메모",
                    value=current_memo,
                    placeholder="지원 일정, 헤드헌터 연락처, 연봉 조건 등 메모를 입력하세요",
                    key=f"{key_prefix}_memo_{job_id}",
                )

            save_clicked = st.form_submit_button(
                "즐겨찾기 · 진행상태 · 메모 저장",
                icon=":material/save:",
                type="secondary",
            )
            if save_clicked:
                save_user_job_update(job_id, bm_val, memo_val, status_val)
                st.toast("즐겨찾기·진행상태·메모가 저장되었습니다.", icon=":material/check_circle:")
                st.rerun()

        if description:
            with st.expander("상세 본문 (주요업무 · 자격요건 · 우대사항)", expanded=True):
                st.text(description)
        else:
            st.caption("상세 본문이 아직 수집되지 않은 공고입니다. 상단 원본 공고 링크에서 상세 내용을 확인하세요.")


def render_monitoring_and_reports_view(config: dict[str, Any]) -> None:
    """수집 실행 이력(crawl_logs) 모니터링 및 일일 HTML 리포트 뷰."""
    logs = load_crawl_logs(str(DB_PATH), limit=10)
    notif_cfg = config.get("notification") or {}
    report_dir = BASE_DIR / str(notif_cfg.get("report_dir") or "reports")
    report_files = list_report_files(report_dir)

    st.subheader(":material/history: 최근 10회 수집 실행 이력 (crawl_logs)")
    if logs:
        latest = logs[0]
        total_new_10 = sum(int(row.get("new_added") or 0) for row in logs)
        success_10 = sum(1 for row in logs if row.get("status") == "SUCCESS")

        m_cols = st.columns(4)
        m_cols[0].metric("최근 실행 시각", str(latest.get("run_at") or "-")[:16], border=True, height="stretch")
        m_cols[1].metric("최근 실행 상태", str(latest.get("status") or "-"), border=True, height="stretch")
        m_cols[2].metric("최근 10회 정상 성공", f"{success_10} / {len(logs)}회", border=True, height="stretch")
        m_cols[3].metric("최근 10회 신규 누적", f"{total_new_10:,}건", border=True, height="stretch")

        logs_df = pd.DataFrame(
            [
                {
                    "실행 ID": row["id"],
                    "실행 일시": row["run_at"],
                    "상태": row["status"],
                    "전체 조회": row["total_fetched"],
                    "신규 추가": row["new_added"],
                    "오류 메시지": row["error_message"] or "-",
                }
                for row in logs
            ]
        )
        st.dataframe(
            logs_df,
            hide_index=True,
            column_config={
                "실행 ID": st.column_config.NumberColumn("ID", width="small"),
                "실행 일시": st.column_config.TextColumn("실행 일시", width="medium"),
                "상태": st.column_config.TextColumn("상태", width="small"),
                "전체 조회": st.column_config.NumberColumn("전체 조회", format="%d건", width="small"),
                "신규 추가": st.column_config.NumberColumn("신규 추가", format="%d건", width="small"),
                "오류 메시지": st.column_config.TextColumn("오류 메시지", width="large"),
            },
            alt="최근 10회 채용공고 수집 실행 이력 테이블",
        )
    else:
        st.info(
            "아직 기록된 수집 이력이 없습니다. 사이드바의 '신규 공고 수집 실행' 또는 `python main.py`를 실행하면 자동으로 기록됩니다.",
            title="수집 이력 없음",
            icon=":material/info:",
        )

    st.divider()

    header_col1, header_col2 = st.columns([3, 1], vertical_alignment="bottom")
    with header_col1:
        st.subheader(":material/summarize: 일일 신규 핵심 공고 HTML 리포트")
    with header_col2:
        if st.button(
            "오늘 리포트 갱신",
            icon=":material/refresh:",
            width="stretch",
            key="btn_regenerate_report",
        ):
            db = JobDatabase(DB_PATH)
            today_str = datetime.now().strftime("%Y-%m-%d")
            today_jobs = db.get_jobs_collected_on(today_str)
            notify_daily_summary(
                config,
                newly_inserted_jobs=[],
                today_jobs=today_jobs,
                crawl_summary={
                    "run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "fetched": len(today_jobs),
                    "inserted": len(today_jobs),
                },
                base_dir=BASE_DIR,
            )
            st.toast("일일 HTML 리포트를 최신 데이터로 갱신했습니다.", icon=":material/check_circle:")
            st.rerun()

    if not report_files:
        st.info(
            "생성된 HTML 리포트가 없습니다. 우측 상단의 '오늘 리포트 갱신'을 누르거나 수집을 실행하면 `reports/daily_report_YYYYMMDD.html`이 생성됩니다.",
            title="리포트 파일 없음",
            icon=":material/description:",
        )
        return

    sel_col, dl_col = st.columns([3, 1], vertical_alignment="bottom")
    with sel_col:
        selected_report = st.selectbox(
            "미리볼 리포트 선택",
            options=report_files,
            format_func=lambda p: f"{p.name} (수정: {datetime.fromtimestamp(p.stat().st_mtime).strftime('%Y-%m-%d %H:%M')})",
            key="selected_html_report",
        )
    html_text = selected_report.read_text(encoding="utf-8")
    with dl_col:
        st.download_button(
            label="HTML 다운로드",
            data=html_text.encode("utf-8"),
            file_name=selected_report.name,
            mime="text/html",
            icon=":material/download:",
            type="primary",
            width="stretch",
            key="btn_download_html_report",
        )

    st.iframe(
        html_text,
        height=620,
        alt="일일 신규 핵심 채용공고 HTML 리포트 미리보기",
    )


# ---------------------------------------------------------------------------
# 데이터 로드
# ---------------------------------------------------------------------------
config = load_yaml_config()
jobs_df, stats = load_jobs_data(str(DB_PATH))

db_sources: set[str] = set()
if not jobs_df.empty:
    for _, r in jobs_df.iterrows():
        db_sources.update(parse_all_sources(r))

available_sources = sorted(
    db_sources
    | set(config.get("active_sites") or ["원티드", "사람인", "잡코리아", "인크루트", "링크드인", "리멤버"])
)
available_positions = list(POSITION_LEVEL_ORDER)

max_score_observed = int(pd.to_numeric(jobs_df["match_score"], errors="coerce").max()) if not jobs_df.empty else 100
score_slider_max = max(100, int(math.ceil(max_score_observed / 10.0) * 10))

# ---------------------------------------------------------------------------
# 사이드바: 검색, 필터, 점수 재계산 및 크롤러 실행 컨트롤
# ---------------------------------------------------------------------------
with st.sidebar:
    st.title(":material/manage_search: 채용공고 필터")

    search_query = st.text_input(
        "키워드 검색",
        placeholder="예: 바이오 전략, 팀장 (공백/쉼표 구분)",
        help="공고 제목, 기업명, 상세 본문, 매칭 키워드를 함께 검색합니다.",
        key="filter_search_query",
    )
    search_mode = st.segmented_control(
        "다중 검색어 결합 조건",
        options=["AND", "OR"],
        default="AND",
        key="filter_search_mode",
    ) or "AND"

    exclude_query = st.text_input(
        "제외 키워드",
        placeholder="예: 파견, 생산직, 계약직",
        help="입력한 단어 중 하나라도 포함된 공고를 실시간으로 제외합니다.",
        key="filter_exclude_query",
    )

    st.divider()

    min_match_score = int(
        st.slider(
            "최소 매칭 점수 (점)",
            min_value=0,
            max_value=score_slider_max,
            value=0,
            step=5,
            help="config.yaml의 scoring_rules 기준으로 계산된 적합도 점수 하한선을 지정합니다.",
            key="filter_min_match_score",
        )
    )
    if st.button(
        "가중치 기준 점수 재계산",
        icon=":material/calculate:",
        width="stretch",
        key="btn_recalc_scores",
    ):
        fresh_cfg = load_yaml_config()
        res = recalculate_all_scores(JobDatabase(DB_PATH), fresh_cfg)
        refresh_data_cache()
        st.toast(
            f"전체 {res['updated_count']}건 점수 재계산 완료 (최고 {res['max_score']}점)",
            icon=":material/check_circle:",
        )
        st.rerun()

    st.divider()

    selected_positions = st.pills(
        "직급 필터",
        options=available_positions,
        default=available_positions,
        selection_mode="multi",
        key="filter_positions",
    )

    career_range = st.slider(
        "최소 요구 경력 범위 (년)",
        min_value=0,
        max_value=20,
        value=(0, 20),
        help="오른쪽 끝(20년)을 선택하면 20년 이상 공고를 모두 포함합니다.",
        key="filter_career_range",
    )
    include_null_career = st.checkbox(
        "경력 미표기(NULL) 공고 포함",
        value=True,
        key="filter_include_null_career",
    )

    selected_sources = st.pills(
        "플랫폼 필터",
        options=available_sources,
        default=available_sources,
        selection_mode="multi",
        key="filter_sources",
    )

    selected_statuses = st.pills(
        "지원 진행 상태",
        options=APPLICATION_STATUS_OPTIONS,
        default=APPLICATION_STATUS_OPTIONS,
        selection_mode="multi",
        key="filter_statuses",
    )

    st.divider()
    st.markdown("**상태 · 마감 · 숨김 필터**")
    exclude_expired = st.checkbox(
        "마감 공고 제외",
        value=True,
        help="마감일이 오늘보다 지난 공고를 목록에서 숨깁니다.",
        key="filter_exclude_expired",
    )
    bookmarked_only = st.toggle(
        "즐겨찾기 공고만 보기",
        value=False,
        key="filter_bookmarked_only",
    )
    recent_7_days_only = st.toggle(
        "최근 7일 이내 수집 공고만 보기",
        value=False,
        key="filter_recent_7_days",
    )
    show_hidden = st.toggle(
        "숨긴 공고 다시 보기",
        value=False,
        help="숨김 처리한 공고를 목록에 다시 표시하고 복구할 수 있습니다.",
        key="filter_show_hidden",
    )

    st.divider()
    st.markdown("**신규 공고 수집**")
    default_active = list(config.get("active_sites") or available_sources)
    crawl_sites = st.pills(
        "수집 대상 플랫폼",
        options=available_sources,
        default=[s for s in default_active if s in available_sources] or available_sources,
        selection_mode="multi",
        key="crawl_sites",
    )
    default_crawl_kws = ", ".join(config.get("search_keywords") or ["바이오", "스마트팜", "R&D 전략"])
    crawl_keywords_raw = st.text_input(
        "수집 키워드 (쉼표 구분)",
        value=default_crawl_kws,
        help="원격 대시보드에서도 config.yaml을 열지 않고 수집 키워드를 바로 변경할 수 있습니다.",
        key="crawl_keywords_input",
    )
    default_max_pages = int((config.get("crawl_options") or {}).get("max_pages_per_keyword", 10))
    crawl_max_pages = int(
        st.number_input(
            "키워드당 최대 페이지",
            min_value=1,
            max_value=20,
            value=min(default_max_pages, 2),
            help="신규 공고가 없는 페이지에 도달하면 설정값보다 먼저 자동 중단됩니다.",
            key="crawl_max_pages",
        )
    )
    crawl_fetch_details = st.checkbox(
        "신규 공고 상세 본문 함께 수집",
        value=True,
        key="crawl_fetch_details",
    )

    run_crawl_clicked = st.button(
        "신규 공고 수집 실행",
        icon=":material/sync:",
        type="primary",
        width="stretch",
        key="btn_run_crawl",
    )

# ---------------------------------------------------------------------------
# 메인 영역: 헤더, 페이지 전환, 크롤러 실행 결과
# ---------------------------------------------------------------------------
st.title(":material/work: 경력직 채용공고 검색 및 관리 대시보드")
st.caption("원티드 · 사람인 · 잡코리아 · 인크루트 · 링크드인 · 리멤버 교차 중복 병합 및 매칭 점수화 대시보드")

active_section = st.segmented_control(
    "화면 선택",
    options=["공고 검색 · 관리", "수집 모니터링 · 일일 리포트"],
    default="공고 검색 · 관리",
    label_visibility="collapsed",
    key="main_section_selector",
) or "공고 검색 · 관리"

quick_start_clicked = False
if int(stats.get("total", 0)) == 0 and not run_crawl_clicked:
    with st.container(border=True):
        qs_left, qs_right = st.columns([3.5, 1.5], vertical_alignment="center")
        with qs_left:
            st.markdown("**아직 수집된 채용공고가 없습니다.**")
            st.caption("Streamlit Cloud 최초 배포 시 로컬 DB는 비어 있습니다. 우측 버튼을 눌러 지금 바로 초기 공고를 수집할 수 있습니다.")
        with qs_right:
            quick_start_clicked = st.button(
                "초기 공고 수집 시작",
                icon=":material/rocket_launch:",
                type="primary",
                width="stretch",
                key="btn_cloud_quick_start",
            )

if run_crawl_clicked or quick_start_clicked:
    parsed_crawl_keywords = [kw.strip() for kw in crawl_keywords_raw.split(",") if kw.strip()]
    if not crawl_sites:
        st.warning("수집 대상 플랫폼을 최소 1개 이상 선택해 주세요.", title="플랫폼 미선택")
    else:
        rc, full_log, added_cnt = run_crawler_subprocess(
            selected_sites=list(crawl_sites),
            max_pages=1 if quick_start_clicked else crawl_max_pages,
            fetch_details=False if quick_start_clicked else crawl_fetch_details,
            keywords=parsed_crawl_keywords or None,
        )
        st.session_state["last_crawl_log"] = full_log
        if rc == 0:
            st.session_state["last_crawl_summary"] = (
                f"수집 완료 ({datetime.now().strftime('%H:%M:%S')}): 신규 공고 {added_cnt}건이 추가되고 중복 병합·점수화가 반영되었습니다."
            )
            refresh_data_cache()
            st.rerun()
        else:
            st.session_state["last_crawl_summary"] = f"수집 오류 발생 (종료 코드 {rc})"

if st.session_state["last_crawl_summary"]:
    st.info(st.session_state["last_crawl_summary"], icon=":material/info:")
    if st.session_state["last_crawl_log"]:
        with st.expander("최근 수집 실행 로그 보기", expanded=False):
            st.code(st.session_state["last_crawl_log"], language="text")

# ---------------------------------------------------------------------------
# 섹션 분기
# ---------------------------------------------------------------------------
if active_section == "수집 모니터링 · 일일 리포트":
    render_monitoring_and_reports_view(config)
else:
    # 단일 패스로 필터링 및 정렬 수행 (중복 호출 제거)
    current_sort_by = st.session_state.get("sort_by_select") or SORT_OPTIONS[0]
    filtered_df = filter_and_sort_jobs(
        jobs_df,
        search_query=search_query,
        search_mode=search_mode,
        exclude_query=exclude_query,
        selected_positions=list(selected_positions) if selected_positions else [],
        career_range=career_range,
        include_null_career=include_null_career,
        selected_sources=list(selected_sources) if selected_sources else [],
        selected_statuses=list(selected_statuses) if selected_statuses else [],
        min_match_score=min_match_score,
        bookmarked_only=bookmarked_only,
        recent_7_days_only=recent_7_days_only,
        exclude_expired=exclude_expired,
        show_hidden=show_hidden,
        sort_by=current_sort_by,
    )

    by_source = stats.get("by_source") or {}
    source_summary_text = (
        " · ".join(f"{src} {cnt}" for src, cnt in by_source.items())
        if by_source
        else "수집 데이터 없음"
    )
    hidden_cnt = int(stats.get("hidden_count", 0))
    multi_cnt = int(stats.get("multi_platform_count", 0))

    kpi_cols = st.columns(4)
    with kpi_cols[0]:
        st.metric(
            label="총 누적 공고 수",
            value=f"{stats.get('total', 0):,}건",
            delta=f"필터 결과 {len(filtered_df):,}건 (숨김 {hidden_cnt}건)",
            delta_color="off",
            border=True,
            height="stretch",
        )
    with kpi_cols[1]:
        st.metric(
            label="오늘 신규 수집",
            value=f"{stats.get('today_count', 0):,}건",
            delta=f"본문 보유 {stats.get('description_count', 0):,}건",
            delta_color="off",
            border=True,
            height="stretch",
        )
    with kpi_cols[2]:
        st.metric(
            label="즐겨찾기 · 다중플랫폼",
            value=f"{stats.get('bookmarked_count', 0):,}건",
            delta=f"동시 게재 병합 {multi_cnt:,}건",
            delta_color="off",
            border=True,
            height="stretch",
        )
    with kpi_cols[3]:
        st.metric(
            label="플랫폼별 분포",
            value=f"{len(by_source)}개 플랫폼",
            delta=source_summary_text,
            delta_color="off",
            border=True,
            height="stretch",
        )

    if not jobs_df.empty:
        with st.expander("플랫폼별 · 직급별 공고 분포 차트", expanded=False):
            chart_col1, chart_col2 = st.columns(2)
            with chart_col1:
                st.markdown("**플랫폼별 누적 공고 수 (병합 포함)**")
                src_df = pd.DataFrame(
                    [{"플랫폼": k, "공고 수": v} for k, v in by_source.items()]
                )
                st.bar_chart(src_df, x="플랫폼", y="공고 수", alt="플랫폼별 누적 채용공고 수 막대 차트")
            with chart_col2:
                st.markdown("**분류 직급별 공고 수 (현재 필터 기준)**")
                target_for_chart = filtered_df if not filtered_df.empty else jobs_df
                lvl_df = (
                    target_for_chart["position_level"]
                    .fillna("일반/미지정")
                    .value_counts()
                    .rename_axis("분류 직급")
                    .reset_index(name="공고 수")
                )
                st.bar_chart(lvl_df, x="분류 직급", y="공고 수", alt="분류 직급별 채용공고 수 막대 차트")

    st.divider()

    # 목록 컨트롤 바: 정렬(기본 매칭 점수 높은순), 보기 모드, 엑셀/CSV 다운로드
    bar_col1, bar_col2, bar_col3, bar_col4 = st.columns(
        [2.6, 1.4, 1.0, 1.0],
        vertical_alignment="bottom",
    )
    with bar_col1:
        st.segmented_control(
            "정렬 기준",
            options=SORT_OPTIONS,
            default=SORT_OPTIONS[0],
            key="sort_by_select",
        )
    with bar_col2:
        view_mode = st.segmented_control(
            "보기 방식",
            options=["테이블 뷰", "카드 뷰"],
            default="테이블 뷰",
            key="view_mode_select",
        ) or "테이블 뷰"

    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M")
    with bar_col3:
        st.download_button(
            label="Excel (.xlsx)",
            data=to_excel_bytes(filtered_df) if not filtered_df.empty else b"",
            file_name=f"recruit_jobs_{timestamp_str}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            icon=":material/download:",
            disabled=filtered_df.empty,
            width="stretch",
            key="btn_download_xlsx",
        )
    with bar_col4:
        st.download_button(
            label="CSV (.csv)",
            data=to_csv_bytes(filtered_df) if not filtered_df.empty else b"",
            file_name=f"recruit_jobs_{timestamp_str}.csv",
            mime="text/csv",
            icon=":material/csv:",
            disabled=filtered_df.empty,
            width="stretch",
            key="btn_download_csv",
        )

    if filtered_df.empty:
        active_filter_notes: list[str] = []
        if search_query.strip():
            active_filter_notes.append(f"키워드 검색='{search_query.strip()}' ({search_mode})")
        if exclude_query.strip():
            active_filter_notes.append(f"제외 키워드='{exclude_query.strip()}'")
        if min_match_score > 0:
            active_filter_notes.append(f"최소 매칭 점수 >= {min_match_score}점")
        if not selected_positions:
            active_filter_notes.append("직급 필터 미선택(0개)")
        elif len(selected_positions) < len(available_positions):
            active_filter_notes.append(f"직급={', '.join(selected_positions)}")
        if career_range != (0, 20) or not include_null_career:
            active_filter_notes.append(
                f"경력 {career_range[0]}~{career_range[1]}년 (미표기 {'포함' if include_null_career else '제외'})"
            )
        if not selected_sources:
            active_filter_notes.append("플랫폼 필터 미선택(0개)")
        elif len(selected_sources) < len(available_sources):
            active_filter_notes.append(f"플랫폼={', '.join(selected_sources)}")
        if not selected_statuses:
            active_filter_notes.append("지원 진행 상태 미선택(0개)")
        elif len(selected_statuses) < len(APPLICATION_STATUS_OPTIONS):
            active_filter_notes.append(f"진행상태={', '.join(selected_statuses)}")
        if bookmarked_only:
            active_filter_notes.append("즐겨찾기 공고만 보기=ON")
        if recent_7_days_only:
            active_filter_notes.append("최근 7일 이내만 보기=ON")

        msg = "현재 필터 조건에 일치하는 공고가 없습니다."
        if active_filter_notes and int(stats.get("total", 0)) > 0:
            msg += f"\n\n**현재 적용 중인 필터**: {' · '.join(active_filter_notes)}"
        st.info(msg, title="검색 결과 없음", icon=":material/search_off:")

        if int(stats.get("total", 0)) > 0:
            st.button(
                "모든 필터 초기화 (전체 공고 보기)",
                icon=":material/filter_alt_off:",
                type="primary",
                on_click=reset_all_filters,
                key="btn_reset_all_filters_main",
            )
    else:
        st.caption(
            f"필터링 결과: 총 **{len(filtered_df):,}건** "
            "(좌측 체크박스로 여러 공고를 선택해 즐겨찾기·숨김·지원상태를 일괄 처리하거나, 단일 선택으로 하단 상세 패널을 확인하세요.)"
        )

        if view_mode == "테이블 뷰":
            st.session_state["_visible_table_jobs"] = [
                (int(row["id"]), int(row.get("is_hidden") or 0))
                for _, row in filtered_df.iterrows()
            ]
            # 테이블 상단에 일괄 처리 툴바 슬롯 예약
            bulk_action_slot = st.container()

            display_df = pd.DataFrame(
                {
                    "매칭 점수": filtered_df["match_score"].map(format_score_label),
                    "즐겨찾기": filtered_df["is_bookmarked"].map(lambda v: "★" if int(v or 0) == 1 else "☆"),
                    "통합 플랫폼": filtered_df.apply(lambda r: ", ".join(parse_all_sources(r)), axis=1),
                    "진행상태": filtered_df["status"].fillna("미지원"),
                    "기업명": filtered_df["company"].fillna(""),
                    "공고 제목": filtered_df["title"].fillna(""),
                    "요구 경력": filtered_df.apply(format_career_display, axis=1),
                    "분류 직급": filtered_df["position_level"].fillna("일반/미지정"),
                    "점수 근거": filtered_df["score_details"].fillna("").map(
                        lambda s: s if len(s) <= 32 else s[:31] + "…"
                    ),
                    "근무지": filtered_df["location"].fillna(""),
                    "마감일": filtered_df["deadline"].map(format_deadline_display),
                    "원본 공고": filtered_df["url"].fillna(""),
                    "숨김 관리": filtered_df["is_hidden"].map(
                        lambda v: ":material/visibility: 복구" if int(v or 0) == 1 else ":material/visibility_off: 숨김"
                    ),
                }
            )

            selection_event = st.dataframe(
                display_df,
                column_config={
                    "매칭 점수": st.column_config.TextColumn("점수", width="small", pinned=True),
                    "즐겨찾기": st.column_config.TextColumn("관심", width="small"),
                    "통합 플랫폼": st.column_config.TextColumn("플랫폼", width="small"),
                    "진행상태": st.column_config.TextColumn("상태", width="small"),
                    "기업명": st.column_config.TextColumn("기업명", width="medium"),
                    "공고 제목": st.column_config.TextColumn("공고 제목", width="large"),
                    "요구 경력": st.column_config.TextColumn("요구 경력", width="small"),
                    "분류 직급": st.column_config.TextColumn("분류 직급", width="small"),
                    "점수 근거": st.column_config.TextColumn("점수 근거", width="medium"),
                    "근무지": st.column_config.TextColumn("근무지", width="small"),
                    "마감일": st.column_config.TextColumn("마감일", width="small"),
                    "원본 공고": st.column_config.LinkColumn(
                        "바로가기",
                        display_text="열기",
                        width="small",
                    ),
                    "숨김 관리": st.column_config.ButtonColumn(
                        "숨김",
                        width="small",
                        on_click=handle_table_hide_click,
                        key="row_hide_action",
                    ),
                },
                hide_index=True,
                on_select="rerun",
                selection_mode="multi-row",
                height=430,
                alt="매칭 점수 순으로 정렬된 경력직 채용공고 목록 테이블",
                key="jobs_table",
            )

            selected_rows = selection_event.selection.rows if selection_event else []
            selected_job_ids = [
                int(filtered_df.iloc[idx]["id"])
                for idx in selected_rows
                if 0 <= idx < len(filtered_df)
            ]

            with bulk_action_slot:
                if selected_job_ids:
                    with st.container(border=True):
                        b_col1, b_col2, b_col3, b_col4, b_col5 = st.columns(
                            [1.5, 1.2, 1.1, 1.3, 1.3],
                            vertical_alignment="bottom",
                        )
                        with b_col1:
                            st.markdown(f"**선택 공고 {len(selected_job_ids)}건 일괄 처리**")
                        with b_col2:
                            if st.button(
                                "즐겨찾기 등록",
                                icon=":material/star:",
                                type="secondary",
                                width="stretch",
                                key="btn_bulk_bookmark",
                            ):
                                updated_cnt = JobDatabase(DB_PATH).bulk_set_bookmark(selected_job_ids, True)
                                refresh_data_cache()
                                st.toast(f"{updated_cnt}건 즐겨찾기 등록 완료", icon=":material/star:")
                                st.rerun()
                        with b_col3:
                            if st.button(
                                "숨김 처리",
                                icon=":material/visibility_off:",
                                type="secondary",
                                width="stretch",
                                key="btn_bulk_hide",
                            ):
                                updated_cnt = JobDatabase(DB_PATH).bulk_set_hidden(selected_job_ids, True)
                                refresh_data_cache()
                                st.toast(f"{updated_cnt}건 숨김 처리 완료", icon=":material/visibility_off:")
                                st.rerun()
                        with b_col4:
                            bulk_target_status = st.selectbox(
                                "일괄 변경 지원 상태",
                                options=APPLICATION_STATUS_OPTIONS,
                                label_visibility="collapsed",
                                key="bulk_status_select",
                            )
                        with b_col5:
                            if st.button(
                                "지원상태 일괄 변경",
                                icon=":material/sync_alt:",
                                type="primary",
                                width="stretch",
                                key="btn_bulk_status",
                            ):
                                updated_cnt = JobDatabase(DB_PATH).bulk_update_status(
                                    selected_job_ids, bulk_target_status
                                )
                                refresh_data_cache()
                                st.toast(
                                    f"{updated_cnt}건 지원상태를 '{bulk_target_status}'(으)로 변경했습니다.",
                                    icon=":material/check_circle:",
                                )
                                st.rerun()

            if len(selected_rows) == 1:
                selected_idx = selected_rows[0]
            else:
                default_detail_idx = selected_rows[0] if selected_rows else 0
                job_options = list(range(len(filtered_df)))
                selected_idx = st.selectbox(
                    "상세 보기 및 상태·메모 편집 공고 선택",
                    options=job_options,
                    index=default_detail_idx if default_detail_idx < len(job_options) else 0,
                    format_func=lambda i: (
                        f"[{int(filtered_df.iloc[i]['match_score'] or 0)}점 | "
                        f"{', '.join(parse_all_sources(filtered_df.iloc[i]))}] "
                        f"{filtered_df.iloc[i]['company']} — {filtered_df.iloc[i]['title']}"
                    ),
                    key="detail_job_selector",
                )

            st.markdown("### :material/description: 선택 공고 상세 및 관리")
            render_job_detail_panel(filtered_df.iloc[selected_idx], key_prefix="table_detail")

        else:
            page_size = 10
            total_pages = max(1, math.ceil(len(filtered_df) / page_size))
            current_page = min(int(st.session_state.get("card_page", 1)), total_pages)

            p_col1, p_col2, p_col3 = st.columns([1, 2, 1], vertical_alignment="center")
            with p_col2:
                current_page = int(
                    st.number_input(
                        f"페이지 선택 (총 {total_pages}페이지)",
                        min_value=1,
                        max_value=total_pages,
                        value=current_page,
                        key="card_page_input",
                    )
                )
                st.session_state["card_page"] = current_page

            start_idx = (current_page - 1) * page_size
            page_slice = filtered_df.iloc[start_idx : start_idx + page_size]

            for _, row in page_slice.iterrows():
                render_job_detail_panel(row, key_prefix="card")
