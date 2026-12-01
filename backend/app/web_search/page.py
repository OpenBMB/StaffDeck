"""网页正文抓取：把 ``web_search`` 给出的 URL 变成可逐字引用的原文。

## 为什么需要这一层

``web_search`` 只返回搜索引擎的**摘要片段**（实测 50~140 字，结尾带
「… 阅读更多」），因为各引擎的结果页本身就只给这么多。而法规核查这类任务
要求「逐字引用条款原文」，摘要顶多能证明「这条法规确实存在」，拿不出条文。

现场故障（2026-11-30）：一次核查里 6 次 ``web_search`` 全部只拿到摘要，
模型于是既无法满足「逐字核验」，又跳过了产出步骤，最终用户看到「没有产物
可下载」。问题不在检索次数，在于**摘要与原文之间缺了一环**。

实测同样的 URL 直接抓正文：337ms、5587 字，第七条/第二十五条/第二十六条
逐字齐全。所以补上这一环，而不是继续让模型换词重试。

## 安全边界（三条都不能少）

1. **只允许 http/https**，且**拦内网地址**。模型能构造任意 URL，不拦就是
   一个可探测内网的 SSRF 出口（``127.0.0.1``、``10.x``、``192.168.x``、
   ``169.254.x``、云厂商元数据地址 ``100.100.100.200`` 等）。
2. **只处理文本类响应**：``text/html`` / ``text/plain`` / ``application/xhtml+xml``。
   二进制（PDF/图片/压缩包）一律拒绝 —— 既没法抽正文，也不该把字节塞进
   模型上下文。
3. **体积与超时都设上限**。正文可能几十万字，直接内联会挤爆 transcript 预算；
   超大页面先截断再返回，并如实标记 ``truncated``。
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from app.web_search.fetch import make_client

# --------------------------------------------------------------------------
# 错误码
# --------------------------------------------------------------------------
PAGE_INVALID_URL = "PAGE_INVALID_URL"
PAGE_BLOCKED_HOST = "PAGE_BLOCKED_HOST"
PAGE_UNSUPPORTED_SCHEME = "PAGE_UNSUPPORTED_SCHEME"
PAGE_UNSUPPORTED_CONTENT_TYPE = "PAGE_UNSUPPORTED_CONTENT_TYPE"
PAGE_HTTP_ERROR = "PAGE_HTTP_ERROR"
PAGE_NETWORK_ERROR = "PAGE_NETWORK_ERROR"
PAGE_EMPTY_CONTENT = "PAGE_EMPTY_CONTENT"


class PageFetchError(RuntimeError):
    """抓取失败的显式错误。

    与 ``WebSearchError`` 同样不使用「返回空串」表达失败：空正文会让模型
    分不清「这页没内容」「被拦了」「解码坏了」，现场表现为它自信地说
    「该页面无条款原文」。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# --------------------------------------------------------------------------
# 预算
# --------------------------------------------------------------------------
#: 单页正文内联上限（字符）。超出后截断并标记 ``truncated``。
#: 定在 8000 而不是更大：这个结果要进 transcript，而
#: ``_CAPABILITY_RESULT_TRANSCRIPT_MAX_CHARS`` 只有 12000 —— 给正文 8000
#: 留出标题/元数据的余量。真需要更多就分段再取，而不是一次灌满。
DEFAULT_MAX_CHARS = 8_000

#: 调用方可要求的正文上限（字符）。**不是**任意值。
#:
#: 这条上限存在的唯一理由：transcript 预算是 12000 字符，而
#: ``_bounded_capability_result`` 在超预算时**不做降档**（那只对
#: ``knowledge_search`` 生效），而是直接截成 ``preview: serialized[:12000]``
#: —— 半截 JSON，模型读不懂，等于这次抓取完全白费。
#: 10000 是「正文 + url/title/notice/元数据」塞进 12000 之后的实测余量。
MAX_ALLOWED_CHARS = 10_000

#: 下载字节上限。正文没读完就超了说明这不是能用的一页，
#: 与其把几十 MB 拉回来再截断，不如早点停。
MAX_DOWNLOAD_BYTES = 3_000_000

#: 单次抓取超时（秒）。比检索略宽松：正文页比搜索结果页大。
DEFAULT_TIMEOUT_SECONDS = 15.0


# --------------------------------------------------------------------------
# 地址安全
# --------------------------------------------------------------------------
#: 额外拦截的云厂商元数据/保留地址。标准库的 ``is_private`` 覆盖不到全部。
_BLOCKED_LITERAL_HOSTS = frozenset(
    {
        "metadata.tencentyun.com",
        "metadata.goog",
        "instance-data",
        "localhost",
        "localhost.localdomain",
    }
)


def _is_blocked_ip(host: str) -> bool:
    """``host`` 若是 IP 字面量且**不是公网地址**，返回 True。

    判据用 ``is_global`` 而不是 ``is_private``：``is_private`` 只覆盖 RFC1918
    等经典私有段，漏掉了几个真实存在的探测目标 ——
    ``100.100.100.200``（阿里云元数据）和 ``100.64.0.0/10``（运营商级 NAT）
    在标准库里既不是 private 也不是 loopback，``is_global`` 才是 False。
    实测这条漏网过，所以反过来用「不是公网就拦」，默认拒绝更安全。

    域名不做 DNS 解析后再判：多一次查询，且会引入解析结果随请求变化的
    TOCTOU 问题。这里拦 IP 字面量与已知元数据域名，够挡住误用与探测；
    真正的出口管控由沙箱网络策略兜底。
    """

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return not ip.is_global


def validate_target_url(url: str) -> str:
    """校验并归一化目标 URL；不合法抛 ``PageFetchError``。"""

    raw = str(url or "").strip()
    if not raw:
        raise PageFetchError(PAGE_INVALID_URL, "抓取地址不能为空。")
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise PageFetchError(PAGE_INVALID_URL, f"抓取地址无法解析：{raw}") from exc
    if parsed.scheme not in {"http", "https"}:
        raise PageFetchError(
            PAGE_UNSUPPORTED_SCHEME,
            f"只支持 http/https，收到 {parsed.scheme or '空'}。",
        )
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise PageFetchError(PAGE_INVALID_URL, f"抓取地址缺少主机名：{raw}")
    if host in _BLOCKED_LITERAL_HOSTS or _is_blocked_ip(host):
        raise PageFetchError(
            PAGE_BLOCKED_HOST,
            f"出于安全考虑，不抓取内网或本地地址：{host}",
        )
    return raw


# --------------------------------------------------------------------------
# 正文抽取
# --------------------------------------------------------------------------
#: 整块丢弃的标签：脚本/样式/导航/页脚/表单，这些不是正文。
_DROP_TAGS = ("script", "style", "noscript", "nav", "footer", "header", "form", "svg", "iframe")

_DROP_TAG_RE = re.compile(
    r"<(?P<tag>" + "|".join(_DROP_TAGS) + r")\b[^>]*>.*?</(?P=tag)\s*>",
    re.S | re.I,
)

#: 正文容器候选：命中就**优先**用，抽不到再退回整页。
#: 政府站点普遍用这些语义化容器，命中后能甩掉侧栏的「相关链接」「政策解读」
#: 等噪声，避免模型把导航文字当条款。
_CONTENT_CONTAINER_RE = re.compile(
    r"<(article|main)\b[^>]*>(?P<body>.*?)</\1\s*>"
    r"|<div[^>]*class=\"[^\"]*(?:article|content|trs_editor|zwgk|pages_content|view)[^\"]*\"[^>]*>"
    r"(?P<body2>.*?)</div\s*>",
    re.S | re.I,
)

_TAG_RE = re.compile(r"<[^>]+>")
_ENTITY_RE = re.compile(r"&(nbsp|amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);", re.I)
_ENTITY_MAP = {"nbsp": " ", "amp": "&", "lt": "<", "gt": ">", "quot": '"'}

_WS_RE = re.compile(r"[ \t\u00a0\u3000]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _decode_entities(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        key = match.group(1).lower()
        if key in _ENTITY_MAP:
            return _ENTITY_MAP[key]
        try:
            if key.startswith("#x"):
                return chr(int(key[2:], 16))
            if key.startswith("#"):
                return chr(int(key[1:]))
        except (ValueError, OverflowError):
            return match.group(0)
        return match.group(0)

    return _ENTITY_RE.sub(_repl, text)


def _strip_tags(html: str) -> str:
    # 块级标签换成换行，保留段落结构 —— 「第一条」「第二条」靠换行才能分开，
    # 全压成一行会让条款边界消失，模型摘录时容易跨条拼接。
    text = re.sub(r"</?(?:p|div|br|li|tr|h[1-6]|section)\b[^>]*>", "\n", html, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = _decode_entities(text)
    text = _WS_RE.sub(" ", text)
    # 每行去掉首尾空白，但保留换行
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    return _BLANK_LINES_RE.sub("\n\n", text).strip()


def _extract_title(html: str) -> str:
    match = re.search(r"<title\b[^>]*>(.*?)</title\s*>", html, re.S | re.I)
    if not match:
        return ""
    return _WS_RE.sub(" ", _decode_entities(_TAG_RE.sub("", match.group(1)))).strip()


def extract_main_text(html: str) -> tuple[str, str]:
    """从 HTML 抽正文，返回 ``(title, text)``。

    先剥掉 script/style/导航等噪声块，再尝试用语义容器缩小范围。容器
    命中且抽出的正文**足够长**才采用 —— 有些站点容器里只有一句「请稍候」，
    那种情况退回整页更可靠。
    """

    title = _extract_title(html)
    cleaned = _DROP_TAG_RE.sub(" ", html or "")

    best = ""
    for match in _CONTENT_CONTAINER_RE.finditer(cleaned):
        body = match.group("body") or match.group("body2") or ""
        candidate = _strip_tags(body)
        if len(candidate) > len(best):
            best = candidate

    whole = _strip_tags(cleaned)
    # 容器内正文至少要有整页的 1/4 才认，否则可能漏掉正文。
    text = best if best and len(best) * 4 >= len(whole) else whole
    return title, text


#: 中文条款序号字符，用于识别「第七条」「第二十五条」这类条标。
_ARTICLE_NUM_CHARS = "零一二三四五六七八九十百千"

#: 匹配正文里的条标。中文数字是法规正文的常规写法；同时兼容阿拉伯数字，
#: 因为部分转载页会把条号转成「第7条」。
_ARTICLE_RE = re.compile(rf"第([{_ARTICLE_NUM_CHARS}]+|\d{{1,4}})条")

#: 条款索引最多列多少条。法规一般在 30~60 条，超过这条线说明这页可能不是
#: 单部法规正文（新闻/目录页），索引本身也是噪声。
#:
#: 取 30 而不是 80：索引要进 transcript，而 ``fetch_page`` 的正文上限已经是
#: 10000，两者相加会逼近 12000 的预算上限。80 条条标序列化后约 630 字符，
#: 30 条约 240 字符——够覆盖绝大多数法规的前半部分，超出部分模型可以按
#: 「第X条」自己补写（错号会被脚本明确报出，比翻正文便宜得多）。
ARTICLE_INDEX_MAX = 30


def extract_article_index(text: str) -> list[str]:
    """列出正文里出现的条标，按首次出现顺序去重。

    ## 为什么必须提供这个

    现场故障（2026-12-01）：模型拿到 ``fetch_page`` 的正文后要决定「引哪几条」，
    但它看不到目录，只能**逐条试探**——实测一次 30.7s 的运行里有 **10 次**
    ``exec_command python3 -c "...t.find('第七条')..."``，就为了把条款号一个个
    打印出来。整轮动作数 16，直接打满 action budget、任务被中断。

    把「这页有哪几条」一次性列出来，那 10 次探测就全部消失了。模型拿到条标
    列表后能直接写 ``laws[].article``，由脚本按条号截原文。
    """

    seen: list[str] = []
    for match in _ARTICLE_RE.finditer(text or ""):
        article = f"第{match.group(1)}条"
        if article in seen:
            continue
        seen.append(article)
        if len(seen) >= ARTICLE_INDEX_MAX:
            break
    return seen


# --------------------------------------------------------------------------
# 抓取
# --------------------------------------------------------------------------
@dataclass(slots=True)
class PageContent:
    """抓取成功的结果。"""

    url: str
    final_url: str
    title: str
    text: str
    #: 是否因超过 ``max_chars`` 被截断
    truncated: bool
    #: 正文总字符数（截断前）
    total_chars: int
    content_type: str
    elapsed_ms: int

    def to_payload(self) -> dict[str, Any]:
        articles = extract_article_index(self.text)
        return {
            "url": self.url,
            "final_url": self.final_url,
            "title": self.title,
            "text": self.text,
            "truncated": self.truncated,
            "total_chars": self.total_chars,
            "content_type": self.content_type,
            "elapsed_ms": self.elapsed_ms,
            "articles": articles,
            "article_count": len(articles),
        }


def fetch_page(
    url: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> PageContent:
    """抓取一页并抽取正文。失败抛 :class:`PageFetchError`。"""

    import time

    target = validate_target_url(url)
    started = time.monotonic()
    limit = max(500, int(max_chars or DEFAULT_MAX_CHARS))

    with make_client(timeout_seconds) as client:
        try:
            response = client.get(target, headers={"Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5"})
        except httpx.HTTPError as exc:
            raise PageFetchError(
                PAGE_NETWORK_ERROR,
                f"抓取失败：{type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc

        if response.status_code >= 400:
            raise PageFetchError(
                PAGE_HTTP_ERROR,
                f"目标页面返回 HTTP {response.status_code}。",
                # 4xx 基本是地址错了，重试无用；5xx 可能是瞬时故障。
                retryable=response.status_code >= 500,
            )

        raw = response.content or b""
        if len(raw) > MAX_DOWNLOAD_BYTES:
            raw = raw[:MAX_DOWNLOAD_BYTES]

        content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type and not (
            content_type.startswith("text/")
            or content_type in {"application/xhtml+xml"}
        ):
            raise PageFetchError(
                PAGE_UNSUPPORTED_CONTENT_TYPE,
                f"目标不是文本页面（content-type={content_type}），无法抽取正文。",
            )

        # 编码：优先响应头，其次 <meta charset>，最后按 UTF-8 宽松解码。
        # 政府站点大量是 GBK/GB2312，直接 .text 会乱码。
        html = _decode_body(raw, response.headers.get("content-type") or "")

    title, text = extract_main_text(html)
    total = len(text)
    if total == 0:
        raise PageFetchError(
            PAGE_EMPTY_CONTENT,
            "页面可访问，但未抽取到正文文本（可能是纯脚本渲染或反爬页）。",
        )
    truncated = total > limit
    if truncated:
        text = text[:limit].rstrip()

    return PageContent(
        url=target,
        final_url=str(response.url),
        title=title,
        text=text,
        truncated=truncated,
        total_chars=total,
        content_type=content_type,
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )


_META_CHARSET_RE = re.compile(
    r"<meta[^>]+charset\s*=\s*[\"']?\s*([a-zA-Z0-9_\-]+)", re.I
)
_HEADER_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?\s*([a-zA-Z0-9_\-]+)", re.I)


def _decode_body(raw: bytes, content_type: str) -> str:
    """按响应头 → meta → UTF-8/gb18030 的顺序解码。

    刻意不退化成「一律 utf-8 + errors='ignore'」：GBK 页面那样解会丢字，
    而丢掉的恰恰可能是条款里的数字。
    """

    candidates: list[str] = []
    match = _HEADER_CHARSET_RE.search(content_type or "")
    if match:
        candidates.append(match.group(1))
    head = raw[:4096].decode("ascii", "ignore")
    meta = _META_CHARSET_RE.search(head)
    if meta:
        candidates.append(meta.group(1))
    candidates.extend(["utf-8", "gb18030"])

    for charset in candidates:
        normalized = charset.lower()
        if normalized in {"gb2312", "gbk"}:
            # gb18030 是 gb2312/gbk 的超集，能多解出字，统一用它。
            normalized = "gb18030"
        try:
            return raw.decode(normalized, "strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")