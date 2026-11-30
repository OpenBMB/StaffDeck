"""互联网检索（web search）：多引擎 HTML 抓取 + 归一化 + 反爬识别。

顺带提供网页正文抓取（``app/web_search/page.py``）：检索只给摘要，逐字引用
需要把 URL 落成正文。两者共用同一个 HTTP 客户端构造方式与同一个员工开关。
"""

from app.web_search.models import (
    WebSearchError,
    WebSearchHit,
    WebSearchQuery,
    WebSearchResult,
)
from app.web_search.page import (
    DEFAULT_MAX_CHARS,
    MAX_ALLOWED_CHARS,
    PageContent,
    PageFetchError,
    extract_main_text,
    fetch_page,
    validate_target_url,
)
from app.web_search.service import search_web

__all__ = [
    "DEFAULT_MAX_CHARS",
    "MAX_ALLOWED_CHARS",
    "PageContent",
    "PageFetchError",
    "WebSearchError",
    "WebSearchHit",
    "WebSearchQuery",
    "WebSearchResult",
    "extract_main_text",
    "fetch_page",
    "search_web",
    "validate_target_url",
]