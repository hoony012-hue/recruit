from __future__ import annotations

import html
import logging
import os
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

POSITION_PRIORITY: dict[str, int] = {
    "임원/C-Level": 0,
    "팀장/리드": 1,
    "차장/부장": 2,
    "수석/책임/시니어": 3,
    "일반/미지정": 4,
}

POSITION_BADGE_STYLES: dict[str, tuple[str, str]] = {
    "임원/C-Level": ("#7C2D12", "#FFEDD5"),
    "팀장/리드": ("#1E3A8A", "#DBEAFE"),
    "차장/부장": ("#065F46", "#D1FAE5"),
    "수석/책임/시니어": ("#5B21B6", "#EDE9FE"),
    "일반/미지정": ("#334155", "#F1F5F9"),
}


def filter_target_jobs(
    jobs: list[dict[str, Any]],
    target_positions: list[str],
    must_include_keywords: list[str],
) -> list[dict[str, Any]]:
    """target_positions 및 must_include_keywords 조건에 맞는 핵심 공고 추출."""
    pos_set = {p.strip() for p in target_positions if p and p.strip()}
    kw_list = [k.strip().lower() for k in must_include_keywords if k and k.strip()]

    matched: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for job in jobs:
        url = str(job.get("url") or "")
        if url and url in seen_urls:
            continue
        if int(job.get("is_hidden") or 0) == 1:
            continue

        level = str(job.get("position_level") or "일반/미지정")
        if pos_set and level not in pos_set:
            continue

        if kw_list:
            corpus = " ".join(
                str(job.get(field) or "")
                for field in ("title", "company", "description", "matched_keyword")
            ).lower()
            if not any(kw in corpus for kw in kw_list):
                continue

        if url:
            seen_urls.add(url)
        matched.append(job)

    matched.sort(
        key=lambda j: (
            POSITION_PRIORITY.get(str(j.get("position_level") or "일반/미지정"), 99),
            -(int(j["career_min"]) if j.get("career_min") is not None else -1),
            str(j.get("collected_at") or ""),
        )
    )
    return matched


def _format_career(job: dict[str, Any]) -> str:
    career_text = str(job.get("career_text") or "").strip()
    career_min = job.get("career_min")
    if career_min is not None:
        if career_text and str(career_min) in career_text:
            return career_text
        return f"{career_text} ({career_min}년↑)" if career_text else f"경력 {career_min}년↑"
    return career_text or "미표기"


def build_html_report(
    matched_jobs: list[dict[str, Any]],
    *,
    run_at: str,
    total_fetched: int,
    new_added: int,
    new_urls: set[str],
    target_positions: list[str],
    must_include_keywords: list[str],
) -> str:
    """일일 신규 핵심 채용공고 요약 HTML 리포트 문자열 생성."""
    date_label = run_at[:10]
    pos_text = ", ".join(target_positions) if target_positions else "전체"
    kw_text = ", ".join(must_include_keywords) if must_include_keywords else "전체 검색 키워드"

    by_source: dict[str, int] = {}
    for job in matched_jobs:
        src = str(job.get("source") or "미지정")
        by_source[src] = by_source.get(src, 0) + 1
    source_summary = " · ".join(f"{src} {cnt}건" for src, cnt in by_source.items()) or "없음"

    rows_html: list[str] = []
    for idx, job in enumerate(matched_jobs, start=1):
        level = str(job.get("position_level") or "일반/미지정")
        fg, bg = POSITION_BADGE_STYLES.get(level, ("#334155", "#F1F5F9"))
        is_brand_new = str(job.get("url") or "") in new_urls
        new_badge = (
            '<span style="display:inline-block;margin-left:6px;padding:1px 6px;'
            'border-radius:999px;background:#DCFCE7;color:#166534;font-size:11px;'
            'font-weight:700;">NEW</span>'
            if is_brand_new
            else ""
        )
        safe_url = html.escape(str(job.get("url") or ""), quote=True)
        safe_title = html.escape(str(job.get("title") or ""))
        safe_company = html.escape(str(job.get("company") or "미기재"))
        safe_source = html.escape(str(job.get("source") or "-"))
        safe_career = html.escape(_format_career(job))
        safe_loc = html.escape(str(job.get("location") or "-"))
        safe_deadline = html.escape(str(job.get("deadline") or "상시채용"))
        safe_kw = html.escape(str(job.get("matched_keyword") or "-"))
        desc_raw = str(job.get("description") or "").strip()
        desc_snippet = html.escape(desc_raw[:160] + ("…" if len(desc_raw) > 160 else "")) if desc_raw else ""
        snippet_block = (
            f'<div style="margin-top:4px;font-size:12px;color:#475569;line-height:1.45;">{desc_snippet}</div>'
            if desc_snippet
            else ""
        )

        rows_html.append(
            f"""
            <tr>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;text-align:center;color:#64748B;">{idx}</td>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;white-space:nowrap;font-weight:600;color:#1D4ED8;">{safe_source}</td>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;white-space:nowrap;">
                <span style="display:inline-block;padding:2px 8px;border-radius:999px;background:{bg};color:{fg};font-size:12px;font-weight:600;">{html.escape(level)}</span>
              </td>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;font-weight:600;color:#0F172A;">{safe_company}</td>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;">
                <a href="{safe_url}" target="_blank" rel="noopener noreferrer" style="color:#0F172A;text-decoration:none;font-weight:600;">{safe_title}</a>{new_badge}
                <div style="margin-top:2px;font-size:11px;color:#64748B;">키워드: {safe_kw}</div>
                {snippet_block}
              </td>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;white-space:nowrap;">{safe_career}</td>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;white-space:nowrap;">{safe_loc}</td>
              <td style="padding:10px 8px;border-bottom:1px solid #E2E8F0;white-space:nowrap;">{safe_deadline}</td>
            </tr>
            """
        )

    if rows_html:
        body_section = f"""
        <div style="overflow-x:auto;">
          <table style="width:100%;border-collapse:collapse;font-size:13px;background:#FFFFFF;border:1px solid #CBD5E1;border-radius:8px;overflow:hidden;">
            <thead>
              <tr style="background:#F1F5F9;color:#334155;text-align:left;">
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;text-align:center;width:42px;">No</th>
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;width:72px;">플랫폼</th>
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;width:120px;">분류 직급</th>
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;width:150px;">기업명</th>
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;">공고 제목 및 요약</th>
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;width:105px;">요구 경력</th>
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;width:110px;">근무지</th>
                <th style="padding:10px 8px;border-bottom:1px solid #CBD5E1;width:95px;">마감일</th>
              </tr>
            </thead>
            <tbody>
              {''.join(rows_html)}
            </tbody>
          </table>
        </div>
        """
    else:
        body_section = """
        <div style="padding:28px;text-align:center;background:#F8FAFC;border:1px dashed #CBD5E1;border-radius:8px;color:#475569;">
          오늘 설정된 핵심 직급/키워드 조건에 해당하는 신규 공고가 없습니다.
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>일일 경력직 핵심 채용공고 리포트 ({html.escape(date_label)})</title>
</head>
<body style="margin:0;padding:24px;background:#F8FAFC;font-family:'Malgun Gothic','Apple SD Gothic Neo',sans-serif;color:#0F172A;">
  <div style="max-width:1160px;margin:0 auto;">
    <div style="background:#0F172A;color:#F8FAFC;padding:20px 24px;border-radius:10px;margin-bottom:16px;">
      <div style="font-size:12px;color:#94A3B8;margin-bottom:4px;">경력직 채용공고 자동 수집 리포트</div>
      <h1 style="margin:0;font-size:21px;">{html.escape(date_label)} 핵심 채용공고 요약</h1>
      <div style="margin-top:8px;font-size:12px;color:#CBD5E1;">
        생성 시각: {html.escape(run_at)} · 대상 직급: {html.escape(pos_text)} · 필수 키워드: {html.escape(kw_text)}
      </div>
    </div>

    <div style="display:flex;flex-wrap:wrap;gap:12px;margin-bottom:18px;">
      <div style="flex:1;min-width:180px;background:#FFFFFF;border:1px solid #CBD5E1;border-radius:8px;padding:14px 16px;">
        <div style="font-size:12px;color:#64748B;">당일 핵심 맞춤 공고</div>
        <div style="font-size:24px;font-weight:700;color:#1D4ED8;margin-top:4px;">{len(matched_jobs)}건</div>
      </div>
      <div style="flex:1;min-width:180px;background:#FFFFFF;border:1px solid #CBD5E1;border-radius:8px;padding:14px 16px;">
        <div style="font-size:12px;color:#64748B;">금번 실행 신규 추가</div>
        <div style="font-size:24px;font-weight:700;color:#059669;margin-top:4px;">{new_added}건</div>
      </div>
      <div style="flex:1;min-width:180px;background:#FFFFFF;border:1px solid #CBD5E1;border-radius:8px;padding:14px 16px;">
        <div style="font-size:12px;color:#64748B;">금번 실행 전체 조회</div>
        <div style="font-size:24px;font-weight:700;color:#0F172A;margin-top:4px;">{total_fetched}건</div>
      </div>
      <div style="flex:1.4;min-width:220px;background:#FFFFFF;border:1px solid #CBD5E1;border-radius:8px;padding:14px 16px;">
        <div style="font-size:12px;color:#64748B;">핵심 공고 플랫폼 분포</div>
        <div style="font-size:14px;font-weight:600;color:#334155;margin-top:10px;">{html.escape(source_summary)}</div>
      </div>
    </div>

    {body_section}

    <div style="margin-top:18px;font-size:11px;color:#64748B;text-align:right;">
      Recruit Pipeline Stage 3 · 자동 생성된 HTML 리포트
    </div>
  </div>
</body>
</html>
"""


def save_daily_report(
    html_content: str,
    report_dir: Path,
    ref_date: Optional[datetime] = None,
) -> Path:
    """reports/daily_report_YYYYMMDD.html 파일로 저장."""
    report_dir.mkdir(parents=True, exist_ok=True)
    dt = ref_date or datetime.now()
    filename = f"daily_report_{dt.strftime('%Y%m%d')}.html"
    output_path = report_dir / filename
    output_path.write_text(html_content, encoding="utf-8")
    return output_path


def send_email_alert(
    html_content: str,
    matched_jobs: list[dict[str, Any]],
    email_cfg: dict[str, Any],
    date_label: str,
) -> tuple[bool, str]:
    """SMTP 설정이 활성화된 경우 신규 핵심 공고 요약 메일 발송."""
    if not email_cfg.get("enabled", False):
        return False, "이메일 알림 비활성화(email_alert.enabled=false)"

    if not matched_jobs:
        return False, "발송 대상 신규 핵심 공고 없음(0건)"

    sender = (email_cfg.get("sender_email") or os.environ.get("SMTP_SENDER_EMAIL", "")).strip()
    password = (email_cfg.get("app_password") or os.environ.get("SMTP_APP_PASSWORD", "")).strip()
    recipient = (email_cfg.get("recipient_email") or os.environ.get("SMTP_RECIPIENT_EMAIL", "")).strip()
    smtp_host = (email_cfg.get("smtp_host") or "smtp.gmail.com").strip()
    smtp_port = int(email_cfg.get("smtp_port") or 587)
    use_tls = bool(email_cfg.get("use_tls", True))

    if not sender or not password or not recipient:
        return False, "SMTP 발신/수신 이메일 또는 앱 비밀번호 미설정으로 발송 생략"

    subject = f"[경력직 채용 리포트] {date_label} 신규 핵심 공고 {len(matched_jobs)}건"
    plain_lines = [f"{date_label} 신규 핵심 채용공고 {len(matched_jobs)}건 요약", ""]
    for idx, job in enumerate(matched_jobs, start=1):
        plain_lines.append(
            f"{idx}. [{job.get('source')}] [{job.get('position_level')}] "
            f"{job.get('company')} - {job.get('title')} ({_format_career(job)})\n"
            f"   링크: {job.get('url')}"
        )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText("\n".join(plain_lines), "plain", "utf-8"))
    msg.attach(MIMEText(html_content, "html", "utf-8"))

    try:
        if smtp_port == 465 and not use_tls:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
                server.login(sender, password)
                server.sendmail(sender, [r.strip() for r in recipient.split(",") if r.strip()], msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                if use_tls:
                    server.starttls()
                server.login(sender, password)
                server.sendmail(sender, [r.strip() for r in recipient.split(",") if r.strip()], msg.as_string())
        return True, f"이메일 발송 성공 ({recipient})"
    except Exception as exc:
        logger.error("이메일 발송 실패: %s", exc)
        return False, f"이메일 발송 실패: {exc}"


def notify_daily_summary(
    config: dict[str, Any],
    *,
    newly_inserted_jobs: list[dict[str, Any]],
    today_jobs: list[dict[str, Any]],
    crawl_summary: dict[str, Any],
    base_dir: Path,
) -> dict[str, Any]:
    """수집 완료 후 당일 핵심 공고 HTML 리포트 생성, 콘솔 요약 출력, 선택적 메일 발송 수행."""
    notif_cfg = config.get("notification") or {}
    if not notif_cfg.get("enabled", True):
        return {
            "enabled": False,
            "matched_count": 0,
            "new_matched_count": 0,
            "report_path": None,
            "email_sent": False,
            "email_message": "notification.enabled=false",
        }

    target_positions: list[str] = list(
        notif_cfg.get("target_positions")
        or ["임원/C-Level", "팀장/리드", "차장/부장", "수석/책임/시니어"]
    )
    must_include_keywords: list[str] = list(notif_cfg.get("must_include_keywords") or [])
    output_html = bool(notif_cfg.get("output_html_report", True))
    report_dir = base_dir / str(notif_cfg.get("report_dir") or "reports")

    now = datetime.now()
    run_at = str(crawl_summary.get("run_at") or now.strftime("%Y-%m-%d %H:%M:%S"))
    new_urls = {str(j.get("url") or "") for j in newly_inserted_jobs if j.get("url")}

    # 일일 HTML 리포트는 당일 수집된 전체 공고(신규 포함) 중 핵심 직급 대상 집계
    combined_today = list(newly_inserted_jobs) + list(today_jobs)
    daily_matched = filter_target_jobs(combined_today, target_positions, must_include_keywords)
    new_run_matched = filter_target_jobs(newly_inserted_jobs, target_positions, must_include_keywords)

    html_content = build_html_report(
        daily_matched,
        run_at=run_at,
        total_fetched=int(crawl_summary.get("fetched", 0)),
        new_added=int(crawl_summary.get("inserted", 0)),
        new_urls=new_urls,
        target_positions=target_positions,
        must_include_keywords=must_include_keywords,
    )

    report_path: Optional[Path] = None
    if output_html:
        report_path = save_daily_report(html_content, report_dir, ref_date=now)

    # 이메일 알림은 금번 실행에서 신규 핵심 공고가 1건 이상 발견된 경우에만 발송
    email_cfg = notif_cfg.get("email_alert") or {}
    email_sent, email_msg = send_email_alert(
        html_content,
        new_run_matched,
        email_cfg,
        date_label=now.strftime("%Y-%m-%d"),
    )

    print("\n" + "=" * 76, flush=True)
    print("일일 핵심 신규 공고 리포트 요약 (notifier.py)", flush=True)
    print("=" * 76, flush=True)
    print(f"- 대상 직급 조건     : {', '.join(target_positions)}", flush=True)
    print(f"- 당일 핵심 공고 수  : {len(daily_matched)}건 (금번 실행 신규 핵심: {len(new_run_matched)}건)", flush=True)
    if report_path:
        print(f"- HTML 리포트 생성   : {report_path}", flush=True)
    print(f"- 이메일 알림 상태   : {email_msg}", flush=True)

    if daily_matched:
        print("- 주요 핵심 공고 미리보기 (상위 5건):", flush=True)
        for idx, job in enumerate(daily_matched[:5], start=1):
            tag = "[NEW] " if str(job.get("url") or "") in new_urls else ""
            print(
                f"    {idx}. {tag}[{job.get('source')}] [{job.get('position_level')}] "
                f"{job.get('company')} — {job.get('title')} ({_format_career(job)})",
                flush=True,
            )

    return {
        "enabled": True,
        "matched_count": len(daily_matched),
        "new_matched_count": len(new_run_matched),
        "report_path": str(report_path) if report_path else None,
        "email_sent": email_sent,
        "email_message": email_msg,
    }
