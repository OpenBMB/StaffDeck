"""SOP-owned submission contract and semantic checks; no engine or channel dependency."""
from staffdeck_harness.contracts.invocation import ModuleResult

STEP_RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["completed", "awaiting_user", "handoff", "failed"],
        },
        "reply_fragment": {
            "type": "string",
            "description": "给用户的回复正文（可含 [N] 引用）",
        },
        "slot_updates": {"type": "object", "description": "本步骤收集到的槽位值"},
        "next_step_id": {
            "type": ["string", "null"],
            "description": "SOP 下一步 node_id（仅在允许的转移中选择）",
        },
        "task_summary": {"type": "string", "description": "一句话总结本步骤做了什么"},
        "structured_result": {"description": "可选的结构化结果"},
    },
    "required": ["status", "reply_fragment"],
}

def transition_detail(requested: str, legal: list[str]) -> str:
    legal = list(legal or [])
    if legal:
        return (f"当前步骤允许的下一步只有：{legal}。"
                f"你提交的 {requested!r} 不在其中；请改用其中之一，"
                "若本步骤之后流程应结束则传 null（JSON null，不是字符串 null），不要自造节点 id。")
    return "当前步骤没有后继节点，next_step_id 必须为 null。"


def illegal_transition_error(arguments, allowed_next_steps):
    """先看转移是否合法，再看必填字段——顺序错了会给出误导性的报错。

    模型同时犯"漏 status"和"自造节点 id"两个错时，补 status 并不能让它走通，
    真正需要知道的是合法节点名。
    """
    if not isinstance(arguments, dict):
        return None
    requested = str(arguments.get("next_step_id") or "").strip()
    if not requested or requested in {str(x) for x in (allowed_next_steps or ())}:
        return None
    legal = sorted(str(x) for x in (allowed_next_steps or ()))
    return ModuleResult(success=False, error={
        "code": "INVALID_TRANSITION",
        "message": "下一步不在当前 SOP 的允许转移中。" + transition_detail(requested, legal),
        # details 必须放在 error 里：只有 error 会随工具结果回给模型，
        # 放 extensions 等于模型看不到合法集合。
        "details": {"allowed_next_steps": legal, "requested_next_step_id": requested}})


def infer_step_status(arguments, *, allowed_next_steps):
    """补唯一可无歧义推出的 status：给了合法 next_step_id 却没写 status。

    推进到下一步只在"本步骤已完成"时才成立，所以 next_step_id 在允许转移内而 status 缺失时
    只能是 completed。其余缺 status 的情形（awaiting_user 与 failed 无从区分）一律不猜，
    交给 schema 报错把决定权还给模型——宁可失败也不编造控制流。

    返回 (arguments, 推断说明或 None)。
    """
    if not isinstance(arguments, dict) or arguments.get("status"):
        return arguments, None
    nxt = str(arguments.get("next_step_id") or "").strip()
    if not nxt or nxt not in set(allowed_next_steps or ()):
        return arguments, None
    fixed = {**arguments, "status": "completed"}
    return fixed, {"cause": "missing_status_with_valid_next_step",
                   "inferred": "completed", "next_step_id": nxt}


class SopResultValidator:
    def __init__(self, requirement):
        self.requirement = requirement

    def submit(self, arguments, *, allowed_next_steps, capability_results, citations, evidence) -> ModuleResult:
        if self.requirement.kind != "sop":
            return ModuleResult.fail(
                "CONTROL_UNAVAILABLE", "普通对话直接返回最终文本，不提交 SOP 步骤结果。"
            )
        next_step = str(arguments.get("next_step_id") or "").strip() or None
        if next_step and next_step not in allowed_next_steps:
            # 合法集合必须写进报错：旧文案只说「不在允许转移中」，模型无从知道能去哪，
            # 实测一个 355 事件的会话里 21 次工具失败有 17 次是同一个非法 next_step_id 盲猜，
            # 轮次烧光后以「Harness stream ended without a complete response」收场。
            err = illegal_transition_error(arguments, allowed_next_steps)
            return err if err is not None else ModuleResult.fail(
                "INVALID_TRANSITION", "下一步不在当前 SOP 的允许转移中。")
        if arguments["status"] == "completed":
            from app.session.slot_policy import missing_step_slots

            missing_slots = missing_step_slots(self.requirement, arguments.get("slot_updates"))
            if missing_slots:
                return ModuleResult.fail("REQUIRED_SLOT_MISSING", "当前步骤必填字段未齐：" + "、".join(missing_slots),
                                         extensions={"details": {"missing_slots": missing_slots}})
            from staffdeck_harness.runtime.completion import missing_capabilities

            missing = missing_capabilities(
                self.requirement, capability_results, citations, evidence
            )
            if missing:
                return ModuleResult.fail(
                "REQUIRED_CAPABILITY_NOT_INVOKED",
                "必需能力尚未成功执行：" + "、".join(missing)
                + "。业务工具请用 mcp__staffdeck__tool_invoke 并提供 tool_id"
                  "（可用 id 见上下文「本步骤可用业务资源」），不要用 capability_invoke 猜 operation；"
                  "确实执行不了就提交 failed 或 awaiting_user，不要用 completed 绕过。")
        return ModuleResult.ok({**arguments, "next_step_id": next_step})
