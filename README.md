# 경력직 채용공고 자동 수집 및 검색 대시보드 (Recruit)

원티드, 사람인, 잡코리아, 인크루트, 링크드인(비로그인 공개 검색)의 경력직 채용공고를 통합 수집하고, SQLite 저장·일일 핵심 공고 리포트 생성·Streamlit 대시보드 검색 및 지원 현황 관리를 지원하는 로컬 파이프라인입니다.

## 프로젝트 구조
- `config.yaml`: 활성 플랫폼(`active_sites`), 검색/제외 키워드, 직급 분류 규칙, 크롤링 및 리포트/알림 설정
- `scrapers/`:
  - `base_scraper.py`: 공통 HTTP 헤더, 랜덤 딜레이, 재시도, 경력 연수 추출 및 직급 분류
  - `target_scraper.py`: 사람인 수집기 및 플랫폼 팩토리
  - `wanted_scraper.py`: 원티드 공개 JSON API 수집기
  - `jobkorea_scraper.py`: 잡코리아 수집기
  - `incruit_scraper.py`: 인크루트 수집기
  - `linkedin_scraper.py`: 링크드인 비로그인 공개 검색 전용 수집기
- `database.py`: SQLite(`data/jobs.db`) 초기화, 안전 마이그레이션, URL 중복 방지 Upsert, `crawl_logs` 실행 이력 및 즐겨찾기/메모/숨김/진행상태 관리
- `notifier.py`: 일일 핵심 신규 공고 HTML 리포트(`reports/daily_report_YYYYMMDD.html`) 생성 및 선택적 SMTP 이메일 알림
- `main.py`: 다중 플랫폼 수집 및 리포트 실행 진입점
- `app.py` / `dashboard_utils.py`: Streamlit 검색·필터·모니터링·엑셀/CSV 내보내기 대시보드
- `run_app.bat` / `run_crawl.bat` / `register_scheduler.ps1`: Windows 실행 및 매일 08:30 작업 스케줄러 등록 스크립트

## 실행 방법
```bash
pip install -r requirements.txt

# 수동 수집 실행
python main.py

# Streamlit 대시보드 실행 (또는 run_app.bat 더블클릭)
python -m streamlit run app.py
```

## Windows 매일 오전 8시 30분 자동 수집 등록
```powershell
powershell -ExecutionPolicy Bypass -File .\register_scheduler.ps1
```
