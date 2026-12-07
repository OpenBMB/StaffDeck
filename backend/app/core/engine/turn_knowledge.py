"""Turn 知识工作流：仅知识库直答、知识作答、结果综合（批次 4.3 自 turn.py 类体搬出，mixin 化，零行为改动）。"""

from __future__ import annotations

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Iterator
from copy import deepcopy
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.aigw_cache import get_json, set_json
from app.config import get_settings
from app.core.base.cancellation import is_chat_turn_cancelled
from app.core.capability.discovery import project_capability_manifest
from app.core.capability.manifest import CapabilityManifestBuilder
from app.core.base.conversation_projection import ConversationProjection
from app.core.engine.step_loop import (
    MODEL_UNAVAILABLE_FAILURE_CODE,
    HarnessExecutionCancelled,
    HarnessExecutionFenced,
    HarnessTaskAgent,
    _trace_capability_result,
)
from app.core.engine.attachments import (
    materialize_task_attachments,
    validated_task_image_payloads,
)
from app.core.engine.invoke import HarnessCapabilityInvoker
from app.core.knowledge_flow.prefetch import is_smalltalk
from app.knowledge.service import has_substantive_query
from app.core.capability.deliverables import list_published_deliverables
from app.core.engine.session import (
    HarnessSessionLeaseLost,
    HarnessSessionLeaseStore,
    HarnessSessionLeaseToken,
)
from app.core.engine.session import (
    acquire_harness_session,
    release_harness_session,
)
from app.core.engine.session import HarnessTurnStore
from app.core.plan.slash import (
    SlashCommandError,
    SlashCommandSelection,
    build_slash_turn_plan,
    force_capability_for_requirement,
    parse_slash_command,
    resolve_capability,
    slash_command_message,
)
from app.core.sop.slots.form import build_slot_form
from app.core.sop.slots.hydration import SlotHydrationPolicy
from app.core.engine.frames import (
    TaskFrameClaimConflict,
    TaskFrameStore,
    planned_frame_from_record,
)
from app.core.base.request_compiler import (
    TaskExecutionResult,
    TaskRequestCompiler,
)
from app.core.plan.planner import TurnPlanner, turn_plan_router_decision
from app.core.plan.planner_fastpath import FAST_PATH_HANDOFF_KEYWORDS
from app.core.base.ui_flags import knowledge_citations_hidden
from app.db.models import (
    ChatSession,
    HarnessRunRecord,
    HarnessTaskFrameRecord,
    HarnessTurnRecord,
    Message,
    Skill,
    utc_now,
)
from app.knowledge.citations import (
    citation_identity,
    compact_knowledge_citation_labels,
    renumber_citations,
    strip_citation_markers,
)
from app.knowledge.image_refs import (
    REF_PATTERN,
    ImageRefExpander,
    build_image_appendix,
    collect_legend,
    expand_image_refs,
    strip_image_refs,
)
from app.llm.stage_protocol import stage_payload, unified_system_prompt
from app.memory.service import memory_read
from app.session.helpers import public_session
from app.session.session_schema import (
    ChatTurnRequest,
    ChatTurnResponse,
    StepAgentResult,
    TurnPlan,
)
from app.skills.nesting import discoverable_sops, expand_visible_sops

from app.core.engine.turn_support import (

    _aggregate_artifacts,
    _append_session_handoff_artifact,
    _build_knowledge_laya_router,
    _build_laya_router,
    _combine_results,
    _defer_failed_step_after_completed_checkpoint,
    _dependency_order,
    _enforce_required_slots,
    _globalize_citations,
    _inject_handoff_context,
    _is_recoverable_action_protocol_failure,
    _load_edge_condition_specs,
    _merge_discovered_artifacts,
    _prior_result,
    _response_task_payload,
    _restore_session_state,
    _session_state,
    _single_task_reply,
    _skill_step_timeout_seconds,
    _sibling_task_intents,
    _source_user_message,
    _step_result,
    _with_recoverable_first_session,
    get_or_create_harness_session,
)

from app.core.engine.turn_context import (
    INTENT_CACHE_TTL_SECONDS,
    KNOWLEDGE_ANSWER_OPERATION,
    _KNOWLEDGE_WORKFLOW_BLOCKING_KINDS,
    _TRACE_STREAM_STATUS,
    _apply_forced_sop_snapshot,
    _capability_summary_text,
    _direct_reply_answer,
    _direct_reply_answer_stream,
    _intent_cache_key,
    _is_knowledge_workflow_frame,
    _session_title_from_plan,
    _stream_status_for_trace,
    _turn_planner_message,
    _turn_skill_projection,
    _turn_slash_selection,
)


logger = logging.getLogger(__name__)

# ---- 互联网检索判定（「何时该检索 / 何时本地知识库够用」）----
# 用户明确要求：开关打开后不能无脑联网，也不能无脑用本地库。
# 这里的判定是**确定性规则**而不是再调一次 LLM —— 本会话刚修完
# 「知识库问答多烧 3 次 LLM」的问题，绝不能为省一次检索又加一次调用。

#: 本地证据「够用」的最小命中条数。1 条孤证撑不起回答（可能是恰好沾边）。
_KNOWLEDGE_SUFFICIENT_MIN_CHUNKS = 2
#: 本地证据「够用」的正文总量下限。低于它说明命中的是标题/目录片段，
#: 正文不完整，需要联网补充。
_KNOWLEDGE_SUFFICIENT_MIN_CONTENT_CHARS = 300
#: 时效性信号词：命中即认为本地知识库**必然**过期（库是静态快照），
#: 即使有命中也要联网核对。宁可多搜一次，不可拿旧数据冒充现状。
_FRESHNESS_MARKERS = (
    "最新",
    "今天",
    "昨天",
    "本周",
    "上周",
    "这个月",
    "最近",
    "现在",
    "目前",
    "今年",
    "去年",
    "实时",
    "当前版本",
    "新版",
    "价格",
    "报价",
    "汇率",
    "股价",
    "天气",
    "新闻",
    "发布了",
)


def _knowledge_evidence_sufficient(search_result: dict[str, Any]) -> bool:
    """本地知识库召回是否足以支撑回答（不调 LLM 的确定性判定）。"""

    data = search_result.get("data")
    if not isinstance(data, dict):
        return False
    chunks = data.get("chunks")
    if not isinstance(chunks, list):
        chunks = data.get("evidence_pack")
    if not isinstance(chunks, list):
        return False
    if len(chunks) < _KNOWLEDGE_SUFFICIENT_MIN_CHUNKS:
        return False
    content_chars = sum(
        len(str(item.get("content") or "")) for item in chunks if isinstance(item, dict)
    )
    return content_chars >= _KNOWLEDGE_SUFFICIENT_MIN_CONTENT_CHARS


def _query_needs_fresh_data(message: str) -> bool:
    """query 是否带时效性信号 —— 本地知识库对这类问题天然过期。"""

    text = message or ""
    return any(marker in text for marker in _FRESHNESS_MARKERS)


#: 「模型一张图都没引用」时自动补在文末的配图数量。
#: 2026-11-16 从 2 提到 8：图例的 caption 对截图型手册全是「原文档配图」，
#: 模型无法判断哪张图对应哪步内容，按规则 30 一张都不敢引 → 兜底是用户
#: 看到图的唯一途径。legend 本身就来自本轮检索证据（build_image_refs
#: 按 MAX_IMAGE_REFS=8 封顶），都是与提问相关的图，不是全库倾泻。
KNOWLEDGE_IMAGE_APPENDIX_LIMIT = 8

#: 这些回答说明「没找到依据」，这时补图等于给空答案配图，更容易误导。
_REFUSAL_MARKERS = (
    "没有找到",
    "未找到",
    "没有相关信息",
    "资料中没有",
    "知识库中没有",
    "无法回答",
    "没有提到",
)

#: 这些回答只是在**反问澄清**，还没进入正题。
#:
#: 2026-11-20 用户报：发了「1」，员工很合理地回「我不太确定你指的是哪方面，
#: 方便说明吗？例如 A/B/C」，接着却甩了一整篇文档的截图。原因是原先只挡了
#: `_is_refusal`（明确说没找到），而反问澄清不在其中——于是「图在证据包里、
#: 模型没用」的兜底把当轮召回的所有图都补了上去。
#:
#: 判断标准很直接：答案没有回答任何问题、只是要求补充信息，这时配图没有
#: 任何可以对应的正文，纯属噪声。
_CLARIFY_MARKERS = (
    "不太确定",
    "不确定你",
    "方便说明",
    "能否说明",
    "可以说明",
    "能说下",
    "可以说下",
    "请补充",
    "麻烦补充",
    "具体指",
    "具体是",
    "哪一方面",
    "哪个方面",
    "哪类",
    "哪个",
    "哪种",
    "你指的是",
    "你是指",
    "想了解哪",
    "想咨询哪",
    "想问哪",
)


def _is_refusal(text: str) -> bool:
    return any(marker in (text or "") for marker in _REFUSAL_MARKERS)


def _is_clarification(text: str) -> bool:
    """这段回复是不是「反问澄清」而不是答案。

    澄清轮的典型形态：先承认没听懂，再列出几个方向让用户选。它一定包含
    疑问语气 + 澄清词。只看澄清词会误伤「这个功能不确定的话可以看第 3 节」
    这类正常答案，所以还要求整段里有问号或"例如/比如"这类引导列举的信号。
    """
    body = text or ""
    if not body or not any(marker in body for marker in _CLARIFY_MARKERS):
        return False
    # 有澄清词但整段没有任何"在问你"的痕迹 → 更可能是顺带提及，不算澄清轮。
    # 中文反问未必带问号（「可以说下吗」「麻烦补一句」），所以语气词也算。
    question_signals = ("？", "?", "吗", "呢", "例如", "比如")
    return any(signal in body for signal in question_signals)


def _append_images_allowed(text: str) -> bool:
    """兜底补图的总闸：既不是「没找到」，也不是「在反问」。"""
    return not _is_refusal(text) and not _is_clarification(text)


def _answer_grounding(
    text: str,
    citations: list[dict[str, Any]] | None,
) -> tuple[set[str], set[str], set[str]] | None:
    """答案正文**真正引用了**哪些 chunk / 文档 / 概念。

    兜底补图只能补「答案依据的那几段」的图。检索按召回率取 chunk，同一轮里
    混进多少无关文档是常态（问键盘排障，同一知识库里只要有一本 Outlook 手册
    就会被召回），所以「这轮检索到了什么」不能当「答案用了什么」。

    判据只有一条硬信号：正文里的 ``[n]`` 编号。模型引了哪条证据，就说明那段
    内容参与了作答；没被引用的来源一律不出图。

    为什么不再用 ``relevance_score`` 兜底（2026-12-07 移除）：那是**检索的召回
    分**，不是「答案用了谁」。它按词面重合累计，长文档、重复词多的文档天然
    占优——实测「电脑键盘没反应怎么办」这种问法下，Outlook 手册（含「键盘
    快捷键」小节）的词面分可以反超真正的键盘排障文档（3.12 vs 3.0），于是
    allow-list 指向 Outlook，文末就补上「文件」功能区截图；两篇同分时还会
    一起放行。词面分高低与模型实际用了哪段没有任何对应关系。

    返回 ``None`` 表示「答案没有引用任何来源」——这时**不补图**：没有引用就
    没有证据说这些图和答案有关，宁可少一张图，也不要给用户一张错图。
    """

    cited_labels = {int(match) for match in re.findall(r"\[(\d{1,3})\]", text or "")}
    if not cited_labels or not citations:
        return None
    chunks: set[str] = set()
    documents: set[str] = set()
    concepts: set[str] = set()
    for index, item in enumerate(citations, start=1):
        if not isinstance(item, dict):
            continue
        match = re.fullmatch(r"\[(\d+)\]", str(item.get("label") or "").strip())
        label = int(match.group(1)) if match else index
        if label not in cited_labels:
            continue
        chunk_id = str(item.get("chunk_id") or "").strip()
        if chunk_id:
            chunks.add(chunk_id)
        # 同一「连续章节」的兄弟块也算引用：检索层把 related group 合成一条引用，
        # 图可能落在兄弟块里，按单块过滤会把本该补的图漏掉。
        for related in item.get("related_chunk_ids") or []:
            value = str(related or "").strip()
            if value:
                chunks.add(value)
        document_id = str(item.get("document_id") or "").strip()
        if document_id:
            documents.add(document_id)
        concept_id = str(item.get("concept_id") or "").strip()
        if concept_id:
            concepts.add(concept_id)
    if not (chunks or documents or concepts):
        return None
    return chunks, documents, concepts


def _image_appendix_enabled() -> bool:
    """兜底补图开关。关掉后只保留「模型主动引用」这一条路径。"""

    try:
        return bool(get_settings().knowledge_image_appendix_enabled)
    except Exception:  # pragma: no cover - 配置异常不该影响作答
        return True


class _KnowledgeWorkflowMixin:
    def _answer_direct_reply(
        self,
        message: str,
        persona_prompt: str | None,
        memory_context: list[dict[str, Any]],
        conversation_context: dict[str, Any] | None,
        answer_model: Any,
        *,
        capability_summary: str | None = None,
    ) -> str:
        """direct_reply / capability_intro 直出回复。

        2026-10-19：不再走真流式预览通道（预览会让正文跟随上游分包抖动），
        改为一次性生成，由 `_handle_turn_stream_v2` 的 8 字/45ms 匀速回放下发。
        """

        self._emit_stream_status("preparing", "正在生成回复")
        return _direct_reply_answer(
            message,
            persona_prompt,
            memory_context,
            conversation_context,
            answer_model,
            capability_summary=capability_summary,
        )

    def _run_knowledge_workflow(
        self,
        request: ChatTurnRequest,
        session: ChatSession,
        row: HarnessTaskFrameRecord,
        frame: Any,
        requirement: Any,
        invoker: HarnessCapabilityInvoker,
        model_config: Any,
        memory_context: list[dict[str, object]],
        conversation_context: dict[str, Any] | None,
        trace: Any,
    ) -> TaskExecutionResult | None:
        """仅知识库员工的确定性工作流：寒暄直回 / 代码直调检索 → 一次 LLM 作答。

        不走 Harness 决策循环：检索由代码直接调 knowledge_search（复用
        HarnessCapabilityInvoker 的授权/版本/Laya 路由），随后把证据与 prompt
        拼给 ResponseGenerator 一次生成正文。任何环节异常返回 None，由调用方
        降级回标准 Harness 路径（与 _run_direct_reply_frame 同约定）。
        """

        message = str(requirement.source_user_message or "").strip()
        persona_prompt = self.owner._get_persona_prompt(
            request.tenant_id, session.agent_id
        )
        try:
            # 1) 寒暄/无实质内容：不检索，直接社交回复（0 检索 + 1 次 LLM）
            # 两道判定缺一不可：
            # - ``is_smalltalk`` 是封闭词典（「你好」「谢谢」），精确但漏得多；
            # - ``has_substantive_query`` 是结构化下限（纯数字/纯标点/单字叠字），
            #   接住词典外的「1」「嗯」「ok」。
            # 2026-11-20 用户发「1」，词典没拦住，检索侧又因「无实词」触发
            # ``_weak_fallback_chunks`` 兜底，把各桶代表块塞成证据，于是回了整篇
            # 「修改邮箱密码」——答非所问比答错更糟。这里在检索之前就拦掉。
            if is_smalltalk(message) or not has_substantive_query(message):
                # 打一条 WARNING 级日志：这个分支是「用户没在提问」的唯一出口，
                # 线上排查「又去检索了」时，先看这里有没有出现、query 是什么。
                # trace 事件只在会话记录里可见，日志才能直接 grep 到进程输出
                # （2026-11-20 排查「1 仍走 knowledge_search」时吃过没日志的亏）。
                logger.info(
                    "知识工作流：跳过检索 message=%r reason=%s",
                    message[:60],
                    "smalltalk" if is_smalltalk(message) else "no_substance",
                )
                reply = self._answer_direct_reply(
                    message,
                    persona_prompt,
                    memory_context,
                    conversation_context,
                    model_config,
                )
                trace(
                    "knowledge_workflow_smalltalk",
                    {
                        "query": message,
                        "reason": (
                            "smalltalk" if is_smalltalk(message) else "no_substance"
                        ),
                    },
                )
                return TaskExecutionResult(
                    task_frame_id=row.task_id,
                    status="completed",
                    reply_fragment=reply,
                    task_summary="知识库工作流：寒暄直回。",
                    action_count=1,
                )

            # 2) 代码直调检索（不走 LLM 决策轮）
            # ``inline_result=True``：这条路径的 data 只在进程内用（拼回答上下文与
            # 引用卡片），不进模型 transcript。不传的话，命中条数多到精简载荷超出
            # 内联预算时，data 会被换成 ``kind=sandbox_json_file`` 指针，下面的
            # 「data 是不是 dict」判定立刻失败 → return None → 降级回 Harness 决策
            # 循环。实测「打印机怎么用」7 条命中即触发：25170 > 24000 预算。
            search_result = invoker.invoke(
                "knowledge_search",
                {"query": message[:200], "max_chunks": 8},
                inline_result=True,
            )
            if not isinstance(search_result, dict) or search_result.get("success") is not True:
                trace(
                    "knowledge_workflow_search_failed",
                    {
                        "query": message,
                        "error": (search_result or {}).get("error")
                        if isinstance(search_result, dict)
                        else None,
                    },
                )
                return None
            data = search_result.get("data")
            # data 被大 payload 机制换成沙箱文件指针时拿不到证据 → 降级标准路径
            if not isinstance(data, dict) or not (
                isinstance(data.get("chunks"), list)
                or isinstance(data.get("evidence_pack"), list)
            ):
                trace("knowledge_workflow_payload_unusable", {"query": message})
                return None
            citations = list(search_result.get("citations") or [])
            # 与 Harness 路径同口径的观测事件：诊断脚本/会话耗时投影靠
            # harness_tool_completed.result.route_phases 扫描路由命中。
            trace(
                "harness_tool_completed",
                {
                    "iteration": 1,
                    "tool_name": "knowledge_search",
                    "success": True,
                    "error": None,
                    "result": _trace_capability_result("knowledge_search", search_result),
                    "query": message[:120],
                    "workflow": "knowledge_direct",
                },
            )

            # 3) 互联网检索判定：本地够用就不联网，不够用才补一次。
            #    前提是 web_search 在冻结清单里（员工开关打开时 manifest 才有）。
            #    判定顺序刻意是「先本地后联网」：
            #    - 本地证据够 → 0 次联网请求，回答全部有企业内引用（现状不变）；
            #    - 本地不足 → 补一次 web_search，与知识库证据合并后一次作答
            #      （仍然只有 1 次 LLM 调用）；
            #    - query 带时效性信号（最新/价格/天气…）→ 本地库是静态快照
            #      必然过期，即使有命中也联网核对。
            web_payload: dict[str, Any] | None = None
            web_capable = "web_search" in getattr(
                invoker, "available_capability_names", set()
            )
            if web_capable:
                local_ok = _knowledge_evidence_sufficient(search_result)
                stale_query = _query_needs_fresh_data(message)
                if not local_ok or stale_query:
                    try:
                        web_result = invoker.invoke(
                            "web_search",
                            {"query": message[:200]},
                            inline_result=True,
                        )
                        if (
                            isinstance(web_result, dict)
                            and web_result.get("success") is True
                        ):
                            web_payload = web_result.get("data")
                            # 网页来源必须并入引用表：这条路径不走 step_loop，
                            # citations 只从 knowledge_search 结果取，网页证据
                            # 的 citations 若不在这里补上，回答正文里的 [n] 编号
                            # 就只有知识库卡片、网页来源在界面上完全不可见
                            # （用户实测：检索成功 8 条，页面上一张网页卡片都没有）。
                            citations.extend(web_result.get("citations") or [])
                            trace(
                                "knowledge_workflow_web_search",
                                {
                                    "query": message,
                                    "trigger": (
                                        "freshness_query" if stale_query else "local_insufficient"
                                    ),
                                    "result_count": web_result.get("result_count"),
                                    "sufficient": (web_payload or {}).get("sufficient"),
                                },
                            )
                        else:
                            # 联网失败不阻塞回答：本地证据照常用，作答里自然少一个来源。
                            trace(
                                "knowledge_workflow_web_search_skipped",
                                {
                                    "query": message,
                                    "reason": "web_search_failed",
                                    "error": (web_result or {}).get("error")
                                    if isinstance(web_result, dict)
                                    else None,
                                },
                            )
                    except Exception as exc:  # noqa: BLE001 - 联网是增益不是依赖
                        trace(
                            "knowledge_workflow_web_search_skipped",
                            {"query": message, "reason": "exception", "error": str(exc)[:200]},
                        )
                else:
                    trace(
                        "knowledge_workflow_web_search_skipped",
                        {"query": message, "reason": "local_sufficient"},
                    )

            # 4) 一次 LLM：证据 + prompt 直接出正文（复用 ResponseGenerator
            #    的 retrieved_knowledge / knowledge_citation_hints 拼装）
            knowledge_payloads: list[dict[str, Any]] = [dict(data)]
            if isinstance(web_payload, dict):
                knowledge_payloads.append(web_payload)
            step_result = StepAgentResult(knowledge_results=knowledge_payloads)
            router_decision = turn_plan_router_decision(
                TurnPlan(
                    decision="answer_only",
                    task_frames=[frame],
                    user_intent=frame.user_intent,
                )
            )
            reply = self._generate_knowledge_workflow_answer(
                message,
                session,
                router_decision,
                step_result,
                model_config,
                persona_prompt,
                memory_context,
                conversation_context,
                # 证据包里的图例：ref → 图题 → URL。模型只复述 ref，
                # URL 由这里落地时拼，避免它抄 66 字符的签名 URL 抄出静默 404。
                image_refs=data.get("image_refs"),
                # 兜底补图要知道「答案真正引用了哪几段」：同轮召回的其他
                # 文档/章节的图不能补，见 _answer_grounding。
                citations=citations,
            )
            trace(
                "knowledge_workflow_completed",
                {
                    "query": message,
                    "chunk_count": search_result.get("chunk_count"),
                    "route_phases": search_result.get("route_phases"),
                    "web_used": isinstance(web_payload, dict),
                    "web_result_count": (
                        web_payload.get("result_count")
                        if isinstance(web_payload, dict)
                        else 0
                    ),
                },
            )
            return TaskExecutionResult(
                task_frame_id=row.task_id,
                status="completed",
                reply_fragment=reply,
                citations=citations,
                evidence_results=[dict(data)],
                task_summary="知识库工作流：代码直调检索后一次作答。",
                action_count=2,
            )
        except Exception as exc:  # noqa: BLE001 - 一律降级标准 Harness
            if self.turn_stream is not None:
                self.turn_stream.reset()
            trace(
                "knowledge_workflow_fallback",
                {"query": message, "reason": str(exc)[:300]},
            )
            return None

    def _generate_knowledge_workflow_answer(
        self,
        message: str,
        session: ChatSession,
        router_decision: Any,
        step_result: StepAgentResult,
        model_config: Any,
        persona_prompt: str | None,
        memory_context: list[dict[str, object]],
        conversation_context: dict[str, Any] | None,
        image_refs: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
    ) -> str:
        """知识工作流的唯一一次作答调用。

        2026-10-19：这条路径用**真流式**（``generate_stream`` + ``sink.delta``）：
        正文跨整个生成过程逐段下发，首字延迟 = TTFT。因为吐字窗口是整轮生成
        （数秒级），不会被传输/渲染层合批成「一下出来」。收尾仍由
        ``_handle_turn_stream_v2`` 的 ``reconcile`` 用最终正文（引用编号可能
        重排）对账。非流式轮次（turn_stream 为 None）回退阻塞 ``generate``。
        """

        arguments = (
            message,
            session,
            None,
            router_decision,
            step_result,
            None,
            model_config,
            persona_prompt,
            memory_context,
            conversation_context,
            None,
        )
        self._emit_stream_status("preparing", "正在整理知识答案")
        stream = self.turn_stream
        legend = [item for item in (image_refs or []) if isinstance(item, dict)]
        # 专用 operation 名（`response.knowledge_answer`）：仅在 output_policy 里对该
        # operation 关掉思考链。通用作答仍走 response.generate(_stream)，不受影响。
        if stream is None:
            reply = self.owner.response_generator.generate(
                *arguments, operation=KNOWLEDGE_ANSWER_OPERATION
            )
            self._record_unanswered_if_refusal(message, session, reply)
            return self._finalize_image_reply(
                reply, legend, citations=citations
            )
        # 真流式：逐 token 下发；中途失败会把已下发内容作废并抛给调用方降级
        # （见 _run_knowledge_workflow 的 except）。
        #
        # `{{img:N}}` 会被分片切成 `{{` + `img:1}}`，所以用带跨片状态的扩展器：
        # 下发的就已是最终 markdown，用户不会看到原始标记一闪而过。不用状态机的话
        # 就只能等 reconcile 收尾时整段替换，中间那段闪烁是必然的。
        expander = ImageRefExpander(legend)
        raw_parts: list[str] = []
        emitted: list[str] = []
        for chunk in self.owner.response_generator.generate_stream(
            *arguments, operation=KNOWLEDGE_ANSWER_OPERATION
        ):
            raw_parts.append(chunk)
            piece = expander.feed(chunk)
            if piece:
                emitted.append(piece)
                self._emit_stream_delta(piece)
        tail = expander.flush()
        if tail:
            emitted.append(tail)
            self._emit_stream_delta(tail)
        self._record_unanswered_if_refusal(message, session, "".join(raw_parts).strip())
        return self._finalize_image_reply(
            "".join(raw_parts).strip(),
            legend,
            "".join(emitted).strip(),
            citations=citations,
        )

    def _record_unanswered_if_refusal(
        self,
        message: str,
        session: ChatSession,
        reply: str,
    ) -> None:
        """反馈自进化收集：知识直答以拒答话术收场时，把 query 记入待沉淀池。

        只收集「确实没答上」的：检索不足但模型硬答、或命中知识的不算。
        转人工类问题不收集——那类有人工兜底，走 handoff 复盘，进池会双计。
        收集失败静默（不影响回答）。
        """

        try:
            if self.db is None:
                return
            text = str(reply or "")
            if not text or not _is_refusal(text):
                return
            lowered = text.lower()
            if any(kw in lowered for kw in FAST_PATH_HANDOFF_KEYWORDS):
                return
            from app.faq.service import record_unanswered

            record_unanswered(
                self.db,
                getattr(session, "tenant_id", None) or "",
                getattr(session, "agent_id", None) or "",
                str(message or ""),
                session_id=getattr(session, "id", None),
                message_id=self.user_message_id,
            )
        except Exception:  # noqa: BLE001 - 收集失败不影响回答
            try:
                self.db.rollback()
            except Exception:  # noqa: BLE001 - db 不可用时静默
                pass

    def _finalize_image_reply(
        self,
        raw: str,
        legend: list[dict[str, Any]],
        streamed: str | None = None,
        *,
        citations: list[dict[str, Any]] | None = None,
    ) -> str:
        """把正文里的 ``{{img:N}}`` 落地成 markdown 图片。

        流式路径已经边下发边替换（``streamed`` 即下发过的内容），这里只剩两件事：
        非流式路径整段替换、以及「模型一张图都没引用」时的兜底追加。

        兜底补图**只补答案引用过的来源**（见 ``_answer_grounding``）：
        - 正文一条引用都没有 → 不补。没有引用就没有证据说明这些图与答案有关，
          这一轮检索到的内容只是候选，不是依据。
        - 有引用 → 只补被引用的 chunk（同章节兄弟块算），图例里没有命中层身份
          的条目一律不补。
        拒答（没找到依据）与反问澄清同样不补，见 ``_append_images_allowed``。
        """

        text = streamed if streamed is not None else expand_image_refs(raw, legend)
        if not legend or REF_PATTERN.search(raw or ""):
            return text
        if not _image_appendix_enabled() or not _append_images_allowed(text):
            return text
        grounding = _answer_grounding(text, citations)
        if grounding is None:
            # 有图可补但正文一条引用都没有：说明这轮证据没被用上。
            # 打一条日志，线上排查「图没了 / 图错了」时先看这里。
            logger.info(
                "知识工作流：兜底补图跳过（正文无引用） legend=%d", len(legend)
            )
            return text
        chunk_ids, document_ids, concept_ids = grounding
        appendix = build_image_appendix(
            legend,
            KNOWLEDGE_IMAGE_APPENDIX_LIMIT,
            document_ids=document_ids,
            chunk_ids=chunk_ids,
            concept_ids=concept_ids,
        )
        if not appendix:
            logger.info(
                "知识工作流：兜底补图跳过（引用的来源里没有图） chunks=%d docs=%d concepts=%d legend=%d",
                len(chunk_ids),
                len(document_ids),
                len(concept_ids),
                len(legend),
            )
            return text
        return f"{text}\n\n---\n\n{appendix}"

    def _synthesize_reply(
        self,
        request: ChatTurnRequest,
        execution_request: ChatTurnRequest,
        session: ChatSession,
        response_skill: Skill | None,
        router_decision: Any,
        last_step_result: StepAgentResult,
        model_config: Any,
        memory_context: list[dict[str, object]],
        conversation_context: dict[str, Any] | None,
        execution_payloads: list[dict[str, object]],
    ) -> str:
        """本轮最终回复的综合生成。

        2026-10-19：不再走真流式预览通道，统一一次性生成，正文由
        ``_handle_turn_stream_v2`` 的 8 字/45ms 匀速回放下发。
        """

        arguments = (
            execution_request.message,
            session,
            response_skill,
            router_decision,
            last_step_result,
            None,
            model_config,
            self.owner._get_persona_prompt(request.tenant_id, session.agent_id),
            memory_context,
            conversation_context,
            execution_payloads,
        )
        # 2026-10-19：不再走真流式预览通道（预览会让正文跟随上游分包抖动），
        # 改为一次性生成，正文由 _handle_turn_stream_v2 的 8 字/45ms 匀速回放。
        self._emit_stream_status("preparing", "正在生成回复")
        reply = self.owner.response_generator.generate(*arguments)
        # Harness 路径也可能吃到带图的证据（knowledge_search 作为工具被调用）。
        # 图例从工具结果里取；取不到就把标记清掉——宁可少一张图，也不能把
        # `{{img:1}}` 这种内部标记漏给用户。
        legend = collect_legend(*execution_payloads)
        if legend:
            return expand_image_refs(reply, legend)
        return strip_image_refs(reply)

