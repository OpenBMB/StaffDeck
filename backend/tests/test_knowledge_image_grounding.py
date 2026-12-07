"""兜底补图必须落在「答案引用了的来源」上（2026-12-07）。

用户报（截图）：问键盘失灵，正文答得完全对（设备管理器 / 筛选键 / 外接 USB），
文末「原文档配图」却是一张 Outlook「文件」功能区的截图 —— 那是同一轮检索为了
召回率捞回来的另一篇文档的图。

复盘出四个叠加缺陷，本文件逐条钉住：

1. ``_top_relevance_documents`` 拿检索的**词面召回分**当「答案用了哪篇」的判据。
   分数按词面重合累计，长文档天然占优：实测「电脑键盘没反应怎么办」下
   Outlook 手册 3.12 > 键盘排障文档 3.0；两篇同分时还会一起放行。
2. 解析不到引用时 allow-list 返回 None，``build_image_appendix`` 直接不过滤。
3. 文档级过滤挡不住「同一篇手册里别的章节」的截图，附录只按图例顺序取前 N 张。
4. 未进证据包的 chunk 也把正文里的图补进图例（每块最多 3 张），既占编号额度，
   又给兜底补图一批没有上下文的候选。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.engine.turn_knowledge import _KnowledgeWorkflowMixin, _answer_grounding

# ---- 线上那一轮的形状：两篇文档，一篇答了问题，一篇只是被召回 ----


KEYBOARD_DOC = "kdoc_keyboard"
OUTLOOK_DOC = "kdoc_outlook"


def _legend() -> list[dict[str, Any]]:
    return [
        {
            "ref": "{{img:1}}",
            "caption": "原文档配图",
            "url": "/api/outlook-file-menu.png",
            "source": "电脑端设置 Outlook",
            "chunk_id": "kchunk_outlook_menu",
            "document_id": OUTLOOK_DOC,
        },
        {
            "ref": "{{img:2}}",
            "caption": "设备管理器",
            "url": "/api/device-manager.png",
            "source": "键盘失灵排查",
            "chunk_id": "kchunk_keyboard_steps",
            "document_id": KEYBOARD_DOC,
        },
    ]


def _citations() -> list[dict[str, Any]]:
    # 两条来源都在 citations 里：模型「可以引」，但答案只引了其中一条。
    return [
        {
            "label": "[1]",
            "document_id": KEYBOARD_DOC,
            "chunk_id": "kchunk_keyboard_steps",
        },
        {
            "label": "[2]",
            "document_id": OUTLOOK_DOC,
            "chunk_id": "kchunk_outlook_menu",
        },
    ]


def _finalize(raw: str, legend: list[dict[str, Any]], citations: list[dict[str, Any]]) -> str:
    return _KnowledgeWorkflowMixin._finalize_image_reply(
        None,  # 不碰实例状态：这条路径只用模块级函数
        raw,
        legend,
        citations=citations,
    )


def test_uncited_answer_appends_no_images_at_all() -> None:
    """正文没有任何 [n] → 不补图（截图里正是这一轮）。"""

    reply = "1. 打开设备管理器，卸载键盘后重启。\n2. 检查筛选键。"
    assert "原文档配图" not in _finalize(reply, _legend(), _citations())


def test_only_the_cited_chunk_contributes_images() -> None:
    """引用了 [1]（键盘排障）→ 只出这一段的图，Outlook 的图不许出现。"""

    reply = "1. 打开设备管理器，卸载键盘后重启[1]。\n2. 检查筛选键。"
    finalized = _finalize(reply, _legend(), _citations())

    assert "/api/device-manager.png" in finalized
    assert "outlook-file-menu.png" not in finalized


def test_citing_the_outlook_document_keeps_its_own_images() -> None:
    """引用了 [2] 才轮到 Outlook 的图 —— 过滤不是「一律不给图」。"""

    reply = "点击左上角「文件」→「账户设置」完成配置[2]。"
    finalized = _finalize(reply, _legend(), _citations())

    assert "/api/outlook-file-menu.png" in finalized
    assert "/api/device-manager.png" not in finalized


def test_streaming_path_applies_the_same_grounding() -> None:
    """真流式路径（streamed 已是下发过的正文）走同一套判据。"""

    final = _KnowledgeWorkflowMixin._finalize_image_reply(
        None,
        "答案正文[1]",
        _legend(),
        "答案正文[1]",
        citations=_citations(),
    )
    streamed_uncited = _KnowledgeWorkflowMixin._finalize_image_reply(
        None, "答案正文", _legend(), "答案正文", citations=_citations()
    )

    assert "/api/device-manager.png" in final
    assert "原文档配图" not in streamed_uncited


def test_unrelated_document_never_enters_the_legend_filter() -> None:
    """即使检索把 Outlook 排在证据第一位（图例编号更小），也不影响选择。"""

    legend = list(reversed(_legend()))
    reply = "按步骤打开设备管理器并卸载设备[1]。"

    finalized = _finalize(reply, legend, _citations())

    assert "/api/device-manager.png" in finalized
    assert "outlook-file-menu.png" not in finalized


def test_lexical_score_no_longer_decides_which_document_the_answer_used() -> None:
    """回归：词面分更高的文档不再被当成「答案依据」。

    旧实现（_top_relevance_documents）在这一组输入上会选中 Outlook 文档：它的
    词面分更高（长文档 + 「电脑」「键盘」重复命中加成），于是补出「文件」菜单
    截图。现在没有引用就没有依据，一张都不补。
    """

    citations = _citations()
    assert _answer_grounding("按以下步骤修复", citations) is None

    # 引用存在时只认被引用的那段，与分数无关
    chunks, documents, _ = _answer_grounding("按以下步骤修复[1]", citations)
    assert chunks == {"kchunk_keyboard_steps"}
    assert documents == {KEYBOARD_DOC}


@pytest.mark.parametrize(
    "reply",
    [
        "没有找到相关说明，建议联系 IT 报修。",  # 拒答不补
        "你指的是键盘故障还是 Outlook 配置问题呢？",  # 反问澄清不补
    ],
)
def test_existing_gates_still_win(reply: str) -> None:
    assert "原文档配图" not in _finalize(reply, _legend(), _citations())


def test_appendix_is_not_added_when_legend_has_no_grounded_image() -> None:
    """引用的段落里没有图 → 不拿别的段落的图凑数。"""

    reply = "按以下步骤修复[1]"
    legend = [
        {
            "ref": "{{img:1}}",
            "caption": "原文档配图",
            "url": "/api/outlook-file-menu.png",
            "chunk_id": "kchunk_outlook_menu",
            "document_id": OUTLOOK_DOC,
        }
    ]

    assert "原文档配图" not in _finalize(reply, legend, _citations())


# ---- 图例纯净度：未进证据包的 chunk 不再注入图片引用 ----------------------


def test_chunk_index_entries_do_not_smuggle_image_refs() -> None:
    """``evidence_pack`` 非空时 chunk 只是定位索引，不该带图。

    旧实现把被裁掉的正文里的图补回 chunk content（每块最多 3 张），于是每个
    「没进证据包」的块都往模型上下文和图例里塞了没有上下文的图片引用。
    """

    from app.knowledge.search_payload import compact_knowledge_search_payload

    payload = {
        "chunks": [
            {
                "id": "kchunk_ranked_only",
                "document_id": OUTLOOK_DOC,
                "content": "Outlook 设置步骤。\n![文件菜单](kasset://kasset_menu)",
            }
        ],
        "evidence_pack": [
            {
                "chunk_id": "kchunk_keyboard_steps",
                "document_id": KEYBOARD_DOC,
                "content": "打开设备管理器[1]。\n![设备管理器](kasset://kasset_devmgr)",
            }
        ],
    }

    compacted = compact_knowledge_search_payload(payload, max_chars=24_000)

    chunk_entry = compacted["chunks"][0]
    assert "content" not in chunk_entry
    # 图例只留证据里的图：chunk 索引里的「文件菜单」不占编号
    refs = [item["url"] for item in compacted["image_refs"]]
    assert any("kasset_devmgr" in url for url in refs)
    assert all("kasset_menu" not in url for url in refs)