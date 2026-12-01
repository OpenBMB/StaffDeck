"""网页正文抓取的单元测试（不联网，HTTP 层用假客户端替换）。

每条断言都对应一个真实故障模式或安全边界：

1. 摘要不是原文 —— 抓取必须真的拿到条款正文，这是本能力存在的唯一理由；
2. 内网地址必须拦下（SSRF），含云厂商元数据地址这种 ``is_private`` 漏掉的；
3. 二进制/非文本响应要拒绝，而不是把字节塞进模型上下文；
4. GBK 页面不能解成乱码 —— 丢字会直接丢条款里的数字；
5. 正文超预算要截断并如实标记，不能静默截一半让模型以为读全了。
"""

from __future__ import annotations

import httpx
import pytest

from app.web_search.page import (
    ARTICLE_INDEX_MAX,
    DEFAULT_MAX_CHARS,
    PAGE_BLOCKED_HOST,
    PAGE_EMPTY_CONTENT,
    PAGE_HTTP_ERROR,
    PAGE_INVALID_URL,
    PAGE_NETWORK_ERROR,
    PAGE_UNSUPPORTED_CONTENT_TYPE,
    PAGE_UNSUPPORTED_SCHEME,
    PageContent,
    PageFetchError,
    extract_article_index,
    extract_main_text,
    fetch_page,
    validate_target_url,
)


class _FakeResponse:
    def __init__(
        self,
        text: str = "",
        *,
        content: bytes | None = None,
        url: str = "https://example.gov.cn/a",
        status_code: int = 200,
        content_type: str = "text/html; charset=utf-8",
    ) -> None:
        self._text = text
        self.content = content if content is not None else text.encode("utf-8")
        self.url = url
        self.status_code = status_code
        self.headers = {"content-type": content_type}

    @property
    def text(self) -> str:
        return self._text


class _FakeClient:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.requests: list[str] = []

    def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.requests.append(str(url))
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload  # type: ignore[return-value]

    def __enter__(self) -> "_FakeClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


@pytest.fixture()
def patch_client(monkeypatch: pytest.MonkeyPatch):
    def _install(payload: object) -> _FakeClient:
        client = _FakeClient(payload)
        monkeypatch.setattr(
            "app.web_search.page.make_client",
            lambda timeout_seconds: client,
        )
        return client

    return _install


# ---------------------------------------------------------------------------
# 地址安全（SSRF）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://localhost:8080/",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        # 这条是实测漏网过的：标准库里既不是 private 也不是 loopback，
        # 但它是阿里云元数据地址，必须拦。
        "http://100.100.100.200/",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
    ],
)
def test_internal_addresses_are_blocked(url: str) -> None:
    """内网/本地/元数据地址一律拒绝。

    模型能构造任意 URL，不拦就是一个可探测内网的 SSRF 出口。
    """

    with pytest.raises(PageFetchError) as excinfo:
        validate_target_url(url)
    assert excinfo.value.code == PAGE_BLOCKED_HOST


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x.com/a", "javascript:alert(1)"])
def test_non_http_schemes_are_rejected(url: str) -> None:
    with pytest.raises(PageFetchError) as excinfo:
        validate_target_url(url)
    assert excinfo.value.code == PAGE_UNSUPPORTED_SCHEME


def test_empty_url_rejected() -> None:
    with pytest.raises(PageFetchError) as excinfo:
        validate_target_url("   ")
    assert excinfo.value.code == PAGE_INVALID_URL


def test_public_domains_allowed() -> None:
    assert validate_target_url("https://www.gov.cn/a") == "https://www.gov.cn/a"
    assert validate_target_url("https://flk.npc.gov.cn/") == "https://flk.npc.gov.cn/"


def test_blocked_host_never_hits_network(patch_client) -> None:
    """地址校验必须在发请求前完成，不能先连再拒。"""

    client = patch_client(_FakeResponse("<html>ok</html>"))
    with pytest.raises(PageFetchError):
        fetch_page("http://127.0.0.1/")
    assert client.requests == []


# ---------------------------------------------------------------------------
# 正文抽取
# ---------------------------------------------------------------------------


def _law_html() -> str:
    return """<html><head><title>单用途商业预付卡管理办法（试行）</title>
    <style>body{color:red}</style><script>var x=1;</script></head>
    <body>
      <nav>首页 &gt; 政策法规 &gt; 部门规章</nav>
      <div class="article-content">
        <p>第一条 为加强单用途商业预付卡管理，维护当事人合法权益，防范资金风险，根据有关法律法规，制定本办法。</p>
        <p>第七条 发卡企业应在开展单用途卡业务之日起30日内按照下列规定办理备案。</p>
        <p>第二十五条 主营业务为零售业、住宿和餐饮业的发卡企业，预收资金余额不得超过其上一会计年度主营业务收入的40%。</p>
      </div>
      <footer>版权所有</footer>
    </body></html>"""


def test_extracts_clause_text_verbatim(patch_client) -> None:
    """必须拿到条文原文 —— 这是本能力存在的唯一理由。

    web_search 对同一个页面只能给出「第一条为加强单用途商业预付卡管理…
    制定 … 阅读更多」这样的 60 字摘要，撑不起「逐字引用」。
    """

    patch_client(_FakeResponse(_law_html()))
    page = fetch_page("https://www.gov.cn/a")

    assert "第七条" in page.text
    assert "30日内" in page.text
    assert "不得超过其上一会计年度主营业务收入的40%" in page.text
    # 「阅读更多」是摘要的残留标记，正文里绝不该出现
    assert "阅读更多" not in page.text


def test_noise_blocks_removed(patch_client) -> None:
    """脚本/样式/导航/页脚不能混进正文。"""

    patch_client(_FakeResponse(_law_html()))
    page = fetch_page("https://www.gov.cn/a")

    assert "var x=1" not in page.text
    assert "color:red" not in page.text
    assert "版权所有" not in page.text
    assert "首页 >" not in page.text


def test_title_extracted(patch_client) -> None:
    patch_client(_FakeResponse(_law_html()))
    page = fetch_page("https://www.gov.cn/a")
    assert page.title == "单用途商业预付卡管理办法（试行）"


def test_clause_boundaries_keep_newlines() -> None:
    """条款之间必须保留换行。

    全压成一行会让条款边界消失，模型摘录时容易跨条拼接 —— 那正是
    「摘录必须逐字一致」最容易出事的地方。
    """

    _, text = extract_main_text(_law_html())
    assert "\n" in text
    lines = [line for line in text.split("\n") if line.strip()]
    assert len(lines) >= 3


def test_entities_decoded() -> None:
    _, text = extract_main_text("<div><p>预收资金&nbsp;余额 &amp; 存管比例&lt;40%</p></div>")
    assert "&nbsp;" not in text
    assert "&amp;" not in text
    assert "&" in text


# ---------------------------------------------------------------------------
# 编码
# ---------------------------------------------------------------------------


def test_gbk_page_decoded_without_mojibake(patch_client) -> None:
    """GBK 页面必须正确解码。

    政府站点大量是 GBK/GB2312，一律按 utf-8 解会丢字 —— 丢掉的恰恰可能是
    条款里的比例数字（20%/30%/40%）。
    """

    html = '<html><head><meta charset="gb2312"><title>办法</title></head><body><p>第二十六条 存管资金比例不低于20%</p></body></html>'
    patch_client(
        _FakeResponse(
            content=html.encode("gb18030"),
            content_type="text/html",
        )
    )
    page = fetch_page("https://www.gov.cn/a")
    assert "第二十六条" in page.text
    assert "20%" in page.text


# ---------------------------------------------------------------------------
# 体积与截断
# ---------------------------------------------------------------------------


def test_truncates_and_flags(patch_client) -> None:
    """超预算要截断**并如实标记**，不能让模型以为读全了。"""

    long_html = "<div><p>" + ("条文内容" * 2000) + "</p></div>"
    patch_client(_FakeResponse(long_html))
    page = fetch_page("https://www.gov.cn/a", max_chars=500)

    assert page.truncated is True
    assert len(page.text) <= 500
    assert page.total_chars > 500
    # 截断必须体现在 payload 里，模型据此知道要调大 max_chars
    assert "truncated" in page.to_payload()
    assert page.to_payload()["truncated"] is True


def test_default_budget_is_8000() -> None:
    """默认预算不能大到挤爆 transcript（上限 12000）。"""

    assert DEFAULT_MAX_CHARS == 8_000


def test_not_truncated_when_within_budget(patch_client) -> None:
    patch_client(_FakeResponse(_law_html()))
    page = fetch_page("https://www.gov.cn/a")
    assert page.truncated is False
    assert page.total_chars == len(page.text)


# ---------------------------------------------------------------------------
# 错误分类：必须能区分「地址错」「被拦」「不是文本」「没内容」
# ---------------------------------------------------------------------------


def test_network_error_is_retryable(patch_client) -> None:
    patch_client(httpx.ConnectError("boom"))
    with pytest.raises(PageFetchError) as excinfo:
        fetch_page("https://www.gov.cn/a")
    assert excinfo.value.code == PAGE_NETWORK_ERROR
    assert excinfo.value.retryable is True


def test_4xx_not_retryable_5xx_retryable(patch_client) -> None:
    """4xx 是地址错了，重试无用；5xx 可能是瞬时故障。"""

    patch_client(_FakeResponse("", status_code=404))
    with pytest.raises(PageFetchError) as excinfo:
        fetch_page("https://www.gov.cn/a")
    assert excinfo.value.code == PAGE_HTTP_ERROR
    assert excinfo.value.retryable is False

    patch_client(_FakeResponse("", status_code=503))
    with pytest.raises(PageFetchError) as excinfo2:
        fetch_page("https://www.gov.cn/a")
    assert excinfo2.value.retryable is True


def test_binary_content_type_rejected(patch_client) -> None:
    """PDF/图片不能当正文塞进模型上下文。"""

    patch_client(_FakeResponse(content=b"%PDF-1.4", content_type="application/pdf"))
    with pytest.raises(PageFetchError) as excinfo:
        fetch_page("https://www.gov.cn/a.pdf")
    assert excinfo.value.code == PAGE_UNSUPPORTED_CONTENT_TYPE


def test_empty_content_raises(patch_client) -> None:
    patch_client(_FakeResponse("<html><body></body></html>"))
    with pytest.raises(PageFetchError) as excinfo:
        fetch_page("https://www.gov.cn/a")
    assert excinfo.value.code == PAGE_EMPTY_CONTENT

# ---------------------------------------------------------------------------
# 能力清单接线：与 web_search 同开关
# ---------------------------------------------------------------------------


def test_fetch_page_registered_alongside_web_search() -> None:
    """抓正文能力必须与 web_search 同时可用、同时消失。

    两者本质是同一个「访问外网」授权。拆成两个开关只会让技能写得更复杂，
    而企业要么能联网、要么不能，不存在「能搜但不能抓」的真实需求。
    """

    from app.core.capability.manifest import (
        _fetch_page_descriptor,
        _web_search_descriptor,
    )

    search = _web_search_descriptor()
    fetch = _fetch_page_descriptor()
    assert fetch.name == "fetch_page"
    assert fetch.kind == "internal"
    # 与检索同等副作用等级：都是只读外网
    assert fetch.metadata.get("side_effect") == search.metadata.get("side_effect")
    assert fetch.input_schema["required"] == ["url"]


def test_fetch_page_descriptor_separates_from_search_summary() -> None:
    """描述必须点明「摘要不是正文」这个分工。

    现场反复出现的错误就是模型拿 60 字摘要当条款原文，或在检索里换词循环。
    描述里不写清分工，新能力会被当成 web_search 的同义替代品。
    """

    from app.core.capability.manifest import _fetch_page_descriptor

    description = _fetch_page_descriptor().description
    assert "摘要" in description
    assert "正文" in description
    # 要给出「先搜后抓」的两段式用法
    assert "web_search" in description


def test_max_chars_upper_bound_stays_inside_transcript_budget() -> None:
    """``max_chars`` 上限必须落在 transcript 预算内。

    这是一条防回归断言，理由是踩过的坑：``_bounded_capability_result`` 只在
    ``knowledge_search`` 上做分级降档，其他能力**超预算就直接截成
    ``preview: serialized[:12000]``** —— 半截 JSON。模型读不懂，这次抓取
    完全白费，而且它看不出是「被截断了」还是「页面本来就这样」。
    所以正文上限不能给到 20000，必须给元数据留出余量。
    """

    from app.core.capability.manifest import _fetch_page_descriptor
    from app.core.engine.step_defs import _CAPABILITY_RESULT_TRANSCRIPT_MAX_CHARS
    from app.web_search.page import MAX_ALLOWED_CHARS

    schema_max = _fetch_page_descriptor().input_schema["properties"]["max_chars"]["maximum"]
    assert schema_max == MAX_ALLOWED_CHARS
    # 正文上限 + url/title/notice/元数据的余量（约 1.5K）要装得进预算
    assert MAX_ALLOWED_CHARS + 1_500 <= _CAPABILITY_RESULT_TRANSCRIPT_MAX_CHARS


def test_fetch_page_text_redacted_in_audit_but_kept_in_cache() -> None:
    """正文不进调用明细，但要留在 response_cache 里。

    8000 字网页原文写进 ``harness_invocations.result_json`` 会让「调用明细」
    里糊一大段网页；但完全不留又没法排查「到底抓到了什么」。所以对齐
    既有 ``content`` 的语义：审计脱敏、缓存保留。
    """

    from app.core.engine.invoke_support import _audit_result

    result = {
        "success": True,
        "data": {
            "url": "https://www.gov.cn/a",
            "title": "单用途商业预付卡管理办法（试行）",
            "text": "第七条 发卡企业应在开展单用途卡业务之日起30日内办理备案……",
            "truncated": False,
            "total_chars": 4969,
        },
        "citations": [
            {
                "index": 1,
                "title": "某法规",
                "url": "https://www.gov.cn/a",
                "source_ref": "https://www.gov.cn/a",
                "source_type": "web",
            }
        ],
    }
    audited = _audit_result(result)

    assert audited["data"]["text"] == "<redacted>"
    # 定位信息必须留着：排查「抓到哪一页、抓全了没」全靠它
    assert audited["data"]["url"] == "https://www.gov.cn/a"
    assert audited["data"]["total_chars"] == 4969
    assert audited["data"]["truncated"] is False
    # 原结果对象不能被子函数副作用改坏（invoke 随后还要拿它写缓存）
    assert result["data"]["text"].startswith("第七条")


# ---------------------------------------------------------------------------
# 条款索引（2026-12-01）
#
# 现场故障：模型拿到正文后不知道有哪几条，用 exec_command 逐条
# `t.find('第七条')` 试探，一次运行探了 10 次、动作数打满 16 被中断。
# 把条标一次性返回，那批探测轮次才会消失。
# ---------------------------------------------------------------------------
def test_article_index_lists_articles_in_order_without_duplicates() -> None:
    text = (
        "第一章 总则\n"
        "第一条 为加强单用途商业预付卡管理，制定本办法。\n"
        "第二条 本办法适用于从事零售业、住宿餐饮业的企业法人。\n"
        "第七条 发卡企业应在开展业务之日起30日内备案。\n"
        "第七条 重复出现的条标不应重复登记。\n"
        "第二十五条 预收资金余额比例。\n"
    )
    assert extract_article_index(text) == [
        "第一条",
        "第二条",
        "第七条",
        "第二十五条",
    ]


def test_article_index_is_empty_without_articles() -> None:
    assert extract_article_index("") == []
    assert extract_article_index("这是一篇没有任何条款编号的新闻正文。") == []


def test_article_index_is_capped() -> None:
    text = " ".join(f"第{n}条 内容。" for n in range(1, 200))
    articles = extract_article_index(text)
    assert len(articles) == ARTICLE_INDEX_MAX
    # 保持正文里的出现顺序
    assert articles[0] == "第1条"


def test_payload_carries_article_index() -> None:
    page = PageContent(
        url="https://www.gov.cn/a",
        final_url="https://www.gov.cn/a",
        title="单用途商业预付卡管理办法（试行）",
        text="第一条 总则。第二条 适用范围。第二十五条 资金存管。",
        truncated=False,
        total_chars=30,
        content_type="text/html",
        elapsed_ms=12,
    )
    payload = page.to_payload()
    assert payload["articles"] == ["第一条", "第二条", "第二十五条"]
    assert payload["article_count"] == 3
