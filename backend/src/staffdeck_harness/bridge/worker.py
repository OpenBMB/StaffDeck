"""Harness v3 worker: profile home, composition patch, and subprocess lifecycle.

The worker owns *how* the Harness v3 engine is launched; nothing about Staff, SOP or capability
selection. It:

1. materializes a ``HARNESS_V3_HOME`` for this deployment (never ``~/.dsh``),
2. writes a StaffDeck profile patch (``cordis.patch.yml``) that
   - sets the persona to a neutral StaffDeck runtime persona (the real
     persona arrives per turn through pre-step context),
   - disables the engine's own filesystem/shell/web/subagent/todo/goal tools so the
     model can reach capabilities **only** through StaffDeck's proxies,
   - mounts the StaffDeck capability MCP server (Streamable HTTP) with the
     activation header forwarded from the environment,
   - points the LLM adapter at the deployment's OpenAI-compatible gateway,
3. launches ``dsh --profile sdk --patch <ours>`` through the official Python
   SDK's ``HarnessClient`` (stdio JSON-RPC), one process per Bridge session
   pool, and hands the live client to the ``EnginePort``.

Additional user overlays can be supplied through ``STAFFDECK_HARNESS_PATCH``
(``os.pathsep``-separated paths). They are applied after the generated
StaffDeck patch, so an operator can re-enable an official engine module that
StaffDeck disables by default without editing the generated file.

Secrets never enter the patch file: the model API key and the activation
token are passed as environment variables and referenced with ``!!js``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from staffdeck_harness.contracts.errors import EngineUnavailable
from staffdeck_harness.public_output import START_FAILURE, staffdeck_output_text

PROFILE_NAME = "sdk"
logger = logging.getLogger(__name__)
PATCH_FILENAME = "staffdeck.patch.yml"
SDK_SRC_REL = ("python", "sdk", "src")

# engine-native rows we disable so every capability travels through StaffDeck.
DISABLED_ROWS: tuple[str, ...] = (
    "tool-bash", "tool-pwsh", "tool-fs", "tool-fs-search", "tool-str-replace-editor",
    "skill", "skill-filesystem", "skill-badge", "tool-skill",
    "web", "web-search-deepseek", "web-fetch-http", "tool-web",
    "tool-subagent", "tool-subagent-fork", "tool-subagent-control", "tool-subagent-list-agents", "tool-subagent-report",
    "tool-workflow", "tool-todo", "tool-goal", "tool-ralph", "plan-mode", "goal", "goal-round-driver", "command-goal",
    "tool-jobs", "session-telemetry-otel", "session-title-llm",
)

RUNTIME_PERSONA = (
    "You are a StaffDeck digital employee runtime. Follow the persona, memory and SOP "
    "context injected at the start of each step. Use only the provided mcp__staffdeck__* tools "
    "to search knowledge, read skills, invoke business tools or run sandboxed commands; "
    "cite knowledge results with their [N] labels. Reply in the user's language."
)


@dataclass(frozen=True)
class HarnessV3WorkerConfig:
    harness_v3_root: Path                         # checkout containing apps/cli/lib/bin.js and python/sdk
    harness_v3_home: Path                         # deployment-owned HARNESS_V3_HOME
    node_bin: str = "node"
    profile: str = PROFILE_NAME
    provider: str = "deepseek-official"
    model: str = "deepseek-v4-flash"
    model_base_url: str | None = None
    model_api_key: str | None = None
    # From the ModelConfig: "enabled" | "disabled" | "" (provider default) and "off" | "low" | "high" | "max" | "".
    thinking: str = ""
    reasoning_effort: str = ""
    # Kept for config compatibility only: StaffDeck enforces its own PEP and disables every engine-native
    # tool, so the engine never consults a permission mode (it is not passed to the subprocess).
    permission_mode: str = "danger-full-access"
    initialize_timeout_seconds: float = 90.0
    request_timeout_seconds: float | None = 600.0
    extra_env: Mapping[str, str] = field(default_factory=dict)

    @property
    def bin_js(self) -> Path:
        return self.harness_v3_root / "apps" / "cli" / "lib" / "bin.js"

    @property
    def sdk_src(self) -> Path:
        return self.harness_v3_root.joinpath(*SDK_SRC_REL)

    def validate(self) -> None:
        if not self.bin_js.is_file():
            source_root = self.harness_v3_root.parent
            if (
                self.harness_v3_root.name == "harness-engine"
                and (source_root / "distribution" / "manifest.json").is_file()
                and (source_root / "prepare.py").is_file()
            ):
                recovery = (
                    f"run python3 prepare.py --no-cli-link from {source_root}; "
                    "this prepares the OSS frontend, Harness runtime and Python SDK. "
                    "See INSTALL.md for upgrade instructions"
                )
            else:
                recovery = f"run pnpm build:lib in {self.harness_v3_root}"
            raise EngineUnavailable(
                f"StaffDeck execution service is missing {self.bin_js} ({recovery})"
            )
        if not self.sdk_src.is_dir():
            raise EngineUnavailable(f"StaffDeck execution service SDK is missing at {self.sdk_src}")
        if shutil.which(self.node_bin) is None:
            raise EngineUnavailable(f"node binary {self.node_bin!r} not on PATH")


def _import_sdk(config: HarnessV3WorkerConfig) -> Any:
    path = str(config.sdk_src)
    if path not in sys.path:
        sys.path.insert(0, path)
    try:
        import deepseek_harness  # noqa: F401
    except ImportError as exc:  # pragma: no cover - depends on checkout
        detail = staffdeck_output_text(str(exc))
        raise EngineUnavailable(f"StaffDeck 执行组件加载失败：{detail}") from None
    return sys.modules["deepseek_harness"]


def user_patch_files() -> list[Path]:
    """Return supported user overlay files in application order.

    ``STAFFDECK_HARNESS_PATCH`` is the supported escape hatch for a deployment
    that needs to override the generated StaffDeck overlay (for example, to
    re-enable an official engine module that StaffDeck disables). Multiple
    paths may be supplied, separated by ``os.pathsep``. Missing files are
    ignored so a stale environment entry cannot prevent the engine from
    starting.
    """
    value = os.environ.get("STAFFDECK_HARNESS_PATCH", "")
    return [
        path
        for item in value.split(os.pathsep)
        if item.strip()
        for path in (Path(item.strip()).expanduser(),)
        if path.is_file()
    ]


def launch_patch_files(staffdeck_patch: Path) -> list[Path]:
    """Return the ordered ``--patch`` list: generated overlay, then user overlays."""
    return [staffdeck_patch, *user_patch_files()]


def render_patch(*, mcp_url: str, persona: str = RUNTIME_PERSONA, disabled: tuple[str, ...] = DISABLED_ROWS) -> str:
    lines = [
        "# StaffDeck Harness v3 profile overlay. Generated by staffdeck_harness.bridge.worker; do not edit.",
        "- id: system-prompt",
        "  config:",
        f"    persona: {json.dumps(persona, ensure_ascii=False)}",
        "",
        "- id: llm-deepseek",
        "  config:",
        "    apiKeyEnv: STAFFDECK_MODEL_API_KEY",
        "    baseURL: !!js process.env.STAFFDECK_MODEL_BASE_URL",
        # Thinking policy follows the StaffDeck ModelConfig (extra_body.thinking.type); the adapter's own
        # default is reasoningEffort=high, which OpenAI-compatible gateways such as Qwen reject.
        "    thinking: !!js process.env.STAFFDECK_MODEL_THINKING || undefined",
        "    reasoningEffort: !!js process.env.STAFFDECK_MODEL_REASONING_EFFORT || undefined",
        "",
        "- id: agent-default-model",
        "  config:",
        "    provider: deepseek-official",
        "    model: !!js process.env.STAFFDECK_MODEL_NAME",
        "",
    ]
    for row in disabled:
        lines += [f"- id: {row}", "  disabled: true", ""]
    lines += [
        "- insert:",
        "    - id: staffdeck-capabilities",
        "      name: '@deepseek-ai/dsh-mcp-client'",
        "      config:",
        "        serverName: staffdeck",
        "        transport: streamable-http",
        f"        url: {json.dumps(mcp_url)}",
        "        headers:",
        "          x-staffdeck-activation: !!js process.env.STAFFDECK_ACTIVATION_TOKEN",
        "        toolCallTimeoutMs: 600000",
        "        failOnStartupError: true",
        "",
    ]
    return "\n".join(lines)


def materialize_home(config: HarnessV3WorkerConfig, *, mcp_url: str) -> Path:
    home = config.harness_v3_home
    home.mkdir(parents=True, exist_ok=True)
    # Even root diagnostics must not populate another runtime user's private home.
    # Reuse a service-owned home as that user, or select a separate test home.
    import os
    from staffdeck_harness.contracts.errors import EngineStoragePermissionDenied
    if hasattr(os, "geteuid") and home.stat().st_uid != os.geteuid():
        raise EngineStoragePermissionDenied()
    patch = home / PATCH_FILENAME
    patch.write_text(render_patch(mcp_url=mcp_url), encoding="utf-8")
    return patch


class HarnessV3Process:
    """One ``dsh --profile sdk`` subprocess wrapped by the official ``HarnessClient``.

    A process is bound to one activation token for its lifetime: the MCP header
    is read from the environment at plugin load. The Bridge therefore keeps one
    process per live turn (cheap: ~2s boot, reused across steps) and recycles
    it when the turn closes.
    """

    def __init__(self, config: HarnessV3WorkerConfig, *, activation_token: str, mcp_url: str, cwd: Path):
        config.validate()
        self.config = config
        self.activation_token = activation_token
        self.cwd = cwd
        self._sdk = _import_sdk(config)
        patch = materialize_home(config, mcp_url=mcp_url)
        env = {
            # The engine resolves its home from $DSH_HOME (its profiles live under it) — upstream
            # env contract, kept as-is. We call the concept Harness v3 home in our own config.
            "DSH_HOME": str(config.harness_v3_home),
            "DSH_TELEMETRY_DISABLED": "1",
            "STAFFDECK_ACTIVATION_TOKEN": activation_token,
            "STAFFDECK_MODEL_NAME": config.model,
            **({"STAFFDECK_MODEL_THINKING": config.thinking} if config.thinking else {}),
            **({"STAFFDECK_MODEL_REASONING_EFFORT": config.reasoning_effort} if config.reasoning_effort else {}),
            **({"STAFFDECK_MODEL_BASE_URL": config.model_base_url} if config.model_base_url else {}),
            **({"STAFFDECK_MODEL_API_KEY": config.model_api_key} if config.model_api_key else {}),
            # No DEEPSEEK_* fallback: the only "provider" the subprocess knows is the bridge's model
            # gateway, and its key is the per-turn activation token (see bridge/model_gateway.py).
            **dict(config.extra_env),
        }
        HarnessConfig = self._sdk.HarnessConfig
        HarnessClient = self._sdk.HarnessClient
        # The upstream SDK names the home field ``dsh_home`` (public API); our package renames the
        # *concept* to Harness v3, but the launch contract is upstream. ``bin.js`` is a Node script,
        # so the launch command is ``<node_bin> <bin.js> --profile <p> --patch <ours>`` — supplied
        # via ``_launch_args`` (the SDK uses it verbatim when present).
        self.client = HarnessClient(
            HarnessConfig(
                profile=config.profile,
                dsh_home=str(config.harness_v3_home),
                env=env,
                cwd=str(cwd),
                initialize_timeout_seconds=config.initialize_timeout_seconds,
                request_timeout_seconds=config.request_timeout_seconds,
            ),
            _launch_args=(
                config.node_bin,
                str(config.bin_js),
                "--profile",
                config.profile,
                *[part for item in launch_patch_files(patch) for part in ("--patch", str(item))],
            ),
        )
        self._lock = threading.Lock()
        self._initialized = False

    def start(self) -> None:
        with self._lock:
            if self._initialized:
                return
            try:
                self.client.start()
                self.client.initialize(cwd=str(self.cwd), provider=self.config.provider, model=self.config.model)
            except Exception as exc:
                process = getattr(self.client, "_proc", None)
                logger.error(
                    "StaffDeck 执行服务启动失败 (%s, exit code: %s)",
                    type(exc).__name__, process.poll() if process is not None else None,
                )
                self.client.close()
                raise EngineUnavailable(START_FAILURE) from None
            self._initialized = True

    def close(self) -> None:
        with self._lock:
            if not self._initialized:
                return
            try:
                self.client.close()
            finally:
                self._initialized = False

    @property
    def alive(self) -> bool:
        proc = getattr(self.client, "_proc", None)
        return bool(self._initialized and proc is not None and proc.poll() is None)


def default_config_from_settings(settings: Any) -> HarnessV3WorkerConfig:
    root = Path(str(getattr(settings, "harness_v3_root", "") or os.environ.get("HARNESS_V3_ROOT", ""))).expanduser()
    home = Path(str(getattr(settings, "harness_v3_home", "") or os.environ.get("HARNESS_V3_HOME", "") or (root / ".staffdeck-harness-home"))).expanduser()
    return HarnessV3WorkerConfig(
        harness_v3_root=root,
        harness_v3_home=home,
        node_bin=str(getattr(settings, "harness_v3_node_bin", "node") or "node"),
        provider="deepseek-official",
        model=str(getattr(settings, "harness_v3_model", "") or "deepseek-v4-flash"),
        model_base_url=str(getattr(settings, "harness_v3_model_base_url", "") or "") or None,
        model_api_key=str(getattr(settings, "harness_v3_model_api_key", "") or "") or None,
        permission_mode=str(getattr(settings, "harness_v3_permission_mode", "danger-full-access") or "danger-full-access"),
    )
