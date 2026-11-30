"""互联网检索模块的单元测试（不联网）。

被测语义全部来自现场问题，因此每条断言都对应一个**真实故障模式**：

1. 被反爬拦截必须报错，不能返回空列表（否则模型会答「未找到相关信息」）；
2. 页面可访问但选择器失配，要与「被拦」区分开（``WEB_SEARCH_PARSE_EMPTY``）；
3. 同一引擎内按 URL 去重、跨引擎也要去重；
4. 抖音 JSON 残片式的标题必须被过滤；
5. 引擎垂直频道（图片/文库/AI 问答）必须被过滤；
6. CJK 高亮空格要清掉，但英文词间空格必须保留；
7. 中转跳转链要还原，含 JS 跳转页这种不发 302 的形态。
"""

from __future__ import annotations

import httpx
import pytest

from app.web_search.engines import get_engines
from app.web_search.fetch import (
    MIN_RELEVANCE,
    clean_text,
    detect_block,
    host_matches_site,
    is_channel_url,
    is_noise_title,
    normalize_site,
    normalize_url,
    relevance_score,
    resolve_redirect,
    site_of,
    unwrap_redirect,
)
from app.web_search.models import (
    WEB_SEARCH_ALL_ENGINES_FAILED,
    WEB_SEARCH_BLOCKED,
    WEB_SEARCH_EMPTY_QUERY,
    WEB_SEARCH_INVALID_SITE,
    WEB_SEARCH_OFFTOPIC,
    WEB_SEARCH_SITE_NOT_MATCHED,
    WebSearchError,
    WebSearchQuery,
)
from app.web_search.service import MIN_SUFFICIENT_HITS, search_web


class _FakeResponse:
    def __init__(self, text: str, *, url: str = "", status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code
        self.url = httpx.URL(url or "https://example.invalid/")

    @property
    def headers(self) -> dict[str, str]:
        return {}


class _FakeClient:
    """替换 ``make_client``，按 URL 关键字返回预置页面。

    未预置的 URL 一律返回一个空页面而不是抛错 —— 检索前会先预热各引擎首页，
    预热不是被测行为，让每个用例都去登记首页只会淹掉真正的断言。
    """

    def __init__(self, routes: dict[str, _FakeResponse | Exception]) -> None:
        self.routes = routes
        self.requests: list[str] = []

    def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.requests.append(str(url))
        for marker, payload in self.routes.items():
            if marker in str(url):
                if isinstance(payload, Exception):
                    raise payload
                return payload
        return _FakeResponse("<html></html>", url=str(url))

    def __enter__(self) -> "_FakeClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


def _bing_html(rows: list[tuple[str, str, str, str]]) -> str:
    """构造 Bing 结果页 HTML：``(title, href, snippet, date)``。"""

    blocks = []
    for title, href, snippet, date in rows:
        caption = f"{date}\u2002·\u2002{snippet}" if date else snippet
        blocks.append(
            '<li class="b_algo"><h2><a href="'
            + href
            + '">'
            + title
            + '</a></h2><div class="b_caption"><p>'
            + caption
            + "</p></div></li>"
        )
    return "<html><body><ol>" + "".join(blocks) + "</ol></body></html>"


@pytest.fixture()
def patch_client(monkeypatch: pytest.MonkeyPatch):
    def _install(routes: dict[str, _FakeResponse | Exception]) -> _FakeClient:
        client = _FakeClient(routes)
        monkeypatch.setattr(
            "app.web_search.service.make_client",
            lambda timeout_seconds: client,
        )
        return client

    return _install


def test_detect_block_recognises_baidu_captcha() -> None:
    """百度验证页 HTTP 200 但正文是「百度安全验证」，必须判为被拦。"""

    assert detect_block("<title>百度安全验证</title>") != ""
    assert detect_block("https://wappass.baidu.com/static/captcha/x.html") != ""
    assert detect_block("<title>打印机怎么用 - 百度</title>") == ""


def test_detect_block_recognises_sogou_antispider() -> None:
    """搜狗反爬页标题仍是「搜狗搜索」，只能靠正文里的 antispider 识别。"""

    assert detect_block("<title>搜狗搜索</title>/antispider/?m=1") != ""


def test_blocked_engine_raises_instead_of_empty_result(patch_client) -> None:
    """★核心语义：被反爬拦截必须抛错，绝不能返回「0 条结果」。"""

    patch_client(
        {
            "cn.bing.com": _FakeResponse("<title>百度安全验证</title>"),
            "baidu.com": _FakeResponse("<title>百度安全验证</title>"),
            "so.com": _FakeResponse("<title>百度安全验证</title>"),
            "sogou.com": _FakeResponse("<title>百度安全验证</title>"),
        }
    )
    with pytest.raises(WebSearchError) as excinfo:
        search_web(
            "打印机怎么用",
            engines=["bing"],
            inter_engine_delay_seconds=0,
        )
    assert excinfo.value.code == WEB_SEARCH_BLOCKED
    assert excinfo.value.retryable is True


def test_parse_empty_is_distinct_from_blocked(patch_client) -> None:
    """可访问但解析不出条目 → PARSE_EMPTY / ALL_FAILED，而不是 BLOCKED。"""

    patch_client({"cn.bing.com": _FakeResponse("<html><body>nothing</body></html>")})
    with pytest.raises(WebSearchError) as excinfo:
        search_web("打印机怎么用", engines=["bing"], inter_engine_delay_seconds=0)
    assert excinfo.value.code == WEB_SEARCH_ALL_ENGINES_FAILED
    assert [item["error_code"] for item in excinfo.value.details["attempts"] if item["engine"] == "bing"] == [
        "WEB_SEARCH_PARSE_EMPTY"
    ]


def test_empty_query_rejected() -> None:
    with pytest.raises(WebSearchError) as excinfo:
        search_web("   ")
    assert excinfo.value.code == WEB_SEARCH_EMPTY_QUERY


def test_bing_parse_extracts_real_url_snippet_and_date(patch_client) -> None:
    patch_client(
        {
            "cn.bing.com/search": _FakeResponse(
                _bing_html(
                    [
                        ("电脑怎么连接打印机", "https://www.zhihu.com/question/1", "先连接电源，再装驱动。", "2025年11月21日"),
                        ("打印机使用教程", "https://example.com/a", "第二步是放纸。", "6 天之前"),
                    ]
                )
            )
        }
    )
    result = search_web("打印机怎么用", engines=["bing"], max_results=5, inter_engine_delay_seconds=0)
    assert result.count == 2
    assert result.sufficient is False  # 只有 2 条 < 阈值
    assert result.hits[0].url == "https://www.zhihu.com/question/1"
    assert result.hits[0].published_at == "2025年11月21日"
    assert result.hits[0].snippet == "先连接电源，再装驱动。"
    assert result.hits[0].site == "zhihu.com"
    # 「6 天之前」这种相对时间也要能抽出来，不能按月日格式硬切。
    assert result.hits[1].published_at == "6 天之前"


def test_dedupe_by_normalised_url_across_engines(patch_client) -> None:
    """同一 URL（协议/www/尾斜杠不同）在不同引擎出现只保留一条。"""

    page = _bing_html(
        [
            ("电脑怎么连接打印机", "https://www.zhihu.com/question/1", "摘要一", ""),
            ("打印机使用教程", "https://example.com/a", "摘要二", ""),
            ("打印机怎么用", "https://example.com/b", "摘要三", ""),
        ]
    )
    patch_client(
        {
            "cn.bing.com/search": _FakeResponse(page),
            "baidu.com/s": _FakeResponse(
                '<div class="c-container"><h3><a href="x">重复条目</a></h3></div>'
                '<div class="c-container" mu="http://zhihu.com/question/1/">'
                '<h3><a href="/link?url=x">重复条目</a></h3>'
                '<span class="c-color-text">摘要</span></div>'
            ),
        }
    )
    result = search_web(
        "打印机怎么用",
        engines=["bing", "baidu_news"],
        max_results=10,
        inter_engine_delay_seconds=0,
    )
    urls = [hit.url for hit in result.hits]
    # zhihu.com/question/1 只出现一次（bing 版本），百度那条被去重。
    assert sum(1 for url in urls if "zhihu.com/question/1" in url) == 1
    assert "/link?url=x" not in " ".join(urls)


def test_json_fragment_title_filtered(patch_client) -> None:
    """百度资讯把抖音的 JSON 残片当标题，必须被过滤。"""

    patch_client(
        {
            "baidu.com/s": _FakeResponse(
                '<div class="c-container" mu="https://www.douyin.com/hashtag/1">'
                '<h3><a href="x">{"code":0,"stg_ve</a></h3></div>'
                '<div class="c-container" mu="https://example.com/ok">'
                '<h3><a href="x">打印机怎么用完整教程</a></h3>'
                '<span class="c-color-text">摘要正文</span></div>'
            )
        }
    )
    result = search_web("打印机怎么用", engines=["baidu_news"], inter_engine_delay_seconds=0)
    assert result.count == 1
    assert result.hits[0].url == "https://example.com/ok"


def test_channel_urls_and_image_titles_filtered(patch_client) -> None:
    """360 的图片/AI 频道页与「360 图片」标题都要丢。"""

    patch_client(
        {
            "so.com/s": _FakeResponse(
                '<ul>'
                '<li class="res-list"><h3 class="res-title"><a href="https://image.so.com/i?q=x">打印机怎么用_360图片</a></h3></li>'
                '<li class="res-list"><h3 class="res-title"><a href="https://ai.so.com/search/1">打印机怎么用使用教程</a></h3></li>'
                '<li class="res-list"><h3 class="res-title"><a href="https://example.com/keep">打印机怎么用步骤</a></h3>'
                '<p class="res-desc">先装驱动。</p></li>'
                "</ul>"
            )
        }
    )
    result = search_web("打印机怎么用", engines=["so360"], inter_engine_delay_seconds=0)
    assert [hit.url for hit in result.hits] == ["https://example.com/keep"]


def test_cjk_highlight_spaces_collapsed_but_english_kept() -> None:
    assert clean_text("打印机 怎么 用") == "打印机怎么用"
    assert clean_text("Staff Deck 与 python list") == "Staff Deck 与 python list"


def test_noise_title_detection() -> None:
    assert is_noise_title("打印机怎么用 - 百度图片") is True
    assert is_noise_title("大家还在搜") is True
    assert is_noise_title("打印机怎么用完整教程") is False
    assert is_noise_title('{"code":0') is True
    assert is_noise_title("...") is True


def test_channel_url_detection() -> None:
    assert is_channel_url("https://image.so.com/i?src=x") is True
    assert is_channel_url("https://wenku.so.com/d/1") is True
    assert is_channel_url("https://example.com/a") is False


def test_normalize_url_drops_internal_search_links() -> None:
    assert normalize_url("https://www.baidu.com/s?wd=x", "https://www.baidu.com/") == ""
    assert normalize_url("javascript:void(0)", "https://x.com/") == ""
    assert normalize_url("//example.com/a", "https://x.com/") == "https://example.com/a"
    assert normalize_url("/page", "https://example.com/dir/") == "https://example.com/page"


def test_unwrap_redirect_reads_embedded_target() -> None:
    assert (
        unwrap_redirect("https://x.com/jump?url=https%3A%2F%2Freal.example%2Fa")
        == "https://real.example/a"
    )
    assert unwrap_redirect("https://x.com/jump?url=abc") == ""


def test_resolve_redirect_handles_js_redirect_page() -> None:
    """搜狗 /link?url= 不发 302，返回 window.location.replace 小页面。"""

    page = (
        '<meta content="always" name="referrer">'
        '<script>window.location.replace("https://www.bilibili.com/video/BV1")</script>'
    )
    client = _FakeClient(
        {"sogou.com/link": _FakeResponse(page, url="https://www.sogou.com/link?url=abc")}
    )
    assert resolve_redirect(client, "https://www.sogou.com/link?url=abc") == (
        "https://www.bilibili.com/video/BV1"
    )


def test_resolve_redirect_handles_meta_refresh() -> None:
    page = (
        '<noscript><META http-equiv="refresh" content="0;URL=\'https://real.example/x\'">'
        "</noscript>"
    )
    client = _FakeClient(
        {"baidu.com/link": _FakeResponse(page, url="https://www.baidu.com/link?url=abc")}
    )
    assert resolve_redirect(client, "https://www.baidu.com/link?url=abc") == "https://real.example/x"


def test_resolve_redirect_ignores_non_redirector() -> None:
    client = _FakeClient({})
    assert resolve_redirect(client, "https://example.com/a") == ""


def test_site_of_strips_www() -> None:
    assert site_of("https://www.zhihu.com/question/1") == "zhihu.com"
    assert site_of("https://blog.csdn.net/a") == "blog.csdn.net"
    assert site_of("not-a-url") == ""


def test_payload_aligns_with_knowledge_search_shape(patch_client) -> None:
    """``to_payload`` 必须给出 chunks / evidence_pack，才能复用引用卡片链路。"""

    patch_client(
        {
            "cn.bing.com/search": _FakeResponse(
                _bing_html(
                    [
                        # 标题必须与检索词有交集：编排层现在会判相关性，
                        # 用「结果标题0」这类占位符会被正确判成跑题。
                        (f"打印机怎么用教程{i}", f"https://example.com/{i}", f"摘要{i}", "")
                        for i in range(4)
                    ]
                )
            )
        }
    )
    result = search_web("打印机怎么用", engines=["bing"], max_results=4, inter_engine_delay_seconds=0)
    payload = result.to_payload()
    assert payload["result_count"] == 4
    assert payload["sufficient"] is True
    assert {item["source_type"] for item in payload["chunks"]} == {"web"}
    assert [item["chunk_id"] for item in payload["chunks"]] == ["web_1", "web_2", "web_3", "web_4"]
    assert len(payload["evidence_pack"]) == 4
    citations = result.to_citations()
    assert [item["index"] for item in citations] == [1, 2, 3, 4]
    assert citations[0]["url"] == "https://example.com/0"


def test_sufficient_threshold_boundary(patch_client) -> None:
    rows = [
        (f"打印机怎么用教程{i}", f"https://example.com/{i}", "摘要内容够长可以支撑作答", "")
        for i in range(MIN_SUFFICIENT_HITS)
    ]
    patch_client({"cn.bing.com/search": _FakeResponse(_bing_html(rows))})
    result = search_web("打印机怎么用", engines=["bing"], max_results=8, inter_engine_delay_seconds=0)
    assert result.count == MIN_SUFFICIENT_HITS
    assert result.sufficient is True
    assert result.insufficient_reason == ""


def test_engine_registry_order_and_lookup() -> None:
    names = [spec.name for spec in get_engines()]
    assert names[0] == "bing"
    assert "baidu_news" in names
    assert [spec.name for spec in get_engines(["sogou", "nope"])] == ["sogou"]
    # 未知引擎名全部落空时回退默认顺序，而不是返回空列表导致「没有引擎可试」
    assert [spec.name for spec in get_engines(["nope"])][0] == "bing"


def test_rewritten_query_reaches_engine_url(patch_client) -> None:
    """改写必须作用在**真正发出去的请求**上，而不只是返回值里的字段。

    线上故障：``knowledge_workflow_web_search`` 记着 ``result_count: 8`` 看似成功，
    实际送进引擎的是「今天的新闻有哪些」，8 条全是黄历站。这条断言把
    「改写真的改了 URL」钉死，避免以后有人只改 ``WebSearchResult`` 的展示字段。
    """

    client = patch_client(
        {"cn.bing.com/search": _FakeResponse(_bing_html([("今日要闻汇总", "https://e.com/a", "摘要内容够长", "")]))}
    )
    result = search_web("今天的新闻有哪些", engines=["bing"], max_results=1, inter_engine_delay_seconds=0)

    search_urls = [url for url in client.requests if "cn.bing.com/search" in url]
    assert search_urls, "未发出检索请求"
    # 引擎 URL 里的中文是百分号编码的，断言前先解码
    from urllib.parse import unquote_plus

    decoded = unquote_plus(search_urls[0])
    # 日期随当天变化，只断言归一后的固定前缀
    assert "今日要闻" in decoded
    assert result.search_query.startswith("今日要闻 ")
    assert result.query_rewrite == "generic_news"
    # 原始 query 要保留下来给前端/引用卡片展示，不能把改写词透出去
    assert result.query == "今天的新闻有哪些"


def test_topic_query_sent_verbatim(patch_client) -> None:
    """带主题词的 query 原样发出：补日期会把 query 切碎成单字条目。"""

    client = patch_client(
        {"cn.bing.com/search": _FakeResponse(_bing_html([("新能源汽车补贴政策解读", "https://e.com/a", "摘要内容够长", "")]))}
    )
    result = search_web("新能源汽车补贴政策", engines=["bing"], max_results=1, inter_engine_delay_seconds=0)

    search_urls = [url for url in client.requests if "cn.bing.com/search" in url]
    assert search_urls
    assert result.search_query == "新能源汽车补贴政策"
    assert result.query_rewrite == ""
    assert "2026%E5%B9%B4" not in search_urls[0]


def test_search_web_accepts_query_object(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient(
        {"cn.bing.com/search": _FakeResponse(_bing_html([("打印机怎么用教程", "https://e.com/a", "摘要", "")]))}
    )
    monkeypatch.setattr("app.web_search.service.make_client", lambda timeout_seconds: client)
    result = search_web(WebSearchQuery(query="打印机怎么用", engines=["bing"], max_results=1))
    assert result.count == 1


# ---------------------------------------------------------------------------
# 相关性判定：Bing 把长中文专名退化成单字检索
#
# 现场故障（2026-11）：`单用途商业预付卡管理办法 储值卡` 经 Bing 返回的前
# 六条是「单（汉语文字）_百度百科」「单 dān、shàn、chán - 汉典」「单姓_百度
# 百科」。条数是满的（10 条），旧编排层只看条数就 break，于是永远不会降级
# 到同一条查询能给出商务部令原文的 baidu_news / so360。
#
# 这些断言把「条数够 ≠ 召回有效」钉死。
# ---------------------------------------------------------------------------


def _single_char_bing_html() -> str:
    """复刻 Bing 单字退化的真实返回形状。"""

    return _bing_html(
        [
            ("单（汉语文字）_百度百科", "https://baike.baidu.com/item/dan/1", "单，汉语文字，多音字。", ""),
            ("单 dān、shàn、chán - 汉典", "https://www.zdic.net/hans/dan", "单的释义与读音。", ""),
            ("单姓_百度百科", "https://baike.baidu.com/item/danxing/2", "单姓，中国姓氏之一。", ""),
            ("单（dān、shàn、chán）- 单的意思与解释", "https://www.guoxuedashi.net/dan", "汉学解释。", ""),
        ]
    )


def test_relevance_score_separates_degraded_from_normal() -> None:
    """退化结果的字符覆盖率远低于正常结果，阈值 0.5 落在空档里。"""

    query = "单用途商业预付卡管理办法 储值卡"
    degraded = [
        "单（汉语文字）_百度百科 单，汉语文字，多音字。",
        "单 dān、shàn、chán - 汉典 单的释义与读音。",
    ]
    normal = ["单用途商业预付卡管理办法（试行）_中华人民共和国商务部 商务部令2012年第9号"]

    assert relevance_score(query, degraded) < MIN_RELEVANCE
    assert relevance_score(query, normal) >= MIN_RELEVANCE


def test_relevance_score_returns_none_without_cjk() -> None:
    """没有实义汉字时判不了，必须返回 None 让调用方按「相关」处理。"""

    assert relevance_score("", ["任意内容"]) is None
    assert relevance_score("python list", ["python list tutorial"]) is None


def test_offtopic_result_falls_back_to_next_engine(patch_client) -> None:
    """Bing 跑题时必须降级，而不是拿满额条数收工。

    这条断言直接对应线上故障：把跑题结果当成功，模型就会照「单字的五种
    读音」编造法规结论。
    """

    patch_client(
        {
            "cn.bing.com/search": _FakeResponse(_single_char_bing_html()),
            "baidu.com/s": _FakeResponse(
                '<div class="c-container" mu="https://www.mofcom.gov.cn/a">'
                '<h3><a href="https://www.mofcom.gov.cn/a">单用途商业预付卡管理办法（试行）_商务部</a></h3>'
                '<span class="c-color-text">为规范单用途商业预付卡管理，保护当事人合法权益。</span></div>'
                '<div class="c-container" mu="https://www.mofcom.gov.cn/b">'
                '<h3><a href="https://www.mofcom.gov.cn/b">关于《单用途商业预付卡管理办法》的解读</a></h3>'
                '<span class="c-color-text">商务部对单用途商业预付卡管理办法作出解读。</span></div>'
                '<div class="c-container" mu="https://www.mofcom.gov.cn/c">'
                '<h3><a href="https://www.mofcom.gov.cn/c">单用途商业预付卡管理办法 全文</a></h3>'
                '<span class="c-color-text">单用途商业预付卡管理办法全文如下。</span></div>'
            ),
        }
    )
    result = search_web(
        "单用途商业预付卡管理办法 储值卡",
        engines=["bing", "baidu_news", "so360", "sogou"],
        max_results=5,
        inter_engine_delay_seconds=0,
    )

    # 结果必须来自降级后的引擎，不能是 Bing 的单字条目
    assert result.hits, "降级后应有结果"
    assert {hit.engine for hit in result.hits} == {"baidu_news"}
    assert all("汉典" not in hit.title and "百度百科" not in hit.title for hit in result.hits)
    # attempts 里要留下「Bing 被判跑题」的证据，便于线上排查
    bing_attempt = next(item for item in result.attempts if item["engine"] == "bing")
    assert bing_attempt["ok"] is False
    assert bing_attempt["error_code"] == WEB_SEARCH_OFFTOPIC
    assert bing_attempt["relevance"] < MIN_RELEVANCE


def _single_char_so360_html() -> str:
    """360 形状的同一类退化结果（选择器是 ``li.res-list``）。"""

    rows = [
        ("单（汉语文字）_百度百科", "https://baike.baidu.com/item/dan/1", "单，汉语文字，多音字。"),
        ("单 dān、shàn、chán - 汉典", "https://www.zdic.net/hans/dan", "单的释义与读音。"),
        ("单姓_百度百科", "https://baike.baidu.com/item/danxing/2", "单姓，中国姓氏之一。"),
    ]
    blocks = "".join(
        f'<li class="res-list"><h3 class="res-title"><a href="{href}">{title}</a></h3>'
        f'<p class="res-desc">{snippet}</p></li>'
        for title, href, snippet in rows
    )
    return f"<html><body><ul>{blocks}</ul></body></html>"


def test_all_engines_offtopic_raises_offtopic_error(patch_client) -> None:
    """全部引擎都跑题时抛 OFFTopic，且标记不可重试 —— 换词重试没有意义。"""

    patch_client(
        {
            "cn.bing.com/search": _FakeResponse(_single_char_bing_html()),
            "so.com/s": _FakeResponse(_single_char_so360_html()),
        }
    )
    with pytest.raises(WebSearchError) as excinfo:
        search_web(
            "单用途商业预付卡管理办法 储值卡",
            engines=["bing", "so360"],
            inter_engine_delay_seconds=0,
        )
    assert excinfo.value.code == WEB_SEARCH_OFFTOPIC
    assert excinfo.value.retryable is False

# ---------------------------------------------------------------------------
# 检索目标站点限定（site）
# ---------------------------------------------------------------------------
# 现场故障（2026-11-30）：技能的「检索渠道优先级」表写明优先去 gov.cn /
# mofcom.gov.cn，但 web_search 接口里没有目标站点这个参数，引擎链固定在
# 部署配置里。模型只能把机构名塞进检索词碰运气，实测反而把结果换成
# 抖音/微博/公众号，于是「去权威站点查」这句要求成了空话。


def test_normalize_site_accepts_domains_and_tolerates_full_urls() -> None:
    """归一化：裸域名/前导点/www/完整 URL 都能收敛到同一个值。"""

    assert normalize_site("gov.cn") == "gov.cn"
    assert normalize_site("  GOV.CN  ") == "gov.cn"
    assert normalize_site(".gov.cn") == "gov.cn"
    assert normalize_site("www.gov.cn") == "gov.cn"
    # 调用方手滑贴整条 URL 是最常见的写法，只取 host 而不是报错。
    assert normalize_site("https://www.gov.cn/zhengce/content/1.htm") == "gov.cn"
    assert normalize_site("mofcom.gov.cn") == "mofcom.gov.cn"
    assert normalize_site("") == ""
    assert normalize_site(None) == ""


@pytest.mark.parametrize("bad", ["a b", "gov.cn:8080", "not_a_domain", "http://", "!!"])
def test_normalize_site_rejects_malformed_values(bad: str) -> None:
    """格式不合法必须报错。

    静默当成「不限站点」最危险：调用方以为限定生效了、实际查了全网，
    比直接失败更难发现。
    """

    with pytest.raises(ValueError):
        normalize_site(bad)


def test_host_matches_site_includes_subdomains() -> None:
    """``gov.cn`` 必须命中地方子域 —— 法规原文大量挂在 zcom.zj.gov.cn 这类站。"""

    assert host_matches_site("gov.cn", "gov.cn")
    assert host_matches_site("zcom.zj.gov.cn", "gov.cn")
    assert host_matches_site("mofcom.gov.cn", "gov.cn")
    assert host_matches_site("www.gov.cn", "gov.cn")
    # 反向不能命中：限定具体子站时不能把上级域也算进来。
    assert not host_matches_site("gov.cn", "mofcom.gov.cn")
    assert not host_matches_site("sohu.com", "gov.cn")
    assert not host_matches_site("baike.so.com", "gov.cn")
    assert not host_matches_site("", "gov.cn")
    assert not host_matches_site("gov.cn", "")


def _gov_and_noise_bing_html() -> str:
    """Bing 结果页：一半目标站点、一半站外噪声（模拟 site: 被引擎无视）。"""

    return _bing_html(
        [
            ("单用途商业预付卡管理办法（试行）_商务部", "https://www.mofcom.gov.cn/a", "为规范单用途商业预付卡管理，保护当事人合法权益。", ""),
            ("单用途商业预付卡管理办法 全文", "https://zcom.zj.gov.cn/b", "单用途商业预付卡管理办法全文如下。", ""),
            ("单用途商业预付卡管理办法 解读", "https://www.gov.cn/c", "商务部对单用途商业预付卡管理办法作出解读。", ""),
            ("预付卡新规来了 - 抖音", "https://www.douyin.com/note/1", "单用途商业预付卡管理办法相关话题。", ""),
            ("预付卡条例解读 - 微博", "https://weibo.com/1", "单用途商业预付卡管理办法讨论。", ""),
        ]
    )


def test_site_filter_drops_offsite_results(patch_client) -> None:
    """引擎无视 site: 时，必须自己按域名兜底筛掉站外结果。

    这条是本次修复的核心：实测 bing 对 ``site:gov.cn`` 完全无视，返回与
    不加限定一模一样的结果。只靠语法等于把功能押在引擎实现细节上。
    """

    patch_client({"cn.bing.com/search": _FakeResponse(_gov_and_noise_bing_html())})
    result = search_web(
        "单用途商业预付卡管理办法",
        site="gov.cn",
        engines=["bing"],
        max_results=8,
        inter_engine_delay_seconds=0,
    )

    assert result.hits, "目标站点内有结果时不应为空"
    assert all(host_matches_site(hit.site, "gov.cn") for hit in result.hits)
    assert all("douyin.com" not in hit.url and "weibo.com" not in hit.url for hit in result.hits)
    # 过滤计数是「限定到底生效没」的直接证据，必须如实回传。
    assert result.site == "gov.cn"
    assert result.site_filtered == 2


def test_site_is_sent_to_engine_and_echoed_in_payload(patch_client) -> None:
    """site 既要拼进送达引擎的词，也要在 payload 里回显。"""

    client = patch_client({"cn.bing.com/search": _FakeResponse(_gov_and_noise_bing_html())})
    result = search_web(
        "单用途商业预付卡管理办法",
        site="gov.cn",
        engines=["bing"],
        max_results=8,
        inter_engine_delay_seconds=0,
    )
    # 拼进引擎 URL 的检索词要带 site: 限定（对支持的引擎有帮助）
    assert any("site%3Agov.cn" in url or "site:gov.cn" in url for url in client.requests)

    payload = result.to_payload()
    assert payload["site"] == "gov.cn"
    assert payload["site_filtered"] == 2
    assert payload["search_query"].endswith("site:gov.cn")
    # 原始 query 不被污染：模型问的是什么、限定是什么，两件事分开记。
    assert payload["query"] == "单用途商业预付卡管理办法"


def test_site_limit_does_not_break_relevance_scoring(patch_client) -> None:
    """``site:gov.cn`` 里的域名不能参与相关性覆盖率计算。

    相关性是按「结果文本覆盖了多少检索词实义汉字」算的。若把 ``gov.cn``
    这几个字母算进去，覆盖率会被无故拉低，正常召回被误判成跑题 —— 那就
    从「限定太严」变成了「干脆搜不到」。
    """

    patch_client({"cn.bing.com/search": _FakeResponse(_gov_and_noise_bing_html())})
    result = search_web(
        "单用途商业预付卡管理办法",
        site="gov.cn",
        engines=["bing"],
        max_results=8,
        inter_engine_delay_seconds=0,
    )
    bing_attempt = next(item for item in result.attempts if item["engine"] == "bing")
    assert bing_attempt["ok"] is True
    assert bing_attempt["relevance"] >= MIN_RELEVANCE


def test_site_not_matched_raises_actionable_error(patch_client) -> None:
    """目标站点内一条都没有时，报 SITE_NOT_MATCHED 而不是「所有引擎失败」。

    两者对模型的指令完全不同：前者要说「放宽 site」，后者会诱导它去换
    检索词 —— 换词不可能解决「这个站没有」的问题。
    """

    patch_client({"cn.bing.com/search": _FakeResponse(_gov_and_noise_bing_html())})
    with pytest.raises(WebSearchError) as excinfo:
        search_web(
            "单用途商业预付卡管理办法",
            site="flk.npc.gov.cn",
            engines=["bing"],
            max_results=8,
            inter_engine_delay_seconds=0,
        )
    assert excinfo.value.code == WEB_SEARCH_SITE_NOT_MATCHED
    assert excinfo.value.retryable is False
    # 文案要直接告诉模型下一步怎么做
    assert "放宽" in excinfo.value.message


def test_invalid_site_raises_before_any_request(patch_client) -> None:
    """非法 site 在发请求之前就报错，白跑一轮网络没有意义。"""

    client = patch_client({"cn.bing.com/search": _FakeResponse(_gov_and_noise_bing_html())})
    with pytest.raises(WebSearchError) as excinfo:
        search_web(
            "单用途商业预付卡管理办法",
            site="gov.cn:8080",
            engines=["bing"],
            inter_engine_delay_seconds=0,
        )
    assert excinfo.value.code == WEB_SEARCH_INVALID_SITE
    assert client.requests == []


def test_site_empty_keeps_unrestricted_behaviour(patch_client) -> None:
    """不传 site 时行为完全不变：不拼 site:、不过滤、计数为 0。"""

    client = patch_client({"cn.bing.com/search": _FakeResponse(_gov_and_noise_bing_html())})
    result = search_web(
        "单用途商业预付卡管理办法",
        engines=["bing"],
        max_results=8,
        inter_engine_delay_seconds=0,
    )
    assert result.site == ""
    assert result.site_filtered == 0
    assert not any("site" in url.lower() for url in client.requests)
    assert result.to_payload()["site"] == ""
    # 不限站点时站外结果应当保留 —— 否则等于凭空加了一层过滤
    assert any("douyin.com" in hit.url for hit in result.hits)
