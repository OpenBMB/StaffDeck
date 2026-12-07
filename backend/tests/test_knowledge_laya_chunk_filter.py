"""证据级语义过滤（Laya 逐候选判相关，2026-12-07）。

背景：小候选短路（``SMALL_CANDIDATE_CHUNK_LIMIT``）会让全部文档/桶直接进入
候选，词法分是唯一闸门；而词法分是词面重合，「电脑键盘」和「电脑端 Outlook」
都命中「电脑」「键盘」，于是无关 chunk 拿到 2.4 分越过 2.0 下限、以 direct
hit 身份进证据包（榜首 17.58）——3 条证据里 2 条来自无关文档。

这里不调词法阈值（会误杀真相关的第二主题：实测「键盘没反应怎么报修，年假
怎么申请」里年假那条只有 1.38 分），而是在证据边界换语义判据：复用已有
``LayaRouter.score_candidates``。默认先影子（只算不采纳）。
"""

from __future__ import annotations

from typing import Any

from app.core.knowledge_flow.routing import LayaCandidateScore, LayaKnowledgeOutcome
from app.db.models import KnowledgeChunk
from app.knowledge.service import (
    LAYA_CHUNK_FILTER_LABEL_CHARS,
    _filter_chunks_via_laya,
    _laya_chunk_label,
)


def _chunk(
    chunk_id: str,
    *,
    content: str = "正文",
    summary: str = "",
    section: str = "",
    related_group: str = "",
) -> KnowledgeChunk:
    return KnowledgeChunk(
        id=chunk_id,
        tenant_id="tenant_demo",
        knowledge_base_id="kb_demo",
        document_id="doc_demo",
        bucket_id="bucket_demo",
        chunk_index=0,
        summary=summary,
        content=content,
        metadata_json={
            "section_title": section,
            "related_group_id": related_group,
        },
    )


class _FakeRouter:
    """只实现 ``score_candidates`` 的 Laya 替身。"""

    enabled = True

    def __init__(self, probabilities: dict[str, float], *, min_confidence: float = 0.7):
        self.min_confidence = min_confidence
        self._probabilities = probabilities
        self.calls: list[dict[str, Any]] = []

    def score_candidates(
        self,
        *,
        query: str,
        candidates: list[tuple[str, str]],
        operation: str,
    ) -> LayaKnowledgeOutcome:
        self.calls.append({"query": query, "candidates": candidates, "operation": operation})
        ids = {candidate_id for candidate_id, _label in candidates}
        scores = [
            LayaCandidateScore(key=key, probability=probability)
            for key, probability in self._probabilities.items()
            if key in ids
        ]
        return LayaKnowledgeOutcome(
            scores=scores,
            candidate_count=len(candidates),
            calls=1,
            latency_ms=42.0,
        )


KEYBOARD = _chunk("kchunk_keyboard", content="打开设备管理器卸载键盘后重启。", section="键盘失灵排查")
OUTLOOK = _chunk("kchunk_outlook", content="电脑端设置 Outlook：点击文件，账户设置。", section="电脑端设置outlook")


def test_shadow_mode_keeps_every_candidate_and_records_what_would_be_dropped() -> None:
    router = _FakeRouter({"kchunk_keyboard": 0.96, "kchunk_outlook": 0.12})
    trace: list[dict[str, Any]] = []

    kept = _filter_chunks_via_laya(
        router,
        "键盘没反应怎么办",
        [KEYBOARD, OUTLOOK],
        trace,
        max_chunks=8,
        shadow=True,
        keep_one_peak=0.5,
    )

    assert [chunk.id for chunk in kept] == ["kchunk_keyboard", "kchunk_outlook"]
    assert trace[-1]["phase"] == "laya_chunk_filter_shadow"
    assert trace[-1]["would_keep"] == 1
    assert trace[-1]["peak_probability"] == 0.96
    assert router.calls[0]["operation"] == "laya.chunk_filter"


def test_adopt_mode_drops_candidates_below_confidence_in_rank_order() -> None:
    router = _FakeRouter(
        {"kchunk_keyboard": 0.96, "kchunk_outlook": 0.12, "kchunk_printer": 0.81}
    )
    trace: list[dict[str, Any]] = []

    kept = _filter_chunks_via_laya(
        router,
        "键盘没反应怎么办",
        [KEYBOARD, OUTLOOK, _chunk("kchunk_printer", content="打印机连不上")],
        trace,
        max_chunks=8,
        shadow=False,
        keep_one_peak=0.5,
    )

    assert [chunk.id for chunk in kept] == ["kchunk_keyboard", "kchunk_printer"]
    assert trace[-1]["phase"] == "laya_chunk_filter"
    assert trace[-1]["dropped_count"] == 1


def test_adopt_mode_keeps_the_peak_candidate_when_all_are_below_threshold() -> None:
    router = _FakeRouter({"kchunk_keyboard": 0.55, "kchunk_outlook": 0.20})
    trace: list[dict[str, Any]] = []

    kept = _filter_chunks_via_laya(
        router,
        "电脑键盘没反应",
        [KEYBOARD, OUTLOOK],
        trace,
        max_chunks=8,
        shadow=False,
        keep_one_peak=0.5,
    )

    assert [chunk.id for chunk in kept] == ["kchunk_keyboard"]
    assert trace[-1]["phase"] == "laya_chunk_filter_fallback_one"


def test_adopt_mode_returns_empty_evidence_when_nothing_is_relevant() -> None:
    """全都不相关时不再回退「全选」，交给联网 / 拒答链路。"""

    router = _FakeRouter({"kchunk_keyboard": 0.18, "kchunk_outlook": 0.09})
    trace: list[dict[str, Any]] = []

    kept = _filter_chunks_via_laya(
        router,
        "食堂几点开饭",
        [KEYBOARD, OUTLOOK],
        trace,
        max_chunks=8,
        shadow=False,
        keep_one_peak=0.5,
    )

    assert kept == []
    assert trace[-1]["phase"] == "laya_chunk_filter_empty"


def test_single_candidate_is_not_scored() -> None:
    router = _FakeRouter({"kchunk_keyboard": 0.01})
    trace: list[dict[str, Any]] = []

    kept = _filter_chunks_via_laya(
        router,
        "键盘没反应",
        [KEYBOARD],
        trace,
        max_chunks=8,
        shadow=False,
        keep_one_peak=0.5,
    )

    assert [chunk.id for chunk in kept] == ["kchunk_keyboard"]
    assert router.calls == []
    assert trace == []


def test_laya_unavailable_keeps_the_lexical_evidence() -> None:
    trace: list[dict[str, Any]] = []
    kept = _filter_chunks_via_laya(
        None,
        "键盘没反应",
        [KEYBOARD, OUTLOOK],
        trace,
        max_chunks=8,
        shadow=False,
        keep_one_peak=0.5,
    )
    assert [chunk.id for chunk in kept] == ["kchunk_keyboard", "kchunk_outlook"]
    assert trace == []

    disabled = _FakeRouter({})
    disabled.enabled = False
    kept_disabled = _filter_chunks_via_laya(
        disabled, "键盘没反应", [KEYBOARD, OUTLOOK], trace, max_chunks=8,
        shadow=False, keep_one_peak=0.5,
    )
    assert [chunk.id for chunk in kept_disabled] == ["kchunk_keyboard", "kchunk_outlook"]


def test_failed_scoring_keeps_the_lexical_evidence_with_a_trace() -> None:
    """Laya 报错 / 超时 / 熔断（没有分数）绝不改变证据。"""

    router = _FakeRouter({})
    trace: list[dict[str, Any]] = []

    kept = _filter_chunks_via_laya(
        router,
        "键盘没反应",
        [KEYBOARD, OUTLOOK],
        trace,
        max_chunks=8,
        shadow=False,
        keep_one_peak=0.5,
    )

    assert [chunk.id for chunk in kept] == ["kchunk_keyboard", "kchunk_outlook"]
    assert trace[-1]["phase"] == "laya_chunk_filter_skipped"


def test_candidate_label_carries_section_summary_and_content_and_is_bounded() -> None:
    """Laya 只看到 400 字标签：章节 + 摘要 + 正文开头要都在里面。"""

    chunk = _chunk(
        "kchunk_long",
        content="正文开头。" * 300,
        summary="一句话摘要",
        section="键盘失灵排查",
    )

    label = _laya_chunk_label(chunk)

    assert label.startswith("键盘失灵排查")
    assert "一句话摘要" in label
    assert "正文开头。" in label
    assert len(label) == LAYA_CHUNK_FILTER_LABEL_CHARS

def test_shipped_defaults_are_shadow_first() -> None:
    """默认必须「先影子」：没有任何线上数据前不能改变检索行为。"""

    from app.config import Settings

    fields = Settings.model_fields

    assert fields["knowledge_laya_chunk_filter_enabled"].default is True
    assert fields["knowledge_laya_chunk_filter_shadow"].default is True
    assert fields["knowledge_laya_chunk_filter_keep_one_peak"].default == 0.5
