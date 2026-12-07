"""pytest 全局配置。

测试环境禁用 Redis：.env 里配置了 REDIS_HOST 时，测试会连到真实实例，
节流标记/缓存会在用例之间串扰（前面的用例写入节流 key，后面的用例断言
隐式同步行为就会跳过云端）。这里用空 REDIS_HOST 环境变量覆盖 .env，
使所有 Redis 依赖点走「不可用回退」路径——这同时验证了回退语义。
"""

from __future__ import annotations

import os

import pytest

os.environ["REDIS_HOST"] = ""


@pytest.fixture(autouse=True)
def _open_agent_app_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试默认不启用 Agent 广场的使用权限。

    权限规则读的是真实 `agent-catalog.json`（默认 OTA 仅管理员可用），若不放开，
    所有用 member 身份调 OTA 企业端接口的既有用例都会变成 403，测的不再是它们
    本来要守的东西。权限本身的读取/判定/接口闸门在
    `tests/test_agent_app_access.py` 与 `tests/test_ota_review_api.py` 里单独覆盖，
    那些用例会自己再 monkeypatch 这份桩。
    """

    from app.security import agent_app_access

    monkeypatch.setattr(agent_app_access, "load_agent_access_rules", dict)
    agent_app_access.reset_agent_access_cache()
