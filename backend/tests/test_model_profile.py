"""T3：功能级模型配置（`app/ota_review/model_profile.py`）。

守的验收点（对应 `docs/ota-review/ARCH.md` T3）：

1. `${OTA_REVIEW_API_KEY}` 正确解析为环境变量值；env 未设置/为空时抛 503 且
   **文案点名缺失字段**，绝不用空 key 去调模型；
2. `encrypt_secret()` → `try_decrypt_secret()` 往返得原明文，即 `LLMClient(model_cfg)`
   能正常构造、**无需任何 DB 行**；
3. 明文 key + 文件被 git 跟踪 → WARNING（`api-access` 会带出）；权限非 0600 同样告警；
4. `disable_thinking: false` 时 `extra_body_json` 不含 thinking 字段；
5. 改文件后 mtime 触发重载、无需重启；
6. 入库的 `config/` 文件里没有 `sk-` / `sd_live_` 真 key；
7. **全代码库不存在方案 A 的绑定表 / 管理路由 / ref 字段**（防方案 B 回退）。
   具体标识串在本文件里用拼接构造，避免守门用例命中自己的文档字符串。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.ota_review import FEATURE_KEY
from app.ota_review.model_profile import (
    CONFIG_PATH,
    DISABLED_THINKING_EXTRA_BODY,
    EXAMPLE_CONFIG_PATH,
    OtaReviewError,
    build_extra_body,
    feature_model_warnings,
    load_profiles_payload,
    reset_cache,
    resolve_api_key,
    resolve_feature_model,
    resolve_feature_profile,
    security_warnings,
)

BACKEND_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = BACKEND_ROOT / "config"

#: 只在测试里用的假 key（不是真凭证；用 prefix 拼出来避免被密钥扫描误判）。
FAKE_KEY = "sk-" + "test-only-not-a-real-key"


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    reset_cache()
    yield
    reset_cache()


@pytest.fixture()
def workdir() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="ota_profile_"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _write_profile(workdir: Path, payload: dict[str, Any]) -> Path:
    target = workdir / "model_profiles.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    target.chmod(0o600)
    reset_cache()
    return target


def _profile_payload(**overrides: Any) -> dict[str, Any]:
    feature = {
        "model_id": "deepseek",
        "base_url": "https://gateway.example.com/flash/v1",
        "model": "deepseek-v4.1-flash-1017",
        "api_key": "${OTA_REVIEW_API_KEY}",
        "temperature": 0,
        "disable_thinking": True,
        "description": "测试用",
    }
    feature.update(overrides)
    return {"features": {FEATURE_KEY: feature}}


# ---------------------------------------------------------------- api_key 解析


def test_env_reference_resolves_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", "resolved-from-env")
    value, source, error = resolve_api_key("${OTA_REVIEW_API_KEY}")
    assert value == "resolved-from-env"
    assert source == "env:OTA_REVIEW_API_KEY"
    assert error is None


def test_env_reference_missing_variable_is_an_error(monkeypatch) -> None:
    monkeypatch.delenv("OTA_REVIEW_API_KEY", raising=False)
    value, source, error = resolve_api_key("${OTA_REVIEW_API_KEY}")
    assert value == ""
    assert source == "env:OTA_REVIEW_API_KEY"
    assert error and "OTA_REVIEW_API_KEY" in error


def test_env_reference_blank_variable_is_an_error(monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", "   ")
    value, _source, error = resolve_api_key("${OTA_REVIEW_API_KEY}")
    assert value == ""
    assert error and "未设置或为空" in error


def test_plaintext_key_is_accepted_and_flagged() -> None:
    value, source, error = resolve_api_key(FAKE_KEY)
    assert value == FAKE_KEY
    assert source == "plaintext"
    assert error is None


def test_empty_api_key_is_an_error() -> None:
    assert resolve_api_key("")[2] is not None
    assert resolve_api_key(None)[2] is not None


def test_env_dict_injection() -> None:
    value, source, error = resolve_api_key("${MY_KEY}", env={"MY_KEY": "abc"})
    assert (value, source, error) == ("abc", "env:MY_KEY", None)
    assert resolve_api_key("${MY_KEY}", env={})[2] is not None


# ---------------------------------------------------------------- 解析与配置完整性


def test_resolve_feature_profile_happy_path(workdir: Path, monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload())
    profile = resolve_feature_profile(FEATURE_KEY, path=target)
    assert profile.model_id == "deepseek"
    assert profile.model == "deepseek-v4.1-flash-1017"
    assert profile.base_url == "https://gateway.example.com/flash/v1"
    assert profile.api_key == FAKE_KEY
    assert profile.temperature == 0.0
    assert profile.disable_thinking is True
    assert profile.api_protocol == "openai_chat_completions"
    assert profile.api_key_source == "env:OTA_REVIEW_API_KEY"


@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"base_url": ""}, "base_url"),
        ({"model": ""}, "model"),
        ({"api_key": ""}, "api_key"),
        ({"api_key": "${OTA_REVIEW_MISSING_KEY}"}, "OTA_REVIEW_MISSING_KEY"),
    ],
)
def test_incomplete_config_raises_503_naming_the_field(
    workdir: Path, monkeypatch, overrides: dict[str, Any], expected_fragment: str
) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    monkeypatch.delenv("OTA_REVIEW_MISSING_KEY", raising=False)
    target = _write_profile(workdir, _profile_payload(**overrides))
    with pytest.raises(OtaReviewError) as excinfo:
        resolve_feature_profile(FEATURE_KEY, path=target)
    error = excinfo.value
    assert error.status_code == 503
    assert error.code == "FEATURE_MODEL_NOT_CONFIGURED"
    # 文案必须点名缺失字段 + 指路到哪个文件的哪个 key
    assert expected_fragment in error.message
    assert "model_profiles.json" in error.message
    assert f'features["{FEATURE_KEY}"]' in error.message


def test_missing_config_file_raises_503(workdir: Path) -> None:
    with pytest.raises(OtaReviewError) as excinfo:
        resolve_feature_profile(FEATURE_KEY, path=workdir / "absent.json")
    assert excinfo.value.status_code == 503
    assert "不存在" in excinfo.value.message


def test_missing_feature_entry_raises_503(workdir: Path) -> None:
    target = _write_profile(workdir, {"features": {"other-feature": {"model": "x"}}})
    with pytest.raises(OtaReviewError) as excinfo:
        resolve_feature_profile(FEATURE_KEY, path=target)
    assert "不存在" in excinfo.value.message


def test_broken_json_only_warns_and_then_fails_as_unconfigured(workdir: Path) -> None:
    target = workdir / "model_profiles.json"
    target.write_text("{ not json", encoding="utf-8")
    reset_cache()
    payload = load_profiles_payload(target)
    assert payload == {}
    with pytest.raises(OtaReviewError) as excinfo:
        resolve_feature_profile(FEATURE_KEY, path=target)
    assert excinfo.value.status_code == 503


def test_unsupported_api_protocol_raises_503(workdir: Path, monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload(api_protocol="not_a_protocol"))
    with pytest.raises(OtaReviewError, match="api_protocol"):
        resolve_feature_profile(FEATURE_KEY, path=target)


def test_model_id_falls_back_to_model(workdir: Path, monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    payload = _profile_payload()
    payload["features"][FEATURE_KEY].pop("model_id")
    target = _write_profile(workdir, payload)
    assert resolve_feature_profile(FEATURE_KEY, path=target).model_id == (
        "deepseek-v4.1-flash-1017"
    )


# ---------------------------------------------------------------- ModelConfig 构造


def test_resolve_feature_model_builds_usable_model_config(workdir: Path, monkeypatch) -> None:
    """`encrypt_secret` → `try_decrypt_secret` 往返得原明文，无需任何 DB 行。"""
    from app.security.encryption import try_decrypt_secret

    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload())
    model_config = resolve_feature_model(FEATURE_KEY, path=target)

    assert try_decrypt_secret(model_config.api_key_encrypted) == FAKE_KEY
    assert model_config.api_key_encrypted != FAKE_KEY, "密文里不能留明文"
    assert model_config.base_url == "https://gateway.example.com/flash/v1"
    assert model_config.model == "deepseek-v4.1-flash-1017"
    assert model_config.temperature == 0
    assert model_config.extra_body_json == DISABLED_THINKING_EXTRA_BODY
    assert model_config.enabled is True


def test_model_config_can_construct_llm_client(workdir: Path, monkeypatch) -> None:
    """`LLMClient(model_cfg)` 必须能构造成功——这是 T3 的验收核心。

    `LLMClient.__init__` 会 `try_decrypt_secret()` 并要求非空，所以内存态行
    必须现场加密，否则直接抛 `LLMError(...cannot be decrypted...)`。
    """
    from app.llm.client import LLMClient

    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload())
    client = LLMClient(resolve_feature_model(FEATURE_KEY, path=target))
    assert client.model == "deepseek-v4.1-flash-1017"
    assert client.api_key == FAKE_KEY
    assert client.thinking_mode == "disabled"
    # 关思考参数必须真的进到 extra_body（gateway 读的是它）
    assert client.extra_body.get("thinking") == {"type": "disabled"}


def test_disable_thinking_false_omits_thinking_from_extra_body(
    workdir: Path, monkeypatch
) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload(disable_thinking=False))
    model_config = resolve_feature_model(FEATURE_KEY, path=target)
    assert "thinking" not in model_config.extra_body_json
    assert model_config.extra_body_json == {}


def test_build_extra_body() -> None:
    assert build_extra_body(True) == {"thinking": {"type": "disabled"}}
    assert build_extra_body(False) == {}
    # 必须返回新对象（调用方可能改它，别污染模块级常量）
    first = build_extra_body(True)
    first["thinking"]["type"] = "enabled"
    assert DISABLED_THINKING_EXTRA_BODY["thinking"]["type"] == "disabled"


def test_encrypt_failure_is_translated_to_503(workdir: Path, monkeypatch) -> None:
    from app.ota_review import model_profile

    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload())

    def boom(_value: str) -> str:
        raise RuntimeError("APP_SECRET broken")

    monkeypatch.setattr(model_profile, "encrypt_secret", boom)
    with pytest.raises(OtaReviewError) as excinfo:
        resolve_feature_model(FEATURE_KEY, path=target)
    assert excinfo.value.status_code == 503
    assert "APP_SECRET" in excinfo.value.message


# ---------------------------------------------------------------- mtime 热重载


def test_mtime_change_triggers_reload(workdir: Path, monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload(model="model-a"))
    assert resolve_feature_profile(FEATURE_KEY, path=target).model == "model-a"

    _write_profile(workdir, _profile_payload(model="model-b"))
    info = target.stat()
    os.utime(target, (info.st_atime, info.st_mtime + 1))
    assert resolve_feature_profile(FEATURE_KEY, path=target).model == "model-b"


def test_unchanged_file_reuses_cache(workdir: Path, monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload())
    first = load_profiles_payload(target)
    second = load_profiles_payload(target)
    assert first is second, "mtime 未变时必须复用解析结果"


# ---------------------------------------------------------------- 安全告警


def test_plaintext_key_warns_when_git_tracked(workdir: Path, monkeypatch) -> None:
    from app.ota_review import model_profile

    monkeypatch.setattr(model_profile, "_is_git_tracked", lambda path: True)
    target = _write_profile(workdir, _profile_payload(api_key=FAKE_KEY))
    target.chmod(0o600)
    profile = resolve_feature_profile(FEATURE_KEY, path=target)
    warnings = security_warnings(target, profile=profile)
    assert any("明文" in warning and "git" in warning for warning in warnings)


def test_permissive_permissions_warn(workdir: Path, monkeypatch) -> None:
    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload())
    target.chmod(0o644)
    warnings = security_warnings(target)
    assert any("chmod 600" in warning for warning in warnings)
    target.chmod(0o600)
    assert not any("chmod 600" in warning for warning in security_warnings(target))


def test_git_untracked_plaintext_is_silent(workdir: Path, monkeypatch) -> None:
    """未被 git 跟踪的明文 key 不告警。

    这种配置只是「本机怎么放 key」的选择，没有可执行动作；报出来页面会多一条
    永远消不掉的黄条，反而把真正要紧的告警（被跟踪、权限过宽）淹掉。
    """

    from app.ota_review import model_profile

    monkeypatch.setattr(model_profile, "_is_git_tracked", lambda path: False)
    target = _write_profile(workdir, _profile_payload(api_key=FAKE_KEY))
    target.chmod(0o600)
    warnings = security_warnings(
        target, profile=resolve_feature_profile(FEATURE_KEY, path=target)
    )
    assert not any("明文" in warning for warning in warnings)
    # 权限没问题时整条列表应该干净
    assert warnings == []


def test_unknown_git_status_plaintext_is_silent(workdir: Path, monkeypatch) -> None:
    """无法判断是否被跟踪时同样静默（宁可漏报也不刷常驻告警）。"""

    from app.ota_review import model_profile

    monkeypatch.setattr(model_profile, "_is_git_tracked", lambda path: None)
    target = _write_profile(workdir, _profile_payload(api_key=FAKE_KEY))
    target.chmod(0o600)
    warnings = security_warnings(
        target, profile=resolve_feature_profile(FEATURE_KEY, path=target)
    )
    assert warnings == []


def test_git_command_failure_does_not_break_anything(workdir: Path, monkeypatch) -> None:
    """`git ls-files` 失败时跳过该项校验，不阻断启动。"""
    from app.ota_review import model_profile

    def broken_run(*_args, **_kwargs):
        raise OSError("git not installed")

    monkeypatch.setattr(model_profile.subprocess, "run", broken_run)
    assert model_profile._is_git_tracked(workdir / "x.json") is None

    monkeypatch.setenv("OTA_REVIEW_API_KEY", FAKE_KEY)
    target = _write_profile(workdir, _profile_payload())
    target.chmod(0o600)
    profile = resolve_feature_profile(FEATURE_KEY, path=target)
    # 不抛异常即可；git 状态未知时不产告警
    assert security_warnings(target, profile=profile) == []


def test_feature_model_warnings_is_safe_on_unconfigured(workdir: Path) -> None:
    """配置不完整时 `api-access` 不能崩（返回空列表即可）。"""
    assert feature_model_warnings(FEATURE_KEY, path=workdir / "absent.json") == []


def test_file_permission_helper(workdir: Path) -> None:
    from app.ota_review.model_profile import _is_permissive_permissions

    target = workdir / "x.json"
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o600)
    assert _is_permissive_permissions(target) is False
    target.chmod(0o640)
    assert _is_permissive_permissions(target) is True
    target.chmod(0o604)
    assert _is_permissive_permissions(target) is True
    assert _is_permissive_permissions(workdir / "absent.json") is None
    target.chmod(stat.S_IRUSR | stat.S_IWUSR)


# ---------------------------------------------------------------- 入库文件红线


def test_example_config_uses_env_placeholder_and_has_no_secret() -> None:
    assert EXAMPLE_CONFIG_PATH.exists(), "example 模板必须入库"
    raw = EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8")
    payload = json.loads(raw)
    feature = payload["features"][FEATURE_KEY]
    assert feature["api_key"] == "${OTA_REVIEW_API_KEY}"
    assert "sk-" not in raw
    assert "sd_live_" not in raw
    assert feature["temperature"] == 0
    assert feature["disable_thinking"] is True


def test_tracked_config_files_have_no_plaintext_secrets() -> None:
    """`backend/config/` 下**入库**文件不得含 `sk-` / `sd_live_` 前缀字符串。"""
    offenders: list[str] = []
    for path in CONFIG_DIR.rglob("*"):
        if not path.is_file() or path.name == "model_profiles.json":
            continue  # model_profiles.json 不入库，允许明文（本地便捷场景）
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in ("sk-", "sd_live_", "sd_test_"):
            if marker in text:
                offenders.append(f"{path.relative_to(BACKEND_ROOT)}: {marker}")
    assert offenders == []


def test_model_profiles_json_is_gitignored() -> None:
    import subprocess

    result = subprocess.run(
        ["git", "check-ignore", "backend/config/model_profiles.json"],
        cwd=str(BACKEND_ROOT.parent),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, "model_profiles.json 必须在 .gitignore 里"


def test_example_config_is_trackable() -> None:
    import subprocess

    result = subprocess.run(
        ["git", "check-ignore", "backend/config/model_profiles.example.json"],
        cwd=str(BACKEND_ROOT.parent),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, "example 模板必须能被 git 跟踪"


# ---------------------------------------------------------------- 方案 B 防回归


def test_no_feature_model_binding_table_or_routes() -> None:
    """方案 B 已删掉「功能模型绑定表 + 管理接口」，全代码库不得再出现这些标识。

    检测串用拼接构造（且不在本文件里写字面量），避免守门用例自己命中自己。
    """
    forbidden = (
        "Feature" + "ModelBinding",
        "feature" + "_model_bindings",
        "feature" + "-models",
        "feature" + "_models",
    )
    offenders: list[str] = []
    skip_dirs = {"__pycache__", ".venv", ".git", "node_modules", ".pytest_cache"}
    for path in BACKEND_ROOT.rglob("*.py"):
        if any(part in skip_dirs for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in forbidden:
            if marker in text:
                offenders.append(f"{path.relative_to(BACKEND_ROOT)}: {marker}")
    assert offenders == []


def test_no_legacy_model_ref_column_usage() -> None:
    """方案 A 的表字段已被 `model_id` 取代，全代码库不得再引用它。"""
    marker = "model_config" + "_ref"
    offenders: list[str] = []
    skip_dirs = {"__pycache__", ".venv", ".git", "node_modules", ".pytest_cache"}
    for path in BACKEND_ROOT.rglob("*.py"):
        if any(part in skip_dirs for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if marker in text:
            offenders.append(str(path.relative_to(BACKEND_ROOT)))
    assert offenders == []


def test_settings_expose_ota_review_defaults() -> None:
    from app.config import get_settings

    settings = get_settings()
    assert settings.ota_review_feature_key == "ota-review"
    assert settings.ota_review_max_batch == 200
    assert settings.ota_review_max_chars == 1500
    assert settings.ota_review_max_labels == 6
    assert settings.ota_review_concurrency == 6
    # 批量送评（ARCH-batch-prompt §5）：默认 20 是用户拍板值，不是文档原稿的 1
    assert settings.ota_review_prompt_batch_size == 20
    assert settings.ota_review_prompt_batch_chars == 6000
    assert settings.ota_review_catalog_path == ""
    assert settings.ota_review_temperature is None


def test_local_config_parses_if_present(monkeypatch) -> None:
    """本机若已生成 model_profiles.json，它必须是可解析、可构造的。"""
    if not CONFIG_PATH.exists():
        pytest.skip("本机没有 model_profiles.json（生产环境不需要它）")
    monkeypatch.setenv(
        "OTA_REVIEW_API_KEY",
        os.environ.get("OTA_REVIEW_API_KEY", "") or "placeholder-for-local-test",
    )
    profile = resolve_feature_profile(FEATURE_KEY)
    assert profile.base_url and profile.model
    model_config = resolve_feature_model(FEATURE_KEY)
    assert model_config.api_key_encrypted