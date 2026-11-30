"""互联网检索编排：引擎降级 → 归一化去重 → 召回充分性判定。

设计要点（每一条都对应一个现场踩过的问题）：

1. **被反爬拦住不等于没有结果**。百度无 UA 请求会返回 HTTP 200 的验证页，
   旧实现 ``except Exception: return None`` 把这种情况变成空列表，模型据此
   回答「未找到相关信息」。现在一律抛 ``WebSearchError(WEB_SEARCH_BLOCKED)``。
2. **只在一个引擎拿到足够结果时才停**。降级条件是「失败」或「有效条数
   不足下限」，不是「一条都没有」——单条结果不足以支撑作答。
3. **去重按归一化 URL**，不按标题：同一篇文章在不同站点转载有不同标题，
   而同一 URL 的重复一定是重复。
4. **召回充分性单独判定并如实下传**。``sufficient=False`` 让调用方可以
   明确说「公开检索不足以回答，请补充 …」，而不是硬凑。
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.web_search.engines import EngineSpec, get_engines
from app.web_search.fetch import (
    MIN_RELEVANCE,
    clean_text,
    detect_block,
    host_matches_site,
    is_channel_url,
    is_noise_title,
    make_client,
    normalize_site,
    relevance_score,
    resolve_redirect,
    site_of,
)
from app.web_search.models import (
    WEB_SEARCH_ALL_ENGINES_FAILED,
    WEB_SEARCH_BLOCKED,
    WEB_SEARCH_EMPTY_QUERY,
    WEB_SEARCH_HTTP_ERROR,
    WEB_SEARCH_INVALID_SITE,
    WEB_SEARCH_NETWORK_ERROR,
    WEB_SEARCH_OFFTOPIC,
    WEB_SEARCH_PARSE_EMPTY,
    WEB_SEARCH_SITE_NOT_MATCHED,
    WebSearchError,
    WebSearchHit,
    WebSearchQuery,
    WebSearchResult,
)
from app.web_search.query import build_search_query

#: 单次检索认为「够用」的最小有效条数。低于它继续降级到下一个引擎，
#: 全部引擎都试完仍不足则把 ``sufficient`` 置 False（结果照样返回）。
MIN_SUFFICIENT_HITS = 3

#: 摘要下限：短于它的条目说明只抓到了标题行，正文区选择器失配。
MIN_SNIPPET_CHARS = 24

#: 参与相关性判定的条目数。只看前几条即可：引擎若理解了查询，头部结果
#: 必然命中核心词；反过来，头部全跑题时后面的条目也救不回来。
RELEVANCE_SAMPLE_SIZE = 5


def _dedupe_key(url: str) -> str:
    """去重键：忽略协议、www、末尾斜杠与常见追踪参数。"""

    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/")
    return f"{host}{path}"


def _is_acceptable(hit: WebSearchHit) -> bool:
    if not hit.title or not hit.url:
        return False
    if is_noise_title(hit.title):
        return False
    if is_channel_url(hit.url):
        return False
    if len(hit.title) < 4:
        return False
    return True


def _collect(
    spec: EngineSpec,
    html: str,
    *,
    client: httpx.Client,
    query: WebSearchQuery,
    start_rank: int,
) -> list[WebSearchHit]:
    raw_hits = spec.parse(html, base_url=spec.base_url)
    collected: list[WebSearchHit] = []
    seen: set[str] = set()
    rank = start_rank
    for raw in raw_hits:
        title = clean_text(raw.title, limit=180)
        snippet = clean_text(raw.snippet, limit=520)
        url = raw.url
        if not url or not title:
            continue
        if is_noise_title(title) or is_channel_url(url):
            continue
        key = _dedupe_key(url)
        if key in seen:
            continue
        seen.add(key)
        collected.append(
            WebSearchHit(
                title=title,
                url=url,
                snippet=snippet,
                rank=rank,
                engine=spec.name,
                site=site_of(url),
                published_at=clean_text(raw.published_at, limit=32),
            )
        )
        rank += 1
    return collected


#: 中转链特征。百度普通结果是 ``baidu.com/link?url=``（按 host 判），
#: 搜狗是**相对路径** ``/link?url=``（按 path 判）——两种都要能还原。
_REDIRECT_HINTS = ("baidu.com/link", "sogou.com/link", "/link?url=", "link?url=")


def _fill_redirects(
    client: httpx.Client,
    hits: list[WebSearchHit],
    *,
    limit: int,
) -> None:
    """还原中转跳转链（原地改 ``url`` / ``site``）。

    还原失败时**保留原链接而不是丢弃条目**：点开跳转链仍能到达目标站，
    丢条目会让召回直接变少。
    """

    resolved = 0
    for hit in hits:
        if resolved >= limit:
            break
        if not any(marker in hit.url for marker in _REDIRECT_HINTS):
            continue
        target = resolve_redirect(client, hit.url)
        resolved += 1
        if target:
            hit.url = target
            hit.site = site_of(target)


def _snippet_for_fallback(hit: WebSearchHit) -> str:
    return hit.snippet or hit.title


def _warmup(client: httpx.Client, specs: list[EngineSpec]) -> str:
    """访问各引擎首页换 cookie，返回首个错误（全成功返回空串）。

    失败**不阻断**检索：某些引擎（Bing）本来就不需要 cookie，预热失败
    只损失那一个引擎，其余照常降级。
    """

    first_error = ""
    for spec in specs:
        if not spec.home_url:
            continue
        try:
            client.get(spec.home_url)
        except httpx.HTTPError as exc:
            if not first_error:
                first_error = f"{spec.name}: {type(exc).__name__}: {exc}"
    return first_error


def search_web(query: WebSearchQuery | str, **overrides: Any) -> WebSearchResult:
    """执行一次互联网检索。

    参数既接受 :class:`WebSearchQuery` 也接受裸字符串（公开 API 与 Harness
    两边调用形态不同，统一在这里兼容，避免上面各写一层适配）。
    """

    if isinstance(query, str):
        request = WebSearchQuery(query=query, **overrides)
    else:
        if overrides:
            raise TypeError("search_web 收到 WebSearchQuery 时不再接受额外参数")
        request = query

    text = (request.query or "").strip()
    if not text:
        raise WebSearchError(WEB_SEARCH_EMPTY_QUERY, "检索词不能为空。")

    # 目标站点限定：格式不合法直接报错，不静默降级成「不限站点」——
    # 调用方以为限定生效了、实际查到全网，比直接失败更危险。
    try:
        site = normalize_site(request.site)
    except ValueError as exc:
        raise WebSearchError(
            WEB_SEARCH_INVALID_SITE,
            str(exc),
            retryable=False,
        ) from exc

    # 口语问句改写成关键词。放在入口而不是各调用点：Harness 的模型自主调用
    # 与知识快路径的代码直调共用这里，改一处两条路径都生效。
    # 改写只影响送给引擎的检索词，``WebSearchResult.query`` 保留原始 query。
    text, query_note = build_search_query(text)

    # 站点限定拼在**改写之后**：问句壳已剥干净，拼进去的 ``site:`` 不会被
    # 尾巴规则（「吗」「有哪些」）拦腰截断。同时另存一份不带限定的词 ——
    # 有些引擎会把 ``site:`` 当成普通词一起匹配，导致召回直接归零，降级时
    # 要用回这一份。
    engine_text = f"{text} site:{site}" if site else text
    bare_text = text

    max_results = max(1, min(int(request.max_results or 8), 20))
    specs = get_engines(request.engines)
    started = time.monotonic()
    attempts: list[dict[str, Any]] = []
    merged: list[WebSearchHit] = []
    #: 被站点限定过滤掉的累计条数（跨引擎）。只用于向调用方说明
    #: 「限定确实生效了、筛掉了多少」，不参与降级决策。
    site_filtered = 0

    with make_client(request.timeout_seconds) as client:
        # 预热一次首页拿 cookie。实测这步是硬前提而非优化：
        # 同一 IP 上「直接搜」会被百度丢验证码页、被搜狗 302 到 /antispider/；
        # 先访问首页拿到 BAIDUID / SUID 等 cookie 后，两站都正常返回结果。
        warmup_error = _warmup(client, specs)
        if warmup_error:
            attempts.append(
                {
                    "engine": "_warmup",
                    "ok": False,
                    "error_code": WEB_SEARCH_NETWORK_ERROR,
                    "error": warmup_error,
                    "elapsed_ms": 0,
                }
            )
        for index, spec in enumerate(specs):
            if index > 0 and request.inter_engine_delay_seconds > 0:
                time.sleep(request.inter_engine_delay_seconds)
            attempt_started = time.monotonic()
            try:
                response = client.get(
                    spec.url(engine_text, max_results),
                    headers={"Referer": spec.base_url},
                )
            except httpx.HTTPError as exc:
                attempts.append(
                    {
                        "engine": spec.name,
                        "ok": False,
                        "error_code": WEB_SEARCH_NETWORK_ERROR,
                        "error": f"{type(exc).__name__}: {exc}",
                        "elapsed_ms": int((time.monotonic() - attempt_started) * 1000),
                    }
                )
                continue

            if response.status_code >= 400:
                attempts.append(
                    {
                        "engine": spec.name,
                        "ok": False,
                        "error_code": WEB_SEARCH_HTTP_ERROR,
                        "error": f"HTTP {response.status_code}",
                        "elapsed_ms": int((time.monotonic() - attempt_started) * 1000),
                    }
                )
                continue

            html = response.text or ""
            block_marker = detect_block(html)
            if block_marker:
                attempts.append(
                    {
                        "engine": spec.name,
                        "ok": False,
                        "error_code": WEB_SEARCH_BLOCKED,
                        "error": f"命中反爬特征: {block_marker}",
                        "elapsed_ms": int((time.monotonic() - attempt_started) * 1000),
                    }
                )
                continue

            hits = _collect(
                spec,
                html,
                client=client,
                query=request,
                start_rank=len(merged) + 1,
            )
            if not hits:
                attempts.append(
                    {
                        "engine": spec.name,
                        "ok": False,
                        "error_code": WEB_SEARCH_PARSE_EMPTY,
                        "error": "页面可访问但未解析出有效条目（选择器可能已失配）",
                        "elapsed_ms": int((time.monotonic() - attempt_started) * 1000),
                    }
                )
                continue

            if request.resolve_redirects:
                _fill_redirects(client, hits, limit=min(len(hits), max_results))

            # 站点限定：在相关性判定**之前**按域名筛掉不属于目标站的结果。
            #
            # 顺序很关键 —— 相关性分数是按「结果文本覆盖了多少检索词实义汉字」
            # 算的。若先筛后判，一批全是自家站点的结果很容易拿满分；若把
            # ``site:gov.cn`` 里的汉字算进去，覆盖率又会被无故拉低、把正常
            # 召回误判成跑题。所以这里先按域名筛，后面的相关性仍用
            # ``bare_text``（不含 site:）计算。
            #
            # 为什么非筛不可：实测 bing 对 ``site:`` 完全无视（加了与没加
            # 返回同样的 8 条），只有 baidu_news 真正生效。不自己兜底，
            # 「限定在 gov.cn」在 bing 这条主链上就是句空话。
            if site:
                kept = [item for item in hits if host_matches_site(item.site, site)]
                site_filtered += len(hits) - len(kept)
                if not kept:
                    # 该引擎一条都没落在目标站点内 —— 与「解析为空」区分开，
                    # 否则模型会以为是站点没有内容，而不是这个引擎不支持限定。
                    attempts.append(
                        {
                            "engine": spec.name,
                            "ok": False,
                            "error_code": WEB_SEARCH_SITE_NOT_MATCHED,
                            "error": (
                                f"返回的 {len(hits)} 条结果均不在目标站点 {site} 内"
                                "（该引擎可能忽略了 site: 限定）"
                            ),
                            "hit_count": 0,
                            "elapsed_ms": int((time.monotonic() - attempt_started) * 1000),
                        }
                    )
                    continue
                hits = kept

            # 相关性判定：条数够不代表召回有效。
            #
            # 现场故障：Bing 对长中文专名会整句退化成单字检索 ——
            # 「单用途商业预付卡管理办法 储值卡」返回 10 条「单（汉语文字）
            # _百度百科」「汉典」，条数满额、内容全跑题。旧逻辑只看条数，
            # 于是 break 收工，永远不会降级到同一条查询能给出商务部令原文的
            # baidu_news / so360。
            #
            # 跑题结果**直接丢弃**而不是留在 merged 里：模型拿到「百度百科
            # 单字的五种读音」只会据此编造法规结论，比召回不足更危险。
            # ``None``（查询无实义汉字，判不了）按相关处理，避免误杀纯英文查询。
            #
            # 用 ``bare_text`` 而不是 ``engine_text``：``site:`` 里的域名只
            # 是限定条件，不该被当成「用户想搜的实义字」参与覆盖率。
            score = relevance_score(
                bare_text,
                [f"{item.title} {item.snippet}" for item in hits[:RELEVANCE_SAMPLE_SIZE]],
            )
            if score is not None and score < MIN_RELEVANCE:
                attempts.append(
                    {
                        "engine": spec.name,
                        "ok": False,
                        "error_code": WEB_SEARCH_OFFTOPIC,
                        "error": (
                            f"结果与检索词无关（字符覆盖率 {score:.2f} < {MIN_RELEVANCE}），"
                            "疑似引擎把查询退化成单字检索"
                        ),
                        "hit_count": len(hits),
                        "relevance": score,
                        "elapsed_ms": int((time.monotonic() - attempt_started) * 1000),
                    }
                )
                continue

            # 跨引擎去重：后面引擎补充的结果不能重复前面的。
            known = {_dedupe_key(item.url) for item in merged}
            fresh = [item for item in hits if _dedupe_key(item.url) not in known]
            for offset, item in enumerate(fresh):
                item.rank = len(merged) + offset + 1
            merged.extend(fresh)

            attempts.append(
                {
                    "engine": spec.name,
                    "ok": True,
                    "error_code": "",
                    "error": "",
                    "hit_count": len(fresh),
                    "relevance": score,
                    "elapsed_ms": int((time.monotonic() - attempt_started) * 1000),
                }
            )
            if len(merged) >= MIN_SUFFICIENT_HITS:
                break

    if not merged:
        # 全部引擎都没拿到东西：优先把「被拦」透出去，它比「解析空」更有指导性。
        blocked = [item for item in attempts if item.get("error_code") == WEB_SEARCH_BLOCKED]
        if blocked and len(blocked) == len(attempts):
            raise WebSearchError(
                WEB_SEARCH_BLOCKED,
                "检索请求被搜索引擎反爬拦截，请稍后重试或更换网络出口。",
                retryable=True,
                details={"attempts": attempts},
            )
        # 所有引擎都返回了结果、但全部被判跑题：这是**检索词本身**的问题，
        # 不是网络或反爬问题，如实告知才能让模型停止换词重试。
        offtopic = [item for item in attempts if item.get("error_code") == WEB_SEARCH_OFFTOPIC]
        if offtopic and len(offtopic) == len(attempts):
            raise WebSearchError(
                WEB_SEARCH_OFFTOPIC,
                "各引擎返回的结果均与检索词无关，检索词可能过于宽泛或含非常规专名。",
                retryable=False,
                details={"attempts": attempts},
            )
        # 有结果、但全被站点限定筛光：这是**限定条件太窄**，不是检索词的问题。
        # 必须单独报出来，否则模型会去改写检索词（无效），而不是放宽 site
        # 或改用不限站点的检索 —— 现场就出现过这种「改错方向」的死循环。
        unmatched = [
            item
            for item in attempts
            if item.get("error_code") == WEB_SEARCH_SITE_NOT_MATCHED
        ]
        if site and unmatched:
            raise WebSearchError(
                WEB_SEARCH_SITE_NOT_MATCHED,
                (
                    f"各引擎均未在目标站点 {site} 内检索到结果。"
                    "请放宽 site（例如从具体子站改为上级域名）或不带 site 重试。"
                ),
                retryable=False,
                details={"attempts": attempts, "site": site, "site_filtered": site_filtered},
            )
        raise WebSearchError(
            WEB_SEARCH_ALL_ENGINES_FAILED,
            "所有检索引擎均未返回可用结果。",
            retryable=True,
            details={"attempts": attempts},
        )

    hits = merged[:max_results]
    sufficient = len(hits) >= MIN_SUFFICIENT_HITS
    insufficient_reason = ""
    if not sufficient:
        with_snippet = sum(
            1 for hit in hits if len(_snippet_for_fallback(hit)) >= MIN_SNIPPET_CHARS
        )
        insufficient_reason = (
            f"仅召回 {len(hits)} 条结果（阈值 {MIN_SUFFICIENT_HITS} 条），"
            f"其中 {with_snippet} 条带有效摘要；公开信息可能不足以支撑完整回答。"
        )
    if site:
        # 站点限定生效时把话说清：这是「在 X 站内找到的 N 条」，不是全网 N 条。
        # 模型据此才不会把「限定范围内没有」误述成「公开互联网上没有」。
        prefix = f"结果已限定在 {site} 域内（筛除 {site_filtered} 条站外结果）。"
        insufficient_reason = f"{prefix}{insufficient_reason}"

    return WebSearchResult(
        query=request.query,
        search_query=engine_text,
        query_rewrite=query_note,
        hits=hits,
        engine=hits[0].engine if hits else "",
        attempts=attempts,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        site=site,
        site_filtered=site_filtered,
        sufficient=sufficient,
        insufficient_reason=insufficient_reason,
    )