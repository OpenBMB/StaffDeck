"""provider_error_message 必须展开 ProtocolCallError 的上游细节，否则 4xx 无法归因。"""
from app.llm.connection_diagnostics import provider_error_message
from app.llm.protocol_drivers import ProtocolCallError


def _error() -> ProtocolCallError:
    return ProtocolCallError(
        "MODEL_INVALID_REQUEST",
        status_code=400,
        provider_code="invalid_parameter_error",
        provider_message="Range of input length should be [1, 30000]",
        upstream_body='{"error":{"message":"Range of input length should be [1, 30000]"}}',
        request_id="req_abc123",
    )


def test_protocol_call_error_expands_status_and_provider_message():
    message = provider_error_message(_error())
    assert message.startswith("MODEL_INVALID_REQUEST")
    assert "status=400" in message
    assert "provider_code=invalid_parameter_error" in message
    assert "Range of input length" in message
    assert "request_id=req_abc123" in message
    assert "upstream_body" not in message


def test_protocol_call_error_without_detail_falls_back_to_code_only():
    assert provider_error_message(ProtocolCallError("MODEL_TIMEOUT")) == "MODEL_TIMEOUT"


def test_provider_message_is_truncated_and_credentials_are_redacted():
    err = ProtocolCallError(
        "MODEL_INVALID_REQUEST", status_code=400,
        provider_message="Authorization: Bearer SUPERSecretTOKEN " + "x" * 500)
    message = provider_error_message(err)
    assert len(message) <= 600
    assert "SUPERSecretTOKEN" not in message
    assert "[redacted]" in message


def test_bare_bearer_token_is_redacted_too():
    err = ProtocolCallError("MODEL_INVALID_REQUEST", status_code=401,
                            provider_message="nested header Bearer SUper.tokeN-XYZ rejected")
    message = provider_error_message(err)
    assert "SUper.tokeN-XYZ" not in message
    assert "Bearer [redacted]" in message
