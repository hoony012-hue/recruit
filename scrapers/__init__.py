from scrapers.base_scraper import BaseScraper, JobPosting
from scrapers.incruit_scraper import IncruitScraper
from scrapers.jobkorea_scraper import JobKoreaScraper
from scrapers.linkedin_scraper import LinkedInScraper
from scrapers.remember_scraper import RememberScraper
from scrapers.target_scraper import SaraminScraper, create_scraper, create_scrapers
from scrapers.wanted_scraper import WantedScraper

__all__ = [
    "BaseScraper",
    "JobPosting",
    "SaraminScraper",
    "WantedScraper",
    "JobKoreaScraper",
    "IncruitScraper",
    "LinkedInScraper",
    "RememberScraper",
    "create_scraper",
    "create_scrapers",
]
