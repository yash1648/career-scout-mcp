"""Job-portal adapters (one module per portal, common fetch/health protocol)."""

from career_scout.adapters.adzuna import AdzunaAdapter
from career_scout.adapters.arbeitnow import ArbeitnowAdapter
from career_scout.adapters.ats_boards import ATSBoardsAdapter
from career_scout.adapters.browser import BrowserAdapter
from career_scout.adapters.exa import ExaAdapter
from career_scout.adapters.freshersworld import FreshersworldAdapter
from career_scout.adapters.hasjob import HasjobAdapter
from career_scout.adapters.himalayas import HimalayasAdapter
from career_scout.adapters.hirist import HiristAdapter
from career_scout.adapters.instahyre import InstahyreAdapter
from career_scout.adapters.jobicy import JobicyAdapter
from career_scout.adapters.python_org_rss import PythonOrgRssAdapter
from career_scout.adapters.remoteok import RemoteOKAdapter
from career_scout.adapters.remotive import RemotiveAdapter
from career_scout.adapters.scrapling import (
    BaytScraplingAdapter,
    FounditScraplingAdapter,
    LinkedInViewAdapter,
    NaukriScraplingAdapter,
    ScraplingAdapter,
    ScraplingConfig,
    create_scrapling_adapter,
)
from career_scout.adapters.weworkremotely import WeWorkRemotelyAdapter

__all__ = [
    "ATSBoardsAdapter",
    "AdzunaAdapter",
    "ArbeitnowAdapter",
    "BaytScraplingAdapter",
    "BrowserAdapter",
    "ExaAdapter",
    "FounditScraplingAdapter",
    "FreshersworldAdapter",
    "HasjobAdapter",
    "HimalayasAdapter",
    "HiristAdapter",
    "InstahyreAdapter",
    "JobicyAdapter",
    "LinkedInViewAdapter",
    "NaukriScraplingAdapter",
    "PythonOrgRssAdapter",
    "RemoteOKAdapter",
    "RemotiveAdapter",
    "ScraplingAdapter",
    "ScraplingConfig",
    "WeWorkRemotelyAdapter",
    "create_scrapling_adapter",
]
