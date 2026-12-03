"""
Configuration for Blog Agent
"""
import os, sys
from pathlib import Path
from typing import List
from pydantic_settings import BaseSettings
from pydantic import ConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
ENV_PATH = BASE_DIR / ".env"

class Settings(BaseSettings):
    model_config = ConfigDict(
        env_file=ENV_PATH,
        env_file_encoding="utf-8",
        extra="ignore"
    )

    PROFESSIONALIZE_BASE_URL: str = "http://your-llm-server.com/v1"
    PROFESSIONALIZE_API_KEY_2: str = "your-api-key"
    PROFESSIONALIZE_LLM_MODEL: str = "gpt-oss"
    PROFESSIONALIZE_EMBEDDING_MODEL: str = "qwen3-embedding-8b"
    GIST_NAME: str = "mustafabutt"
    REPO_PAT: str = ""
    # Paths
    PRODUCTS_JSON_PATH: str = "../data/products.json"
    OUTPUT_DIR: str = "../output/blogs"
    
    SERPAPI_KEY: str = ""  
    GOOGLE_SCRIPT_URL_FOR_TEAM: str= ""
    TOKEN_FOR_TEAM: str = ""
    METRICS_API_KEY:str=""
    METRICS_API_URL:str=""


    CONSOLIDATED_SHEET_NAME_FOR_BLOGPOST_METADATA:str=""
    GOOGLE_KEY:str=""
    SPREADSHEET_ID_FOR_KEYWORDS:str=""
    SPREADSHEET_ID_FOR_BLOGPOST_METADATA:str=""
    ASPOSE_COM_AUTHOR:str=""
    ASPOSE_CLOUD_AUTHOR:str=""
    GROUPDOCS_CLOUD_AUTHOR:str=""

    # GSC-driven topic selection (fail-safe: any error falls back to round-robin)
    GSC_ENABLED: bool = True                       # kill-switch
    GSC_PROPERTY_URL: str = ""                     # default: https://blog.<brand>/
    GSC_TOP_N: int = 5                             # opportunities tried per run
    GSC_MIN_IMPRESSIONS: int = 30                  # floor over the recent 90-day window
    GSC_POSITION_MIN: float = 8.0                  # striking-distance band
    GSC_POSITION_MAX: float = 20.0
    GSC_MATCH_MIN_COVERAGE: float = 0.7            # keyword-token overlap to accept a topic
    GSC_SUGGESTIONS_SHEET_NAME: str = "GSC Suggestions"

    # Dashboard insights snapshot (daily GA4 + GSC collection for the "New
    # Request" form's per-bucket insights panel - see scripts/collect_dashboard_insights.py).
    # Separate kill-switch and key from GSC_ENABLED/GOOGLE_KEY above: this
    # pipeline is independent of autonomous topic selection and brands are
    # onboarded one at a time as GA4 access is granted.
    INSIGHTS_ENABLED: bool = True
    GA4_GOOGLE_KEY: str = ""                       # service account json filename under keys/
    GA4_WINDOW_DAYS: int = 90                      # matches GSC_* windowing above - per-bucket insights only
    GA4_CHANNEL_WINDOW_DAYS: int = 7                # separate, shorter window for the brand-wide channel
                                                     # breakdown (dashboard's Analytics widget) - "weekly"
                                                     # traffic, not the 90-day window the per-bucket insights
                                                     # panel needs for a meaningful existing-post signal
    GA4_MAX_OPPORTUNITIES_PER_BRAND: int = 500     # generous cap, not the GSC_TOP_N=5 autonomous-selection limit
    # One GA4 property ID setting per onboarded brand (env var name:
    # GA4_PROPERTY_ID_<BRAND_WITH_UNDERSCORES>). Only brands with a
    # non-empty value here are collected - see
    # scripts/collect_dashboard_insights.py's ONBOARDED_BRANDS.
    GA4_PROPERTY_ID_GROUPDOCS_CLOUD: str = ""
    GA4_PROPERTY_ID_ASPOSE_CLOUD: str = ""
    GA4_PROPERTY_ID_ASPOSE_COM: str = ""
    GA4_PROPERTY_ID_CONHOLDATE_CLOUD: str = ""
    GA4_PROPERTY_ID_CONHOLDATE_COM: str = ""
    # BlogCaster's social shares carry utm_campaign=blogcaster; their GA4
    # sessions are collected from this date (the month the tag went live)
    # for the Analytics page's "Social shares" charts.
    SOCIAL_CAMPAIGN: str = "blogcaster"
    SOCIAL_TRAFFIC_SINCE: str = "2026-07-01"
    SOCIAL_TOP_PAGES_N: int = 15
    GA4_DECLINE_TOP_N: int = 50                    # individual posts shown per brand on the Analytics page
    GSC_TOP_OPPORTUNITIES_DISPLAY_N: int = 50      # flat, brand-wide opportunity list shown on the Analytics page

    # Two more GSC-derived signals for the dashboard Analytics page, both
    # computed from the same two windows fetch_all_opportunities already
    # pulls (see services/gsc_selector.fetch_insights_signals) - no extra
    # API calls beyond what striking-distance opportunities already cost.
    GSC_CTR_ANOMALY_TOP_N: int = 50
    GSC_CTR_ANOMALY_MIN_IMPRESSIONS: int = 50      # higher floor than GSC_MIN_IMPRESSIONS - CTR ratios are noisy at low volume
    GSC_RISING_TOP_N: int = 50
    GSC_RISING_MIN_IMPRESSIONS: int = 20
    GSC_RISING_MAX_POSITION: float = 15.0          # already ranking decently - this is a demand signal, not a ranking one
    GSC_RISING_MIN_GROWTH_PERCENT: float = 30.0

    # Internal linking (post-generation step, utils/internal_linker.py):
    # finds existing published posts in the same bucket that are topically
    # related (not duplicates) to a freshly generated draft and weaves 2-4
    # contextual links into its body before the file is written. Reuses the
    # same embedding infra as the dashboard's duplicate check (topic_embeddings.py,
    # topic_index.py's Redis vectors) - no new data source.
    INTERNAL_LINKING_ENABLED: bool = True
    # Below EMBEDDING_THRESHOLD (0.8, lib/topic-duplicate.ts's dashboard-side
    # duplicate bar) so a near-duplicate post is never offered as a "related"
    # link target; above this floor so unrelated posts in the same bucket
    # don't get linked just for sharing a product/platform.
    INTERNAL_LINK_MIN_SIMILARITY: float = 0.55
    INTERNAL_LINK_MAX_SIMILARITY: float = 0.78
    INTERNAL_LINK_MAX_COUNT: int = 4
    # Fallback when a bucket has no Redis embedding vectors yet (not
    # provisioned, or simply a brand-new bucket) - word-overlap (Jaccard)
    # only, not the dashboard's combined lexicalScore; confirmed via direct
    # testing that its levenshtein-ratio half scores totally unrelated short
    # titles at ~0.3 from incidental character overlap. Max matches
    # lib/topic-duplicate.ts's LEXICAL_THRESHOLD duplicate bar; the floor
    # just filters out near-zero overlap.
    INTERNAL_LINK_LEXICAL_MIN_SIMILARITY: float = 0.12
    INTERNAL_LINK_LEXICAL_MAX_SIMILARITY: float = 0.5

    # Agent Settings
    NUMBER_OF_BLOG_WORDS: int = 0  
    ENVIRONMENT: str = ""
    KRA_DATA_DIR: str = "./src/data/samples"
    KRA_OUTPUT_DIR: str = "./src/data/outputs"
    TOP_CLUSTERS: int = 10
    MAX_ROWS: int = 50000
    DEBUG: bool = False
    # Optional value which your helper method uses
    ALLOWED_ORIGINS: str = "*"

    def get_allowed_origins(self) -> List[str]:
        return [origin.strip() for origin in self.ALLOWED_ORIGINS.split(",")]


settings = Settings()