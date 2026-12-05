"""chat.completions 历史里畸形 tool_calls.arguments 会在出口被归一。

起因（实测）：模型写出一条非法 JSON 的 function.arguments，引擎把它存进会话历史并逐步重放，
DashScope 之后**每一步**都回 400 ——
`The "function.arguments" parameter of the code model must be in JSON format`，
外在表现是 "Harness stream ended without a complete response"，看起来像上游抖动。
"""
import json

from app.llm.protocol_drivers import (
    _tool_arguments_state,
    _wire_request,
    count_invalid_tool_call_arguments,
    repair_tool_call_arguments,
)


def _call(arguments):
    return {"id": "call_1", "type": "function",
            "function": {"name": "exec_command", "arguments": arguments}}


def _assistant(arguments):
    return {"role": "assistant", "content": None, "tool_calls": [_call(arguments)]}


def args_of(messages):
    return messages[0]["tool_calls"][0]["function"]["arguments"]


def test_valid_json_string_is_left_untouched():
    msgs = [_assistant('{"command": "ls"}')]
    assert count_invalid_tool_call_arguments(msgs) == 0
    out = repair_tool_call_arguments(msgs)
    assert out[0] is msgs[0]
    assert args_of(out) == '{"command": "ls"}'


def test_dict_arguments_are_serialized_to_json_string():
    msgs = [_assistant({"command": "ls"})]
    assert count_invalid_tool_call_arguments(msgs) == 1
    assert _tool_arguments_state({"a": 1}) == "dict"
    assert json.loads(args_of(repair_tool_call_arguments(msgs))) == {"command": "ls"}


def test_truncated_json_degrades_to_empty_object_instead_of_poisoning_history():
    for raw in ('{"command": "ls -la', "{'command': 'ls'}", "", None, 7):
        out = args_of(repair_tool_call_arguments([_assistant(raw)]))
        assert isinstance(json.loads(out), dict), raw
        assert json.loads(out) == {}, raw


def test_partial_json_is_salvaged_when_a_complete_object_exists():
    out = args_of(repair_tool_call_arguments([_assistant('{"a": 1} 后面还有话')]))
    assert json.loads(out) == {"a": 1}


def test_repair_is_idempotent():
    once = repair_tool_call_arguments([_assistant("{'bad': }")])
    assert repair_tool_call_arguments(once) == once


def test_non_assistant_and_functionless_messages_are_preserved_by_identity():
    user = {"role": "user", "content": "hi"}
    tool = {"role": "tool", "tool_call_id": "call_1", "content": "ok"}
    broken = {"role": "assistant", "tool_calls": [{"id": "x"}]}
    out = repair_tool_call_arguments([user, tool, broken])
    assert out[0] is user and out[1] is tool and out[2] is broken


def test_wire_request_sanitizes_and_still_drops_private_keys():
    wire = _wire_request({"model": "qwen3.6-flash", "_cancellation": object(),
                          "messages": [_assistant("{'not json': }")]})
    assert "_cancellation" not in wire
    assert json.loads(args_of(wire["messages"])) == {}


def test_malformed_list_input_is_returned_as_is():
    assert repair_tool_call_arguments(None) is None
    assert count_invalid_tool_call_arguments("nope") == 0
