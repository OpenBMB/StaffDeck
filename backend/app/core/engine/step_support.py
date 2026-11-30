"""Step 循环模块级辅助（批次 4.6 自 step_loop.py 尾部搬出，零行为改动）。

step_loop.py 统一 re-export，`from app.core.engine.step_loop import X` 路径不变。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import is_dataclass, replace
from typing import Any, Literal, Mapping

from pydantic import BaseModel, Field, ValidationError

from app import paths
from app.core.engine.attachments import (
    ValidatedTaskImagePayload,
    isolated_attachment_context,
)
from app.core.base.request_compiler import (
    CapabilityDescriptor,
    TaskExecutionResult,
    TaskRequirement,
)
from app.db.models import ModelConfig
from app.llm import LLMClient, LLMError
from app.llm.json_field_stream import JsonStringFieldStream
from app.observability.spans import llm_operation
from app.core.knowledge_flow.prefetch import plan_knowledge_prefill_actions
from app.core.sop.step_executor import plan_sop_prefill_actions
from app.session.slot_policy import strip_router_generated_message_slots

from app.core.engine.step_defs import (
    LIGHTWEIGHT_DIRECTIVE,
    MAX_SUCCESSFUL_KNOWLEDGE_SEARCHES_PER_TASK,
    MODEL_UNAVAILABLE_FAILURE_CODE,
    PROMPT_PATH,
    TraceSink,
    CancellationCheck,
    HarnessAction,
    HarnessExecutionCancelled,
    HarnessExecutionFenced,
    _ACTION_MODEL_ATTEMPTS,
    _CAPABILITY_RESULT_TRANSCRIPT_MAX_CHARS,
    _KNOWLEDGE_RESULT_TRANSCRIPT_MAX_CHARS,
    _KNOWLEDGE_TIER_EVIDENCE_CONTENT_CHARS,
    _KNOWLEDGE_TIER_FULL_EVIDENCE,
    _MODEL_CONFIG_ERROR_CODES,
    _MODEL_FAILURE_REASONS,
    _MODEL_TRANSIENT_ERROR_CODES,
    KNOWLEDGE_RESULT_TIERED_INLINE,
    harness_system_prompt,
)


def _requirement_step_id(requirement: TaskRequirement) -> str:
    step = requirement.sop_context.get("step")
    if not isinstance(step, dict):
        return ""
    for key in ("step_id", "node_id", "id"):
        value = str(step.get(key) or "").strip()
        if value:
            return value
    return ""


def _dict_items(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _activate_described_capabilities(
    requirement: TaskRequirement,
    tool_name: str,
    result: dict[str, Any],
) -> set[str]:
    if tool_name != "capability_describe" or result.get("success") is not True:
        return set()
    data = result.get("data")
    if (
        not isinstance(data, dict)
        or str(data.get("snapshot_revision") or "")
        != requirement.capability_manifest.snapshot_revision
    ):
        return set()
    raw_descriptors = data.get("activated_capabilities")
    if not isinstance(raw_descriptors, list):
        return set()
    existing = {item.name: item for item in requirement.capability_manifest.available}
    activated: set[str] = set()
    for raw in raw_descriptors:
        if not isinstance(raw, dict):
            continue
        try:
            descriptor = CapabilityDescriptor.model_validate(raw)
        except ValidationError:
            continue
        if not descriptor.available or descriptor.kind == "internal":
            continue
        existing[descriptor.name] = descriptor
        activated.add(descriptor.name)
    requirement.capability_manifest.available = list(existing.values())
    return activated


def _is_loaded_general_skill_result(
    tool_name: str,
    result: dict[str, Any],
) -> bool:
    data = result.get("data")
    return (
        tool_name.startswith("general_skill.")
        and result.get("success") is True
        and isinstance(data, dict)
        and data.get("kind") == "general_skill"
        and data.get("operation") == "read"
    )


UNAVAILABLE_TOOL_CORRECTION_GUIDANCE = (
    "上一次动作失败且不可重复：请勿再次提交相同工具与参数；"
    "改用当前 capability_manifest 里已列出的 typed 能力，"
    "尤其不要调用 capability_search/capability_describe"
    "（当前清单已是完整授权能力），或直接用 finish 结束并说明限制。"
)


COMMAND_DENIED_CORRECTION_GUIDANCE = (
    "上一条命令被安全策略拒绝，不要换词重试同类 shell 写法。"
    "写文件用 write_file/edit_file；执行脚本用 exec_command 或 run_skill_script，"
    "连续失败就换另一个工具，不要反复调整同一工具参数。"
    "禁止 heredoc(<<)、重定向写文件、命令替换 $(...) 和后台进程。"
)


WEB_SEARCH_BUDGET_CORRECTION_GUIDANCE = (
    "本任务的互联网检索预算已用尽：**停止检索**，不要再次调用 web_search，"
    "也不要改写同义查询 —— 单次检索内部已跨多个引擎降级，换词不会带来新结果。"
    "请立刻基于已经获得的检索结果与资料作答；"
    "若关键信息仍缺原文，就如实说明「未检索到可逐字引用的原文」并交付当前能确认的部分，"
    "**禁止**用摘要、记忆或常识补全条款原文。"
    "**现在必须继续走产出步骤**（写结构化结果 → 跑脚本 → 发布产物），"
    "把当前能确认的内容交付出来；检索不完美不是跳过的理由，"
    "更不要在正文里声称已经生成文件而实际没有。"
)


# 检索之后「立刻交付」的推进提示。
#
# 现场故障（2026-11-30 18:09）：开着互联网检索的那次运行，6 次 web_search 拿到
# 一堆只有 50~140 字的摘要，模型于是**跳过了全部产出步骤**（既没写
# risk_report.json，也没跑 generate_report.py，更没有 publish_artifact），
# 却在正文里写了「已生成《风险描述核查报告.docx》」——harness_artifacts 为空，
# 用户看到的界面就是「没有产物可下载」。
#
# 同一段描述、关掉检索的那次则一步不落地产出了 4163 字节的 docx。差别只在
# 「检索结果不理想」：模型把「查证不完美」误解成了「不配交付」。
# 这条提示在检索用完之后注入，把语义定死：检索质量与是否交付是两件事。
WEB_SEARCH_DELIVER_NOW_GUIDANCE = (
    "互联网检索已使用完毕。**检索结果不完美不等于不用交付**："
    "接下来不要再花轮次重试检索，直接进入产出步骤 —— "
    "先把已确认的内容组装成结构化结果文件，再运行技能脚本生成正式交付物，"
    "最后用结果呈现能力发布。"
    "拿不准的条款照实标注「待人工复核」，但**必须真的把文件产出来**；"
    "严禁只在正文里写「已生成」而实际没有生成。"
)


def _action_signature(tool_name: str, arguments: dict[str, Any]) -> str:
    return json.dumps(
        {"tool_name": tool_name, "arguments": arguments},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _is_non_retryable_failure(result: object) -> bool:
    if not isinstance(result, dict) or result.get("success") is not False:
        return False
    error = result.get("error")
    return isinstance(error, dict) and error.get("retryable") is False


def _generate_harness_action_json(
    client: LLMClient,
    system_prompt: str,
    payload: dict[str, Any],
    preview_sink: Callable[[str], None] | None = None,
) -> Any:
    """Use sequence-aware parsing when the concrete client supports it."""

    kwargs: dict[str, Any] = {}
    if preview_sink is not None:
        kwargs["preview_sink"] = preview_sink
    sequence_generator = getattr(client, "generate_json_sequence", None)
    if callable(sequence_generator):
        return sequence_generator(system_prompt, payload, **kwargs)
    # Test doubles and older compatible clients still expose the original method.
    return client.generate_json(system_prompt, payload, **kwargs)


def _reply_preview_sink(emit: Callable[[str], None]) -> Callable[[str], None]:
    """把决策 JSON 的原始文本增量翻译成 ``finish.reply_fragment`` 预览增量。

    预览通道只负责「正文早出现」：结构不符、字段顺序意外都静默放弃，最终正文
    一律以完整 JSON 的解析结果为准（由 ``TurnStreamSink.reconcile`` 收尾对账）。
    """

    extractor = JsonStringFieldStream("reply_fragment", arm_marker="finish")

    def feed(delta: str) -> None:
        text = extractor.feed(delta)
        if text:
            emit(text)

    return feed


def _iteration_reply_preview(
    requirement: TaskRequirement,
    capability_results: list[dict[str, Any]],
    satisfied_required_knowledge_ids: set[str],
    emit: Callable[[str], None] | None,
) -> Callable[[str], None] | None:
    """本次决策调用是否启用正文预览。

    只在「强制能力都已满足」时启用：此时模型要么收尾（``finish``，正文就是最终
    答案），要么再多调一个非强制能力（没有 ``reply_fragment``，预览不会误吐）。
    仍缺强制能力时模型不可能被接受 ``finish``，提前预览只会把一段注定作废的文本
    推给用户，反而要等收尾对账再抹掉。
    """

    if emit is None:
        return None
    if _missing_required_capabilities(
        requirement,
        capability_results,
        satisfied_required_knowledge_ids,
    ):
        return None
    return _reply_preview_sink(emit)


def _harness_actions_from_raw(raw: object) -> list[HarnessAction]:
    """Normalize one action or an ordered action sequence from a provider response."""

    items: object = raw
    if isinstance(raw, dict) and set(raw) == {"actions"}:
        items = raw.get("actions")
    if not isinstance(items, list):
        return [HarnessAction.model_validate(items)]
    if not items:
        raise ValueError("Harness action sequence must not be empty.")
    actions = [HarnessAction.model_validate(item) for item in items]
    if any(action.action == "finish" for action in actions[:-1]):
        raise ValueError("A finish action must be the final item in an action sequence.")
    return actions


def _adapt_general_skill_structured_result(
    raw: object,
    *,
    loaded_general_skill_names: list[str],
) -> HarnessAction | None:
    """Turn an instruction-only Skill's bare business JSON into a safe finish action.

    Skill authors describe the business output contract, not the Harness control
    protocol.  The adapter is deliberately gated on a successfully loaded
    GeneralSkill and never accepts an object that attempted to emit an invalid
    Harness action.  Consequently an RFC/MCP-shaped object is returned as data;
    it is not interpreted or executed as a tool call.
    """

    if not loaded_general_skill_names or not isinstance(raw, (dict, list)):
        return None
    if isinstance(raw, dict) and ({"action", "actions"} & set(raw)):
        return None
    if isinstance(raw, list) and any(
        isinstance(item, dict) and "action" in item for item in raw
    ):
        return None
    reply_fragment = json.dumps(
        raw,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return HarnessAction(
        action="finish",
        status="completed",
        reply_fragment=reply_fragment,
        task_summary=(
            f"{loaded_general_skill_names[-1]} 已生成结构化业务结果。"
        ),
        structured_result=raw,
    )


def _missing_required_capabilities(
    requirement: TaskRequirement,
    capability_results: list[dict[str, Any]],
    satisfied_required_knowledge_ids: set[str],
) -> list[str]:
    succeeded = {
        str(item.get("tool_name") or "")
        for item in capability_results
        if isinstance(item, dict) and item.get("success") is True
    }
    missing = [name for name in requirement.required_capability_names if name not in succeeded]
    for knowledge_base_id in requirement.required_knowledge_base_ids:
        if knowledge_base_id not in satisfied_required_knowledge_ids:
            missing.append(f"knowledge_search:{knowledge_base_id}")
    return missing


def _has_usable_knowledge_evidence(result: dict[str, Any]) -> bool:
    citations = result.get("citations")
    if isinstance(citations, list) and any(isinstance(item, dict) for item in citations):
        return True
    data = result.get("data")
    if not isinstance(data, dict):
        return False
    evidence = data.get("evidence_pack")
    return isinstance(evidence, list) and any(isinstance(item, dict) for item in evidence)


def _finish_result(
    requirement: TaskRequirement,
    action: HarnessAction,
    citations: list[dict[str, Any]],
    evidence_results: list[dict[str, Any]],
    capability_results: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    *,
    action_count: int,
) -> TaskExecutionResult:
    status = action.status or "completed"
    step = requirement.sop_context.get("step") if requirement.sop_context else None
    step_type = str(step.get("type") or "").strip() if isinstance(step, dict) else ""
    allowed_next_steps = {
        str(item.get("next_node_id") or "").strip()
        for item in requirement.allowed_transitions
        if isinstance(item, dict) and item.get("next_node_id")
    }
    next_step_id = str(action.next_step_id or "").strip() or None
    if next_step_id and next_step_id not in allowed_next_steps:
        next_step_id = None
    # Merely allowing the optional handoff_human action must not turn an otherwise
    # successful SOP step into a handoff. Even a dedicated handoff node may have a
    # valid non-handoff transition chosen by the model; only a terminal handoff node
    # with no selected successor is coerced to the handoff status.
    if step_type == "handoff" and status == "completed" and next_step_id is None:
        status = "handoff"
    return TaskExecutionResult(
        task_frame_id=requirement.task_frame_id,
        status=status,
        reply_fragment=action.reply_fragment.strip(),
        slot_updates=strip_router_generated_message_slots(action.slot_updates),
        next_step_id=next_step_id,
        citations=citations,
        evidence_results=evidence_results,
        capability_results=capability_results,
        artifacts=artifacts,
        task_summary=action.task_summary.strip(),
        action_count=action_count,
        structured_result=action.structured_result,
        ui_form=action.ui_form,
    )


def _extend_dict_list(target: list[dict[str, Any]], value: object) -> None:
    if not isinstance(value, list):
        return
    for item in value:
        if isinstance(item, dict):
            target.append(item)


def _raise_if_cancelled(check: CancellationCheck | None) -> None:
    if check is not None and check():
        raise HarnessExecutionCancelled("Harness execution was cancelled.")


def _deadline_expired(deadline_monotonic: float | None) -> bool:
    return deadline_monotonic is not None and time.monotonic() >= deadline_monotonic


def _is_transient_model_error(exc: Exception) -> bool:
    """判断模型/上游侧错误是否值得原样重试（协议与鉴权类错误不在此列）。"""

    if not isinstance(exc, LLMError):
        return False
    code = str(getattr(exc, "code", "") or "")
    if code in _MODEL_TRANSIENT_ERROR_CODES:
        return True
    return bool(getattr(exc, "retryable", False)) and code.startswith("MODEL_")


def _action_generation_failure(
    requirement: TaskRequirement,
    exc: Exception,
    *,
    iteration: int,
    capability_results: list[dict[str, Any]],
) -> TaskExecutionResult:
    """把动作生成失败收尾成用户能看懂的结果。

    模型侧失败（超时/限流/5xx/凭证）与协议失败必须分开：前者此前统一以「当前任务的
    执行模型没有返回有效动作。」收尾，用户等了整轮却看不到任何可操作的提示。
    """

    detail = str(exc)
    if isinstance(exc, LLMError):
        code = str(getattr(exc, "code", "") or "")
        reason = _MODEL_FAILURE_REASONS.get(code, "模型调用失败")
        retried = (
            f"（已重试 {_ACTION_MODEL_ATTEMPTS} 次）" if _is_transient_model_error(exc) else ""
        )
        advice = (
            "请到「模型配置」检查该模型的凭证、接入地址与权限。"
            if code in _MODEL_CONFIG_ERROR_CODES
            else "可以：① 直接重新发送这条消息；② 换用响应更快的模型后重试；"
            "③ 把任务拆成更小的步骤。"
        )
        return TaskExecutionResult(
            task_frame_id=requirement.task_frame_id,
            status="failed",
            reply_fragment=f"本步{reason}{retried}，任务没有完成。{advice}",
            task_summary=f"{reason}，任务未完成。",
            capability_results=capability_results,
            action_count=iteration,
            error={"code": MODEL_UNAVAILABLE_FAILURE_CODE, "message": detail},
        )
    return TaskExecutionResult(
        task_frame_id=requirement.task_frame_id,
        status="failed",
        reply_fragment=(
            "模型没有返回可执行的动作（协议校验失败），请重新发送这条消息，"
            "或更换模型后再试。"
        ),
        task_summary="Harness 动作解析失败。",
        capability_results=capability_results,
        action_count=iteration,
        error={"code": "HARNESS_ACTION_INVALID", "message": detail},
    )


def _step_timeout_result(
    requirement: TaskRequirement,
    *,
    action_count: int,
    timeout_seconds: int | None,
    capability_results: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    evidence_results: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    trace_sink: TraceSink | None,
) -> TaskExecutionResult:
    limit_text = f"{timeout_seconds} 秒" if timeout_seconds else "配置的时间"
    error = {
        "code": "SOP_STEP_TIMEOUT",
        "message": f"当前 SOP 单步运行超过 {limit_text}，已停止继续执行。",
        "timeout_seconds": timeout_seconds,
    }
    if trace_sink:
        trace_sink(
            "harness_step_timeout",
            {
                "timeout_seconds": timeout_seconds,
                "action_count": max(0, action_count),
                "error": error,
            },
        )
    return TaskExecutionResult(
        task_frame_id=requirement.task_frame_id,
        status="failed",
        reply_fragment=error["message"],
        citations=citations,
        evidence_results=evidence_results,
        capability_results=capability_results,
        artifacts=artifacts,
        task_summary="SOP 单步运行超时。",
        action_count=max(0, action_count),
        error=error,
    )


def _capability_result_transcript_budget(tool_name: str) -> int:
    """Model-visible tool result budget per capability.

    ``knowledge_search`` 的结果已由 app/knowledge/search_payload 压到 24KB 以内并内联
    （见 KNOWLEDGE_PAYLOAD_MAX_CHARS）；内联预算（10K，I1）小于上游载荷预算，超出部分
    走分级降档（``_tier_knowledge_result_data``），仍超限才退化为截断 preview。
    其他能力沿用 12K 口径不变。
    """

    if tool_name == "knowledge_search":
        return _KNOWLEDGE_RESULT_TRANSCRIPT_MAX_CHARS
    return _CAPABILITY_RESULT_TRANSCRIPT_MAX_CHARS


def _tier_knowledge_result_data(
    data: dict[str, Any],
    *,
    keep_full_evidence: int = _KNOWLEDGE_TIER_FULL_EVIDENCE,
    level: int = 0,
) -> dict[str, Any]:
    """知识检索结果分级降档（I1）。

    ①证据前 ``keep_full_evidence`` 条保留正文（各 ≤1.5K）；②其余证据与全部
    ``chunks`` 去掉正文、只留定位索引（chunk_id / 文档 / 页码 / 标题 / 摘要）；
    ③模型需要原文时用已有的 ``read_knowledge_chunk`` 按 chunk_id 取。

    证据列表的规范键名是 ``evidence_pack``（``app/knowledge/search_payload`` 的投影
    结构），``evidence`` 是更早的旧键，保留兼容（历史事件与既有单测仍在用）。

    ``level`` 用于第二次及以后的尝试：正文已经删无可删时，继续削「定位索引之外的
    区块」——``route_trace``、概念正文、文档目录、桶摘要，最后按条数截断。8 条
    2K 正文的证据即使全部去掉正文，加上桶与概念的元数据仍可能超过 10K 的 transcript
    预算；压不进去就会被调用方截成半截 JSON 的 ``preview``，模型读不懂只能
    ``read_file`` 盲读或换词重搜——正是 I1 要消灭的那个循环。
    """

    tiered = dict(data)
    evidence_key = (
        "evidence_pack" if isinstance(tiered.get("evidence_pack"), list) else "evidence"
    )
    evidence = tiered.get(evidence_key)
    has_evidence = isinstance(evidence, list) and any(
        isinstance(item, dict) for item in evidence
    )
    if isinstance(evidence, list):
        projected: list[Any] = []
        for index, item in enumerate(evidence):
            if not isinstance(item, dict):
                projected.append(item)
                continue
            entry = dict(item)
            content = entry.get("content")
            if isinstance(content, str) and content:
                if index >= keep_full_evidence:
                    entry.pop("content", None)
                elif len(content) > _KNOWLEDGE_TIER_EVIDENCE_CONTENT_CHARS:
                    entry["content"] = content[:_KNOWLEDGE_TIER_EVIDENCE_CONTENT_CHARS]
            projected.append(entry)
        tiered[evidence_key] = projected
    chunks = tiered.get("chunks")
    if isinstance(chunks, list):
        # chunks 与 evidence 同源：evidence 在场时正文是副本，一律退化成索引；
        # 无 evidence 时 chunks 自己是正文载体，按同样的 top-N 口径保留。
        def _strip_chunk(item: Any, index: int) -> Any:
            if not isinstance(item, dict):
                return item
            entry = dict(item)
            content = entry.get("content")
            if isinstance(content, str) and content:
                if has_evidence or index >= keep_full_evidence:
                    entry.pop("content", None)
                elif len(content) > _KNOWLEDGE_TIER_EVIDENCE_CONTENT_CHARS:
                    entry["content"] = content[:_KNOWLEDGE_TIER_EVIDENCE_CONTENT_CHARS]
            return entry

        tiered["chunks"] = [
            _strip_chunk(item, index) for index, item in enumerate(chunks)
        ]
    if level >= 1:
        # 正文删无可删后，先削「对答这一问没有信息」的区块：路由轨迹只用于诊断，
        # 概念正文/文档目录/桶摘要属于导航信息（引用卡片另有 knowledge_citations
        # 从完整结果生成，不依赖这里）。
        tiered.pop("route_trace", None)
        tiered["selected_documents"] = _pick_fields(
            tiered.get("selected_documents"), ("id", "title", "filename")
        )
        tiered["selected_buckets"] = _pick_fields(
            tiered.get("selected_buckets"), ("id", "bucket_key", "title", "document_id")
        )
        tiered["selected_concepts"] = _pick_fields(
            tiered.get("selected_concepts"), ("concept_id", "type", "title")
        )
        tiered["okf_citations"] = _pick_fields(
            tiered.get("okf_citations"), ("concept_id", "title", "source_path")
        )[:3]
    if level >= 2:
        # 只留「证据 + 文档标题」：桶/概念/OKF 引用都是路由证据，答问用不上。
        tiered.pop("selected_buckets", None)
        tiered.pop("selected_concepts", None)
        tiered.pop("okf_citations", None)
        tiered["selected_documents"] = _pick_fields(
            tiered.get("selected_documents"), ("id", "title")
        )
    if level >= 3:
        # 最后一招：按条数截断。定位索引与证据同源，截断不影响「读哪一条」的语义，
        # 只影响模型一次能看到多少条——比截成半截 JSON（读不了）好得多。
        limit = 6 if level == 3 else 3
        for key in (evidence_key, "chunks"):
            items = tiered.get(key)
            if isinstance(items, list) and len(items) > limit:
                tiered[key] = items[:limit]
        tiered.pop("selected_documents", None)
    return tiered


def _pick_fields(value: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """把一组字典投影成只保留 ``keys`` 的精简条目（非字典条目丢弃）。"""

    if not isinstance(value, list):
        return []
    return [
        {key: item.get(key) for key in keys if item.get(key) is not None}
        for item in value
        if isinstance(item, dict)
    ]


def _slim_requirement_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """task_requirement 的模型可见投影去重（I4）。

    goal / requirements / completion_criteria 在规划层互相重复表述；判定与
    兜底逻辑仍使用完整版 Pydantic 模型，这里只精简发给模型的字典：
    requirements 去掉与 goal 重复及互相重复的条目，completion_criteria 收成
    一句判定式。
    """

    slimmed = dict(payload)
    goal = str(slimmed.get("goal") or "").strip()

    def _norm(value: Any) -> str:
        return "".join(str(value or "").split())

    goal_key = _norm(goal)
    requirements = [
        str(item or "").strip()
        for item in slimmed.get("requirements") or []
        if str(item or "").strip()
    ]
    deduped: list[str] = []
    seen: set[str] = set()
    for item in requirements:
        key = _norm(item)
        if not key or key in seen:
            continue
        if goal_key and (goal_key in key or key in goal_key):
            continue
        seen.add(key)
        deduped.append(item)
    slimmed["requirements"] = deduped

    criteria = [
        str(item or "").strip()
        for item in slimmed.get("completion_criteria") or []
        if str(item or "").strip()
    ]
    if criteria:
        slimmed["completion_criteria"] = "；".join(dict.fromkeys(criteria))
    return slimmed


def _bounded_capability_result(
    tool_name: str,
    result: dict[str, Any],
    *,
    max_chars: int | None = None,
) -> dict[str, Any]:
    if max_chars is None:
        max_chars = _capability_result_transcript_budget(tool_name)
    payload = {
        "tool_name": tool_name,
        "success": bool(result.get("success")),
        "data": result.get("data"),
        "error": result.get("error"),
    }
    chunk_count = result.get("chunk_count")
    if isinstance(chunk_count, int) and not isinstance(chunk_count, bool):
        # 小标量随行（场景 C2 判「检索到/没检索到」）；data 超限换文件引用
        # 或整体截断后，data.chunks 都会丢，顶层标量是唯一可靠载体
        payload["chunk_count"] = chunk_count
    if isinstance(result.get("mcp_app"), dict):
        payload["mcp_app"] = result["mcp_app"]
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    if len(serialized) <= max_chars:
        return payload
    # I1：知识检索结果超预算先分级降档（top-N 正文 + 其余定位索引），逐级削到
    # 「定位索引以外的区块」也去掉；全部压不进预算才退化为旧行为的截断 preview。
    # 顺序是「先保正文、再削导航」：正文是答问的依据，桶/概念/文档目录只是导航。
    # 正文条数从多到少，同一档正文下再逐级削区块——真实载荷 8 条 2K 正文 + 桶/概念
    # 元数据约 10.4K，只试两档会直接落到 preview，半截 JSON 模型根本读不了。
    if (
        tool_name == "knowledge_search"
        and KNOWLEDGE_RESULT_TIERED_INLINE
        and isinstance(result.get("data"), dict)
    ):
        ladder = [
            (keep_full, level)
            for keep_full in (_KNOWLEDGE_TIER_FULL_EVIDENCE, 1, 0)
            for level in (0, 1, 2)
        ] + [(0, 3), (0, 4)]
        for keep_full, level in ladder:
            tiered = dict(payload)
            tiered["data"] = _tier_knowledge_result_data(
                result["data"], keep_full_evidence=keep_full, level=level
            )
            tiered_serialized = json.dumps(
                tiered,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            if len(tiered_serialized) <= max_chars:
                return tiered
    truncated = {
        "tool_name": tool_name,
        "success": bool(result.get("success")),
        "truncated": True,
        "preview": serialized[:max_chars],
        "error": result.get("error"),
    }
    if isinstance(chunk_count, int) and not isinstance(chunk_count, bool):
        truncated["chunk_count"] = chunk_count
    if isinstance(result.get("mcp_app"), dict):
        truncated["mcp_app"] = result["mcp_app"]
    return truncated


def _transcript_for_model(
    transcript: list[dict[str, Any]],
    *,
    keep_recent_entries: int = 6,
) -> list[dict[str, Any]]:
    """Project persistent tool history into a bounded execution context.

    Tool results stay in the durable invocation/trace records.  The model only
    needs the newest interactions plus stable receipts for older operations.
    GeneralSkill package instructions are retained because they define the
    workflow the current AgentLoop is following.
    """

    cutoff = max(0, len(transcript) - keep_recent_entries)
    latest_skill_instruction_index: dict[str, int] = {}
    for index, entry in enumerate(transcript):
        if _is_general_skill_instruction_entry(entry):
            latest_skill_instruction_index[str(entry.get("tool_name") or "")] = index

    projected: list[tuple[int, dict[str, Any]]] = []
    for index, entry in enumerate(transcript):
        copied = dict(entry)
        skill_name = str(copied.get("tool_name") or "")
        is_latest_skill_instruction = (
            _is_general_skill_instruction_entry(copied)
            and latest_skill_instruction_index.get(skill_name) == index
        )
        if _is_general_skill_instruction_entry(copied) and not is_latest_skill_instruction:
            continue
        if (
            copied.get("role") == "assistant"
            and skill_name.startswith("general_skill.")
            and latest_skill_instruction_index.get(skill_name) != index + 1
        ):
            continue
        if index >= cutoff or is_latest_skill_instruction:
            projected.append((index, copied))
            continue
        if copied.get("role") == "tool" and isinstance(copied.get("result"), dict):
            result = dict(copied["result"])
            receipt: dict[str, Any] = {
                key: result.get(key)
                for key in ("tool_name", "success", "error", "truncated")
                if key in result
            }
            data = result.get("data")
            if isinstance(data, dict):
                receipt["data"] = {
                    key: data.get(key)
                    for key in (
                        "path",
                        "source_path",
                        "destination_path",
                        "sha256",
                        "size",
                        "offset",
                        "next_offset",
                        "continuation_token",
                        "eof",
                        "status",
                        "exit_code",
                    )
                    if data.get(key) is not None
                }
            receipt["history_receipt"] = _history_receipt(result)
            copied["result"] = receipt
        elif copied.get("role") == "assistant":
            arguments = copied.get("arguments")
            if isinstance(arguments, dict):
                copied["arguments"] = _compact_old_arguments(arguments)
        projected.append((index, copied))

    if len(projected) <= 40:
        return [entry for _index, entry in projected]

    # A long-lived non-SOP AgentLoop may exceed the transcript entry cap. Keep
    # the latest loaded instruction for every Skill, then spend the remaining
    # budget on the newest ordinary interactions.
    essential_indexes = {
        index
        for index, entry in projected
        if _is_general_skill_instruction_entry(entry)
    }
    remaining = max(0, 40 - len(essential_indexes))
    ordinary_indexes = [
        index for index, _entry in projected if index not in essential_indexes
    ][-remaining:]
    selected_indexes = essential_indexes | set(ordinary_indexes)
    return [
        entry for index, entry in projected if index in selected_indexes
    ]


def _is_general_skill_instruction_entry(entry: dict[str, Any]) -> bool:
    if entry.get("role") != "tool" or not str(entry.get("tool_name") or "").startswith(
        "general_skill."
    ):
        return False
    result = entry.get("result")
    return isinstance(result, dict) and bool(result.get("success"))


def _history_receipt(value: Any) -> dict[str, Any]:
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return {
        "omitted_chars": len(serialized),
        "sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
    }


def _compact_old_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
    if len(serialized) <= 1_000:
        return dict(arguments)
    return {"history_receipt": _history_receipt(arguments)}


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _trace_capability_result(
    tool_name: str,
    result: dict[str, Any],
) -> dict[str, Any]:
    trace_result = dict(result)
    data = trace_result.get("data")
    if tool_name.startswith("general_skill.") and isinstance(data, dict):
        trace_result["data"] = {
            key: data.get(key)
            for key in (
                "kind",
                "slug",
                "operation",
                "reply",
                "structured_result",
            )
            if data.get(key) not in (None, "", [], {})
        }
    trace = _bounded_capability_result(
        tool_name,
        trace_result,
        max_chars=4_000,
    )
    # 知识检索的 route 观测 phase（route_cache_hit / fast_path 等）是
    # 轻量字符串列表，原样保留到事件 payload 顶层，供诊断脚本扫描
    route_phases = result.get("route_phases")
    if isinstance(route_phases, list) and route_phases:
        trace["route_phases"] = route_phases
    return trace
