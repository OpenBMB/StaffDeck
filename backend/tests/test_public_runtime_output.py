from app.api.chat import _event_trace_line, _relay_event_payload
from app.core.reply_stream import ReplyStream
from app.db.models import AgentEvent, Message
from app.session.message_read import message_read
from staffdeck_harness.public_output import EXECUTION_START_FAILED, START_FAILURE, assistant_output


_LEGACY_ERROR = (
    "Harness v3 执行出错（HARNESS_V3_ERROR）：Harness v3 engine initialize failed: "
    "DeepSeek Harness runtime stdout closed exit code: -5"
)


def test_saved_startup_failure_is_projected_in_history_and_trace():
    message = Message(
        tenant_id="tenant", session_id="session", role="assistant", content=_LEGACY_ERROR,
        metadata_json={"runtime_error_code": "HARNESS_V3_ERROR"},
    )
    projected = message_read(message)
    assert projected.content == START_FAILURE
    assert projected.metadata["runtime_error_code"] == EXECUTION_START_FAILED
    assert message.content == _LEGACY_ERROR
    assert message.metadata_json["runtime_error_code"] == "HARNESS_V3_ERROR"

    event = AgentEvent(
        tenant_id="tenant", session_id="session", event_type="error_occurred",
        payload_json={"code": "HARNESS_V3_ERROR", "message": _LEGACY_ERROR},
    )
    line = _event_trace_line(event, {})
    assert line["detail"] == f"{EXECUTION_START_FAILED} · {START_FAILURE}"
    assert _relay_event_payload(event)[1]["message"] == START_FAILURE
    assert event.payload_json["message"] == _LEGACY_ERROR


def test_execution_error_preserves_completed_work_in_a_partial_reply():
    reply = f"已整理第一份资料。\n\n本次执行未完成（HARNESS_V3_ERROR）：{_LEGACY_ERROR}"
    assert assistant_output(reply, "HARNESS_V3_ERROR") == (
        f"已整理第一份资料。\n\n本次执行未完成。{START_FAILURE}"
    )


def test_user_text_is_preserved_and_streaming_keeps_runtime_identity_out():
    message = Message(tenant_id="tenant", session_id="session", role="user", content=_LEGACY_ERROR)
    assert message_read(message).content == _LEGACY_ERROR

    emitted = []
    stream = ReplyStream(lambda event, data: emitted.append((event, data["content"])))
    for chunk in ("Loaded Deep", "Seek Har", "ness with deepseek-v4-pro."):
        stream.on_delta(chunk)
    stream.finish()
    assert all(event == "stream_delta" for event, _ in emitted)
    assert "".join(text for _, text in emitted) == "Loaded StaffDeck 执行服务 with deepseek-v4-pro."
