"""ARCH-batch-prompt：批量送评（拼批 + 显式 index 解析 + 回退 + 等价性护栏）。

守的验收点（对应设计 §11 全部 5 类 + 建议补充）：

1. **模型少回一条**：批内 3 条只回 2 条 → 缺失条目按
   「结果缺失：模型未返回该行」失败落库，其余 2 条照常，且**不触发回退**（§3/§4）；
2. **重复 index**：保留首次出现，后续忽略并记 warning（§3）；
3. **整批 output 非 JSON / 无 results**：整批失败 → 回退逐条各重试一次（§4）；
4. **batch_size=1 与逐条等价**：两次调用的 user message 字节完全一致、
   system prompt 一致、缓存键一致，`items`/`results` 外壳不存在（§9）；
5. **越界 index 丢弃**：`index < 0` 或 `≥ 批大小` 的条目被丢弃且记 warning（§3）。

补充（设计 §11 末尾建议）：

6. 缓存命中条目不参与拼批（不占 index / chars 配额，§6）；
7. `batch_chars` 累计超限提前切批（§5）；
8. 重复文本替身去重在批量路径下仍生效（§6）；
9. 批量成功后逐条按原文回写进程缓存，缓存键构成与单条路径一致（§6）；
10. 批量路径的 sink 同样要在执行单元线程内 bind（ContextVar 不跨线程）；
11. 单条超长按 `max_chars` 先截断再拼批（§10）。

统一使用 fake LLM client（§11）：批量行为依赖动态拼批内容，录制 fixture
无法覆盖 index 组合变化。
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from app.observability.spans import emit_span_event
from app.ota_review import POLARITY_NEGATIVE, POLARITY_NEUTRAL, POLARITY_POSITIVE
from app.ota_review.catalog import DEFAULT_CATALOG_PATH, TagCatalog
from app.ota_review.tagger import (
    MISSING_RESULT_MESSAGE,
    Tagger,
)

# ---------------------------------------------------------------- fixture


@pytest.fixture(autouse=True)
def _reset_catalog() -> Iterator[None]:
    """单例是进程级的，会串到别的用例。"""
    TagCatalog.reset()
    yield
    TagCatalog.reset()


@pytest.fixture(scope="module")
def catalog() -> TagCatalog:
    return TagCatalog.load(DEFAULT_CATALOG_PATH)


# ---------------------------------------------------------------- fake 客户端


class ScriptedClient:
    """按调用序次回放响应的假客户端（批量 / 单条应答由用例自行编排）。

    响应条目可以是任意对象；若是 `BaseException` 则该次调用抛出它。
    记录每次调用的 `(system_prompt, user_payload)`，供等价性字节对比。
    """

    def __init__(self, responses: list[Any], *, model: str = "stub-model") -> None:
        self.responses = list(responses)
        self.model = model
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()

    def generate_json(
        self,
        system_prompt: str,
        user_payload: dict[str, Any],
        cancellation: Any = None,
        **kwargs: Any,
    ) -> Any:
        del cancellation, kwargs
        with self._lock:
            self.calls.append((system_prompt, dict(user_payload)))
            index = len(self.calls) - 1
        response = self.responses[min(index, len(self.responses) - 1)]
        if isinstance(response, BaseException):
            raise response
        return response

    @property
    def call_count(self) -> int:
        return len(self.calls)


class AutoBatchClient:
    """双模式假客户端（§2）：单条 payload 原样回，批量 payload 按 items 逐条回。

    批量契约：`{"items": [...]}` → `{"results": [{"index": i, <单条响应>}]}`。
    每次调用发一条 `llm.stub` span 事件，让「sink 有没有在执行单元线程内
    bind 上」变成可断言的事实。
    """

    def __init__(
        self,
        response: Any = None,
        *,
        model: str = "stub-model",
    ) -> None:
        self.response = response if response is not None else {"polarity": "正向", "tags": []}
        self.model = model
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()

    def generate_json(
        self,
        system_prompt: str,
        user_payload: dict[str, Any],
        cancellation: Any = None,
        **kwargs: Any,
    ) -> Any:
        del cancellation, kwargs
        with self._lock:
            self.calls.append((system_prompt, dict(user_payload)))
        emit_span_event("llm.stub", {"thread": threading.current_thread().name})
        items = user_payload.get("items") if isinstance(user_payload, dict) else None
        if isinstance(items, list):
            return {
                "results": [
                    {"index": entry.get("index"), **self.response}
                    for entry in items
                    if isinstance(entry, dict)
                ]
            }
        return self.response

    @property
    def call_count(self) -> int:
        return len(self.calls)


def _tagger(catalog: TagCatalog, client: Any, **kwargs: Any) -> Tagger:
    return Tagger(catalog, client_factory=lambda: client, **kwargs)


def _payload_bytes(payload: dict[str, Any]) -> bytes:
    """user message 的规范字节形态（键序无关的稳定对比）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


# ---------------------------------------------------------------- §3.1 漏回一条


def test_missing_index_fails_only_that_item_without_fallback(catalog: TagCatalog) -> None:
    """批内 3 条只回 2 条：缺失条目按「结果缺失」失败，其余照常，不整批作废。"""
    client = ScriptedClient(
        [
            {
                "results": [
                    {
                        "index": 0,
                        "polarity": "负向",
                        "reason": "上菜慢",
                        "tags": [{"detail": "上菜慢"}],
                    },
                    # index 1 漏回
                    {"index": 2, "polarity": "正向", "reason": "不错", "tags": []},
                ]
            }
        ]
    )
    tagger = _tagger(catalog, client)
    outcomes = tagger.tag_many(["上菜太慢", "第二条评价", "菜品很新鲜"], concurrency=1)

    assert client.call_count == 1  # 单条失败不触发整批回退（§4）
    assert len(outcomes) == 3

    missing = outcomes[1]
    assert missing.result.error == MISSING_RESULT_MESSAGE
    assert missing.result.polarity is None
    assert missing.result.tags == []
    assert missing.called_model is True

    first = outcomes[0]
    assert first.result.error is None
    assert first.result.polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in first.result.tags] == ["上菜慢"]

    third = outcomes[2]
    assert third.result.error is None
    assert third.result.polarity == POLARITY_POSITIVE


# ---------------------------------------------------------------- §3.2 重复 index


def test_duplicate_index_keeps_first_and_warns(
    catalog: TagCatalog, caplog: pytest.LogCaptureFixture
) -> None:
    """重复 index 保留首次出现，后续忽略并记 warning，其余条目不受影响。"""
    client = ScriptedClient(
        [
            {
                "results": [
                    {
                        "index": 0,
                        "polarity": "负向",
                        "reason": "首次：上菜慢",
                        "tags": [{"detail": "上菜慢"}],
                    },
                    {
                        "index": 0,  # 重复 → 忽略
                        "polarity": "正向",
                        "reason": "第二次：不该生效",
                        "tags": [],
                    },
                    {"index": 1, "polarity": "正向", "reason": "不错", "tags": []},
                ]
            }
        ]
    )
    tagger = _tagger(catalog, client)
    with caplog.at_level(logging.WARNING, logger="app.ota_review.tagger"):
        outcomes = tagger.tag_many(["上菜太慢", "菜品很新鲜"], concurrency=1)

    assert client.call_count == 1
    assert outcomes[0].result.polarity == POLARITY_NEGATIVE
    assert outcomes[0].result.reason == "首次：上菜慢"
    assert [tag.detail for tag in outcomes[0].result.tags] == ["上菜慢"]
    assert outcomes[1].result.polarity == POLARITY_POSITIVE
    assert outcomes[1].result.error is None
    assert any("duplicate index" in record.message for record in caplog.records)


# ---------------------------------------------------------------- §3.3 越界 index


def test_out_of_range_index_dropped_with_warning(
    catalog: TagCatalog, caplog: pytest.LogCaptureFixture
) -> None:
    """越界 index（<0 或 ≥ 批大小）丢弃该条输出并记 warning，不映射到任何行。"""
    client = ScriptedClient(
        [
            {
                "results": [
                    {"index": 0, "polarity": "负向", "tags": [{"detail": "上菜慢"}]},
                    {"index": 5, "polarity": "正向", "tags": []},  # ≥ 批大小 2 → 丢弃
                    {"index": -1, "polarity": "正向", "tags": []},  # < 0 → 丢弃
                    "not-even-a-dict",  # 非对象条目 → 丢弃
                ]
            }
        ]
    )
    tagger = _tagger(catalog, client)
    with caplog.at_level(logging.WARNING, logger="app.ota_review.tagger"):
        outcomes = tagger.tag_many(["上菜太慢", "服务很好"], concurrency=1)

    assert client.call_count == 1  # 越界丢弃不触发回退
    assert outcomes[0].result.error is None
    assert outcomes[0].result.polarity == POLARITY_NEGATIVE
    # index 1 的结果被越界条目挤掉了 → 该条按缺项失败口径落库
    assert outcomes[1].result.error == MISSING_RESULT_MESSAGE
    assert outcomes[1].result.polarity is None
    assert any("out-of-range index" in record.message for record in caplog.records)


# ---------------------------------------------------------------- §4 整批失败回退


def test_whole_batch_garbage_falls_back_to_single_retry_once(catalog: TagCatalog) -> None:
    """整批 output 非 JSON → 整批失败 → 回退逐条路径各重试一次 → 全部成功。

    回退调用走单条分支：user payload 是 `{"text": ...}`，不是 `items` 外壳。
    """
    client = ScriptedClient(
        [
            "not-json-at-all",  # 第 1 次：批量调用，返回非 JSON
            {"polarity": "负向", "reason": "上菜慢", "tags": [{"detail": "上菜慢"}]},
            {"polarity": "正向", "reason": "不错", "tags": []},
        ]
    )
    tagger = _tagger(catalog, client)
    outcomes = tagger.tag_many(["上菜太慢", "菜品很新鲜"], concurrency=1)

    assert client.call_count == 3  # 1 批 + 2 条各重试一次
    assert client.calls[0][1].keys() == {"items"}  # 第 1 次是批量契约
    for index, text in enumerate(("上菜太慢", "菜品很新鲜")):
        _system_prompt, payload = client.calls[index + 1]
        assert payload == {"text": text}  # 回退走单条分支（§9 同一路径）
    assert [outcome.result.polarity for outcome in outcomes] == [
        POLARITY_NEGATIVE,
        POLARITY_POSITIVE,
    ]
    assert all(outcome.result.error is None for outcome in outcomes)


def test_whole_batch_error_then_fallback_failure_marks_items_failed(
    catalog: TagCatalog,
) -> None:
    """批量调用抛异常 + 逐条重试仍失败 → 条目标 failed，不再无限重试。"""
    from app.llm import LLMError

    client = ScriptedClient(
        [
            LLMError("gateway 502"),  # 批量调用失败
            LLMError("gateway 502"),  # 条 1 回退失败
            LLMError("gateway 502"),  # 条 2 回退失败
        ]
    )
    tagger = _tagger(catalog, client)
    outcomes = tagger.tag_many(["上菜太慢", "菜品很新鲜"], concurrency=1)

    assert client.call_count == 3  # 1 批 + 2 条各一次，没有额外重试
    assert all(outcome.result.polarity is None for outcome in outcomes)
    assert all(outcome.result.error is not None for outcome in outcomes)


def test_batch_output_without_results_field_falls_back(catalog: TagCatalog) -> None:
    """返回是合法 JSON 但没有 `results` 字段 → 同样整批失败回退（解析层失败）。"""
    client = ScriptedClient(
        [
            {"polarity": "正向", "tags": []},  # 单条形状被塞进了批量调用
            {"polarity": "负向", "tags": [{"detail": "上菜慢"}]},
            {"polarity": "正向", "tags": []},
        ]
    )
    tagger = _tagger(catalog, client)
    outcomes = tagger.tag_many(["上菜太慢", "菜品很新鲜"], concurrency=1)

    assert client.call_count == 3
    assert [outcome.result.polarity for outcome in outcomes] == [
        POLARITY_NEGATIVE,
        POLARITY_POSITIVE,
    ]


# ---------------------------------------------------------------- §9 等价性护栏


def test_batch_size_one_is_byte_identical_to_single_path(catalog: TagCatalog) -> None:
    """`batch_size=1` 必须与既有逐条路径**逐字等价**（§9）。

    用两个独立 Tagger 分别跑 `tag_many(batch_size=1)` 与逐条 `tag_one_detail`，
    逐次对比：user message 字节、system prompt 字节、缓存键完全一致；
    payload 只有 `{"text": ...}`，没有 `items` / `results` 外壳。
    """
    texts = ["上菜太慢", "餐厅在二楼，晚上七点营业", "菜品很新鲜"]
    single_response = {
        "polarity": "负向",
        "reason": "上菜慢",
        "tags": [{"detail": "上菜慢"}],
    }

    client_many = ScriptedClient([single_response] * 3)
    tagger_many = _tagger(catalog, client_many, batch_size=1)
    outcomes = tagger_many.tag_many(
        texts, concurrency=1, review_id_prefix="r"
    )

    client_one = ScriptedClient([single_response] * 3)
    tagger_one = _tagger(catalog, client_one, batch_size=1)
    expected = [
        tagger_one.tag_one_detail(text, review_id=f"r{index + 1}")
        for index, text in enumerate(texts)
    ]

    # 同一次数、同一 system prompt 字节
    assert client_many.call_count == client_one.call_count == 3
    assert tagger_many.system_prompt == tagger_one.system_prompt
    for index in range(3):
        prompt_many, payload_many = client_many.calls[index]
        prompt_one, payload_one = client_one.calls[index]
        assert prompt_many.encode("utf-8") == prompt_one.encode("utf-8")
        # user message 字节完全一致，且仍是单条形状
        assert _payload_bytes(payload_many) == _payload_bytes(payload_one)
        assert set(payload_many.keys()) == {"text"}
        assert "items" not in payload_many
        # 不经过批量解析器：raw 里没有 results 外壳
        assert "results" not in outcomes[index].raw
        assert outcomes[index].raw == expected[index].raw
        # 结论与缓存键一致
        assert outcomes[index].result.polarity == expected[index].result.polarity
        assert outcomes[index].result.id == expected[index].result.id
        assert tagger_many._cache_key(
            texts[index], client_many
        ) == tagger_one._cache_key(texts[index], client_one)


# ---------------------------------------------------------------- §5 chars 提前切批


def test_batch_chars_cap_splits_batch_early(catalog: TagCatalog) -> None:
    """累计 chars 超限提前切批：前 2 条一批（批量契约），第 3 条独占一批（单条分支）。"""
    client = AutoBatchClient()
    tagger = _tagger(catalog, client, batch_size=10, batch_chars=17)
    texts = ["菜很新鲜哦真好吃", "服务也很热情周到", "环境干净整洁"]  # 各 8/8/6 字符
    outcomes = tagger.tag_many(texts, concurrency=1)

    assert client.call_count == 2
    _prompt, batch_payload = client.calls[0]
    assert set(batch_payload.keys()) == {"items"}
    assert [entry["text"] for entry in batch_payload["items"]] == texts[:2]
    _prompt, single_payload = client.calls[1]
    assert single_payload == {"text": texts[2]}  # 独占单元走单条分支
    assert len(outcomes) == 3
    assert all(outcome.result.error is None for outcome in outcomes)


def test_batch_index_restarts_at_zero_per_batch(catalog: TagCatalog) -> None:
    """批内 index 从 0 起、批内连续编号，与全局行号解耦（§2）。"""
    client = AutoBatchClient()
    tagger = _tagger(catalog, client, batch_size=2)
    texts = ["一", "二", "三", "四"]
    tagger.tag_many(texts, concurrency=1)

    assert client.call_count == 2
    for call_index in range(2):
        _prompt, payload = client.calls[call_index]
        assert [entry["index"] for entry in payload["items"]] == [0, 1]
        assert [entry["text"] for entry in payload["items"]] == texts[call_index * 2 : call_index * 2 + 2]


# ---------------------------------------------------------------- §6 缓存


def test_cache_hit_items_do_not_enter_batch(catalog: TagCatalog) -> None:
    """缓存命中的条目不参与拼批（不占 index、不占 chars 配额），直接取缓存结果。"""
    client = AutoBatchClient()
    tagger = _tagger(catalog, client)

    # 先单独打一条，把结论写进进程缓存
    first = tagger.tag_one_detail("上菜太慢")
    assert first.called_model is True
    assert client.call_count == 1

    outcomes = tagger.tag_many(["上菜太慢", "菜品很新鲜", "服务很好"], concurrency=1)

    assert client.call_count == 2  # 预热 1 次 + 批量 1 次（批里只有 2 条新文本）
    _prompt, payload = client.calls[1]
    assert [entry["text"] for entry in payload["items"]] == ["菜品很新鲜", "服务很好"]
    assert outcomes[0].cached is True
    assert outcomes[0].called_model is False
    assert outcomes[1].called_model is True
    assert outcomes[2].called_model is True


def test_batch_results_are_written_back_to_cache_per_item(catalog: TagCatalog) -> None:
    """批量成功后逐条按其原文回写进程缓存（键构成与单条路径一致，§6）。"""
    client = AutoBatchClient()
    tagger = _tagger(catalog, client)

    outcomes = tagger.tag_many(["上菜太慢", "菜品很新鲜"], concurrency=1)
    assert client.call_count == 1
    assert all(outcome.result.error is None for outcome in outcomes)

    # 同一 Tagger（同一 cache）再打同文本：必须命中缓存，不再调模型
    replay = tagger.tag_one_detail("上菜太慢")
    assert replay.cached is True
    assert replay.called_model is False
    assert replay.result.polarity == outcomes[0].result.polarity
    assert client.call_count == 1

    replay_second = tagger.tag_one_detail("菜品很新鲜")
    assert replay_second.cached is True
    assert client.call_count == 1


# ---------------------------------------------------------------- §6 替身去重


def test_duplicate_texts_still_deduped_in_batch_path(catalog: TagCatalog) -> None:
    """同批重复文本只占批内一个 index，其余条目复制替身结论（去重在拼批之前）。"""
    client = AutoBatchClient({"polarity": "负向", "tags": [{"detail": "上菜慢"}]})
    tagger = _tagger(catalog, client)
    texts = ["上菜太慢", "上菜太慢", "服务很好"]
    outcomes = tagger.tag_many(texts, concurrency=4, review_id_prefix="q")

    assert client.call_count == 1
    _prompt, payload = client.calls[0]
    assert [entry["text"] for entry in payload["items"]] == ["上菜太慢", "服务很好"]
    assert [outcome.deduped for outcome in outcomes] == [False, True, False]
    assert outcomes[1].result.polarity == outcomes[0].result.polarity
    assert outcomes[1].result.id == "q2"


# ---------------------------------------------------------------- §10 边界


def test_overlong_item_is_truncated_before_batching(catalog: TagCatalog) -> None:
    """单条超长仍按 `max_chars` 先截断再拼批，截断只影响该条的送评文本。"""
    client = AutoBatchClient()
    tagger = _tagger(catalog, client, max_chars=5)
    long_text = "菜很新鲜啊真好吃"
    outcomes = tagger.tag_many([long_text, "服务很好"], concurrency=1)

    assert client.call_count == 1
    _prompt, payload = client.calls[0]
    assert [entry["text"] for entry in payload["items"]] == [long_text[:5], "服务很好"]
    assert outcomes[0].result.truncated is True
    assert outcomes[0].result.text == long_text[:5]
    assert outcomes[1].result.truncated is False


# ---------------------------------------------------------------- 跨线程 sink


def test_batch_units_bind_sink_inside_worker_threads(catalog: TagCatalog) -> None:
    """批量分支的 sink 也必须在执行单元线程内 bind（ContextVar 不跨线程）。"""
    records: list[tuple[str, str]] = []
    lock = threading.Lock()

    def sink_factory() -> Any:
        def sink(event_type: str, payload: dict[str, Any]) -> None:
            del payload
            with lock:
                records.append((threading.current_thread().name, event_type))

        return sink

    client = AutoBatchClient()
    tagger = _tagger(catalog, client, batch_size=1)  # 4 条 = 4 个单条单元
    tagger.tag_many(
        [f"第{index}条评价各不相同" for index in range(4)],
        concurrency=4,
        sink_factory=sink_factory,
    )

    threads = {thread for thread, _event in records}
    assert threads, "sink 一次都没被调用，说明 bind 没生效"
    assert any(thread != threading.main_thread().name for thread in threads), threads
    # 批量分支同理：多单元并发时每个单元一次 span（这里用 2 个批量单元验证）
    records.clear()
    tagger2 = _tagger(catalog, client, batch_size=2)  # 4 条 = 2 个批量单元
    tagger2.tag_many(
        [f"又一条不同的评价{index}" for index in range(4)],
        concurrency=2,
        sink_factory=sink_factory,
    )
    assert sum(1 for _t, event in records if event == "llm.stub") == 2


# ---------------------------------------------------------------- 解析降级补充


def test_neutral_batch_results_clear_tags_via_postprocess(catalog: TagCatalog) -> None:
    """批量条目同样走确定性后处理 6 步：中性 + 模型顺手给的标签 → 清空（D-2）。"""
    client = ScriptedClient(
        [
            {
                "results": [
                    {
                        "index": 0,
                        "polarity": "中性",
                        "tags": [{"detail": "环境整体佳"}],
                        "reason": "仅客观陈述",
                    },
                    {"index": 1, "polarity": "负向", "tags": [{"detail": "上菜慢"}]},
                ]
            }
        ]
    )
    tagger = _tagger(catalog, client)
    outcomes = tagger.tag_many(["餐厅在二楼", "上菜太慢"], concurrency=1)

    assert client.call_count == 1
    assert outcomes[0].result.polarity == POLARITY_NEUTRAL
    assert outcomes[0].result.tags == []
    assert outcomes[0].result.reason == "仅客观陈述"
    assert outcomes[1].result.polarity == POLARITY_NEGATIVE
    assert [tag.detail for tag in outcomes[1].result.tags] == ["上菜慢"]
