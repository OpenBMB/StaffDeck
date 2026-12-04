"""功能级模型配置：`backend/config/model_profiles.json` 是**唯一真相**。

## 为什么是文件而不是表

「按功能配模型」曾经设计成一张绑定表 + 管理接口 + 前端页面，最后裁决为
**只认文件**（方案 B）。理由很实际：

* 这套配置的管理者只有运维一个人，变更频率是「月」级，不值得一张表和一套 CRUD；
* 配置文件可 review、可 diff、可回滚（git），比数据库行更透明；
* 少一张表就少一次 `create_all` 与一次迁移风险（本项目无 alembic）。

所以本模块**不建表、不写管理路由**。运行期按需构造**内存态** `ModelConfig`
（不 commit、不入库）直接喂 `LLMClient`。方案 A 里那套「绑定表 + 管理接口 +
配置里引用模型行 id」的做法已整体删除，`tests/test_model_profile.py` 有
grep 级断言防止它被重新加回来。

## 文件结构

```json
{
  "features": {
    "ota-review": {
      "model_id": "deepseek",
      "base_url": "https://ai-gateway.example.com/flash/v1",
      "model": "deepseek-v4.1-flash-1017",
      "api_key": "${OTA_REVIEW_API_KEY}",
      "temperature": 0,
      "disable_thinking": true,
      "description": "给 OTA 渠道评价分析用的"
    }
  }
}
```

`api_key` 支持两种写法：

* `"${ENV_NAME}"` —— 引用环境变量（**推荐**，example 模板用这个）；
* 明文串 —— 内网便捷场景允许；**只有当配置文件被 git 跟踪时**才 WARNING
  （那才是真会把 key 提交进仓库的路径），未跟踪则静默。

## 为什么要在运行时 `encrypt_secret()`

`LLMClient.__init__` 会 `try_decrypt_secret(model_config.api_key_encrypted)`
并要求结果非空。内存态行没有走过「保存模型配置」那条加密链路，所以这里必须
**现场加密明文 key** 再塞进 `api_key_encrypted`，否则 `LLMClient` 直接抛
`LLMError("Model API key is invalid or cannot be decrypted")`。加密只发生在内存，
不落库、不写日志、不进响应。

## 安全校验（都不阻断启动）

| 检查 | 行为 |
| --- | --- |
| 明文 key 且文件**被 git 跟踪** | WARNING（`api-access` 会带出） |
| 明文 key 但文件未被跟踪 / 无法判断 | 静默（无动作可做，不制造常驻黄条） |
| 文件权限非 `0600` | WARNING |
| `git ls-files` / `os.stat` 失败 | 跳过该项，不阻断 |

配置**不完整**（缺 `api_key`/`base_url`/`model`，或 env 引用解析为空）才算失败：
抛 `OtaReviewError(503, FEATURE_MODEL_NOT_CONFIGURED)`，并说清缺哪个字段、
去 `model_profiles.json` 的哪个 key 补——运维看报错就知道怎么修。
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.db.models import ModelConfig
from app.llm.model_protocols import ModelApiProtocol
from app.security.encryption import encrypt_secret

#: `backend/` 根目录：配置文件按它定位，不依赖进程工作目录。
BACKEND_ROOT = Path(__file__).resolve().parent.parent.parent

#: 配置文件（**不入库**，见仓库根 `.gitignore`）；example 模板入库。
CONFIG_PATH = BACKEND_ROOT / "config" / "model_profiles.json"
EXAMPLE_CONFIG_PATH = BACKEND_ROOT / "config" / "model_profiles.example.json"

#: `api_key` 的 env 引用写法：`${OTA_REVIEW_API_KEY}`
_ENV_REFERENCE_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

#: 关思考的 provider 参数。不关时 deepseek 系会把 completion token 全烧在
#: reasoning 上，返回空 content + finish_reason=length（表现为「模型什么都没说」）。
DISABLED_THINKING_EXTRA_BODY: dict[str, Any] = {"thinking": {"type": "disabled"}}

#: 明文 key 的前缀特征：命中即提示「这条不该进版本库」。
_PLAINTEXT_KEY_PREFIXES = ("sk-", "sd_live_", "sd_test_", "pt-")

DEFAULT_TEMPERATURE = 0.0
DEFAULT_MAX_OUTPUT_TOKENS = 4096


class OtaReviewError(RuntimeError):
    """服务层的唯一错误类型：`status_code` + `code` + `message`。

    路由层只做翻译（企业端 → `HTTPException`，开放 API → `PublicAPIError`），
    **不做任何业务判断**。
    """

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return self.message


@dataclass
class FeatureModelProfile:
    """`features[feature_key]` 的解析结果（含安全 warning）。"""

    feature_key: str
    model_id: str
    model: str
    base_url: str
    api_key: str
    temperature: float
    disable_thinking: bool
    description: str
    api_protocol: str
    max_output_tokens: int
    api_key_source: str  # "env:NAME" / "plaintext"
    warnings: list[str] = field(default_factory=list)

    @property
    def has_plaintext_key(self) -> bool:
        return self.api_key_source == "plaintext"


@dataclass
class _CacheEntry:
    signature: tuple[float, int] | None
    payload: dict[str, Any]
    warnings: list[str]


_cache_lock = threading.Lock()
_cache: dict[Path, _CacheEntry] = {}


# ---------------------------------------------------------------- 文件读取


def _file_signature(path: Path) -> tuple[float, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime, info.st_size)


def load_profiles_payload(path: Path | str | None = None) -> dict[str, Any]:
    """读配置文件（按 mtime 热重载）。文件不存在时返回空 features，不抛异常。

    「文件不存在」和「文件存在但配置不完整」是两种语义：
    前者意味着这个功能根本没启用（服务层统一报 503 并指路），
    后者意味着配置写错了（报错要点名字段）。
    """
    target = Path(path).expanduser() if path else CONFIG_PATH
    signature = _file_signature(target)
    with _cache_lock:
        cached = _cache.get(target)
        if cached is not None and cached.signature == signature:
            return cached.payload

    payload: dict[str, Any] = {}
    warnings: list[str] = []
    if signature is not None:
        try:
            raw_text = target.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            # 文件是人手改的，写坏了必须说出来，但不能把整个服务打挂。
            warnings.append(f"{target.name} 不是合法 JSON，已忽略：{exc}")
            parsed = {}
        except OSError as exc:
            warnings.append(f"{target.name} 读取失败，已忽略：{exc}")
            parsed = {}
        if isinstance(parsed, dict):
            payload = parsed
        elif parsed:
            warnings.append(f"{target.name} 顶层必须是 object，已忽略")

    with _cache_lock:
        _cache[target] = _CacheEntry(
            signature=signature, payload=payload, warnings=list(warnings)
        )
    return payload


def reset_cache() -> None:
    """清空文件缓存（单测与「配置刚被改」的场景用）。"""
    with _cache_lock:
        _cache.clear()


# ---------------------------------------------------------------- api_key 解析


def resolve_api_key(
    raw_value: Any, *, env: dict[str, str] | None = None
) -> tuple[str, str, str | None]:
    """解析 `api_key` 字段，返回 `(明文, 来源, 错误说明)`。

    * `"${ENV_NAME}"` → 读环境变量；为空/未设置 → 错误说明（**绝不用空 key 调模型**）
    * 其它非空字符串 → 明文（来源 `plaintext`）
    * 空 / 缺失 → 错误说明
    """
    environ = os.environ if env is None else env
    text = str(raw_value or "").strip()
    if not text:
        return "", "", "api_key 为空"
    match = _ENV_REFERENCE_RE.match(text)
    if match is None:
        return text, "plaintext", None
    env_name = match.group(1)
    resolved = str(environ.get(env_name) or "").strip()
    if not resolved:
        return "", f"env:{env_name}", f"环境变量 {env_name} 未设置或为空"
    return resolved, f"env:{env_name}", None


def _missing_field_error(feature_key: str, details: list[str]) -> OtaReviewError:
    """统一 503 文案：说清缺哪个字段 + 去哪个文件的哪个 key 补。"""
    return OtaReviewError(
        503,
        "FEATURE_MODEL_NOT_CONFIGURED",
        (
            f"功能 {feature_key} 的模型未配置完整：{'；'.join(details)}。"
            f"请在 {CONFIG_PATH.as_posix()} 的 "
            f'features["{feature_key}"] 下补齐对应字段'
            "（可参照同目录 model_profiles.example.json）"
        ),
    )


# ---------------------------------------------------------------- 安全校验


def _is_git_tracked(path: Path) -> bool | None:
    """文件是否被 git 跟踪；无法判断时返回 None（调用方跳过该项校验）。"""
    try:
        result = subprocess.run(
            ["git", "ls-files", "--error-unmatch", path.name],
            cwd=str(path.parent),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return True
    # 128 = 不在 git 仓库里 / 不是 git 仓库；1 = 未跟踪
    if result.returncode == 1:
        return False
    return None


def _is_permissive_permissions(path: Path) -> bool | None:
    """文件是否对其他用户可读可写（非 0600）。无法判断时返回 None。"""
    try:
        mode = path.stat().st_mode
    except OSError:
        return None
    if not stat.S_ISREG(mode):
        return None
    # 只要 group/other 有任一权限位就算「过宽」
    return bool(mode & (stat.S_IRWXG | stat.S_IRWXO))


def security_warnings(
    path: Path | str | None = None, *, profile: FeatureModelProfile | None = None
) -> list[str]:
    """配置文件的安全告警（不阻断启动，但要在 `api-access` 里可见）。"""
    target = Path(path).expanduser() if path else CONFIG_PATH
    warnings: list[str] = []
    if not target.exists():
        return warnings

    if profile is not None and profile.has_plaintext_key:
        # 只在**确认文件已被 git 跟踪**时告警：那才是真的会把 key 提交进仓库。
        # 「未被跟踪」「无法确认」两种情况下，明文只是本机配置的写法选择，
        # 告警没有可执行动作、只会让页面出现一条永远消不掉的黄条，所以不报。
        if _is_git_tracked(target):
            warnings.append(
                f"{target.name} 里 features.{profile.feature_key}.api_key 是明文，"
                "且该文件已被 git 跟踪——请改成 ${ENV_NAME} 引用并把真实 key 放环境变量"
            )

    permissive = _is_permissive_permissions(target)
    if permissive:
        warnings.append(
            f"{target.name} 的权限过宽（建议 chmod 600）：{oct(target.stat().st_mode & 0o777)}"
        )
    return warnings


# ---------------------------------------------------------------- 解析


def resolve_feature_profile(
    feature_key: str, *, path: Path | str | None = None
) -> FeatureModelProfile:
    """解析 `features[feature_key]`，配置不完整时抛 503。"""
    target = Path(path).expanduser() if path else CONFIG_PATH
    payload = load_profiles_payload(target)
    features = payload.get("features")
    if not isinstance(features, dict):
        features = {}
    raw = features.get(feature_key)
    if not isinstance(raw, dict):
        raise _missing_field_error(
            feature_key,
            [
                f"整个 features[\"{feature_key}\"] 配置项不存在"
                if target.exists()
                else f"配置文件 {target.as_posix()} 不存在"
            ],
        )

    problems: list[str] = []
    base_url = str(raw.get("base_url") or "").strip()
    if not base_url:
        problems.append("base_url 为空")
    model = str(raw.get("model") or "").strip()
    if not model:
        problems.append("model 为空")
    api_key, api_key_source, api_key_error = resolve_api_key(raw.get("api_key"))
    if api_key_error:
        problems.append(api_key_error)
    if problems:
        raise _missing_field_error(feature_key, problems)

    model_id = str(raw.get("model_id") or "").strip() or model
    temperature_raw = raw.get("temperature", DEFAULT_TEMPERATURE)
    try:
        temperature = float(temperature_raw)
    except (TypeError, ValueError):
        temperature = DEFAULT_TEMPERATURE
    max_output_tokens_raw = raw.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    try:
        max_output_tokens = int(max_output_tokens_raw)
    except (TypeError, ValueError):
        max_output_tokens = DEFAULT_MAX_OUTPUT_TOKENS
    if max_output_tokens <= 0:
        max_output_tokens = DEFAULT_MAX_OUTPUT_TOKENS

    api_protocol_raw = str(raw.get("api_protocol") or "").strip()
    api_protocol = api_protocol_raw or ModelApiProtocol.OPENAI_CHAT_COMPLETIONS.value
    try:
        ModelApiProtocol(api_protocol)
    except ValueError as exc:
        raise OtaReviewError(
            503,
            "FEATURE_MODEL_NOT_CONFIGURED",
            (
                f"功能 {feature_key} 的 api_protocol={api_protocol!r} 不受支持；"
                f"可选值：{[item.value for item in ModelApiProtocol]}"
            ),
        ) from exc

    return FeatureModelProfile(
        feature_key=feature_key,
        model_id=model_id,
        model=model,
        base_url=base_url,
        api_key=api_key,
        temperature=temperature,
        # 默认 true：这个功能是纯分类调用，开思考纯亏（token 全烧在 reasoning 上）
        disable_thinking=bool(raw.get("disable_thinking", True)),
        description=str(raw.get("description") or "").strip(),
        api_protocol=api_protocol,
        max_output_tokens=max_output_tokens,
        api_key_source=api_key_source,
        warnings=security_warnings(target, profile=None),
    )


def build_extra_body(disable_thinking: bool) -> dict[str, Any]:
    """`disable_thinking` 为真时给 provider 传关思考参数，否则完全不传。"""
    if not disable_thinking:
        return {}
    return json.loads(json.dumps(DISABLED_THINKING_EXTRA_BODY))


def resolve_feature_model(
    feature_key: str, *, path: Path | str | None = None
) -> ModelConfig:
    """把配置解析成**内存态** `ModelConfig`（不 commit、不入库），直接喂 `LLMClient`。

    明文 key 现场 `encrypt_secret()` 填进 `api_key_encrypted`：`LLMClient.__init__`
    会 `try_decrypt_secret()` 并要求非空，绕过这一步会直接抛
    `LLMError("Model API key is invalid or cannot be decrypted")`。
    """
    profile = resolve_feature_profile(feature_key, path=path)
    try:
        encrypted_key = encrypt_secret(profile.api_key)
    except Exception as exc:
        raise OtaReviewError(
            503,
            "FEATURE_MODEL_NOT_CONFIGURED",
            (
                f"功能 {feature_key} 的 api_key 无法加密（APP_SECRET 可能配置异常）："
                f"{type(exc).__name__}"
            ),
        ) from exc

    return ModelConfig(
        # 内存态行：id / tenant_id 都不落库，只用于日志与统计维度标识。
        id=f"feature-profile:{feature_key}:{profile.model_id}",
        tenant_id="",
        name=f"{feature_key}:{profile.model_id}",
        provider="openai_compatible",
        api_protocol=profile.api_protocol,
        base_url=profile.base_url,
        api_key_encrypted=encrypted_key,
        model=profile.model,
        temperature=profile.temperature,
        max_output_tokens=profile.max_output_tokens,
        extra_body_json=build_extra_body(profile.disable_thinking),
        enabled=True,
        # 内存态没有验证流程；置 verified 只是为了不让任何「待验证」守卫拦住它
        # （守卫只看 DB 行，这里根本不进 DB）。
        trust_status="verified",
    )


def feature_model_warnings(
    feature_key: str, *, path: Path | str | None = None
) -> list[str]:
    """`GET /ota-review:api-access` 带出的配置安全 warning（失败不抛）。"""
    target = Path(path).expanduser() if path else CONFIG_PATH
    try:
        profile = resolve_feature_profile(feature_key, path=target)
    except OtaReviewError:
        return []
    return security_warnings(target, profile=profile)