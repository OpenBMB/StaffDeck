"""Agent 广场使用权限：清单解析、用户判定与 403 口径。

权限配置的唯一来源是前端 `agent-catalog.json`（见 `app.security.agent_app_access`
的模块注释）。本文件覆盖：

1. `_parse_access_rules`：列表 / 单字符串 / 空配置 / 结构异常 / 未配置几种写法；
2. `_load_agent_access_rules`：按候选路径读文件 + mtime 缓存；
3. `ensure_agent_app_access`：管理员始终放行、用户名/id 命中放行、未配置放行、
   未授权成员抛 403 `无权限，请联系管理员`。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.db.models import User
from app.security import agent_app_access
from app.security.agent_app_access import (
    ACCESS_DENIED_DETAIL,
    _parse_access_rules,
    ensure_agent_app_access,
)


def _user(*, user_id: str = "u-1", username: str = "alice", role: str = "member") -> User:
    return User(
        id=user_id,
        tenant_id="tenant_demo",
        username=username,
        role=role,
        password_hash="x",
    )


# ---------------------------------------------------------------- 清单解析


def test_parse_access_rules_supports_list_and_single_string() -> None:
    rules = _parse_access_rules(
        {
            "agents": [
                {"entry": "ota-review", "access": {"allowed_users": ["alice", "bob"]}},
                {"entry": "slides-maker", "access": {"allowed_users": "carol"}},
            ]
        }
    )
    assert rules == {"ota-review": ["alice", "bob"], "slides-maker": ["carol"]}


def test_parse_access_rules_empty_access_means_admin_only() -> None:
    """写了 access 但没写人 = 只允许管理员；不写 access = 不限制。"""

    rules = _parse_access_rules(
        {
            "agents": [
                {"entry": "ota-review", "access": {}},
                {"entry": "slides-maker"},  # 没配 = 不限制
            ]
        }
    )
    assert rules == {"ota-review": []}


def test_parse_access_rules_malformed_restricts_to_admin() -> None:
    """`"access": true` 这种写错的结构按「仅管理员」处理（宁可收紧）。"""

    rules = _parse_access_rules({"agents": [{"entry": "ota-review", "access": True}]})
    assert rules == {"ota-review": []}


def test_parse_access_rules_accepts_bare_list_and_id_fallback() -> None:
    """裸数组清单（无 `agents` 外壳）与只有 `id` 的条目也要能解析。"""

    rules = _parse_access_rules(
        [{"id": "ota-review", "access": {"allowed_users": ["alice"]}}]
    )
    assert rules == {"ota-review": ["alice"]}


# ---------------------------------------------------------------- 文件读取


def test_load_reads_catalog_and_caches_by_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = tmp_path / "agent-catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "agents": [
                    {"entry": "ota-review", "access": {"allowed_users": ["alice"]}},
                    {"entry": "slides-maker"},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(agent_app_access, "_catalog_candidates", lambda: [catalog])
    agent_app_access.reset_agent_access_cache()

    assert agent_app_access._load_agent_access_rules() == {"ota-review": ["alice"]}

    # 文件刷新后 mtime 变化 → 重新解析，不需要手工清缓存
    catalog.write_text(
        json.dumps({"agents": [{"entry": "ota-review", "access": {"allowed_users": ["bob"]}}]}),
        encoding="utf-8",
    )
    assert agent_app_access._load_agent_access_rules() == {"ota-review": ["bob"]}


def test_load_missing_catalog_is_open_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        agent_app_access, "_catalog_candidates", lambda: [Path("/nonexistent/agent-catalog.json")]
    )
    agent_app_access.reset_agent_access_cache()
    with caplog.at_level("WARNING", logger="app.security.agent_app_access"):
        assert agent_app_access._load_agent_access_rules() == {}
    assert any("not found" in record.message for record in caplog.records)


# ---------------------------------------------------------------- 判定


def test_unconfigured_entry_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_app_access, "load_agent_access_rules", dict
    )
    ensure_agent_app_access(_user(), "ota-review")  # 不抛


def test_admin_always_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_app_access, "load_agent_access_rules", lambda: {"ota-review": []}
    )
    ensure_agent_app_access(_user(role="admin", username="someone-else"), "ota-review")


@pytest.mark.parametrize(
    "user",
    [
        _user(username="Alice"),  # 大小写不敏感
        _user(user_id="U-1"),  # id 命中
    ],
)
def test_allowed_user_matches_username_or_id(
    monkeypatch: pytest.MonkeyPatch, user: User
) -> None:
    monkeypatch.setattr(
        agent_app_access,
        "load_agent_access_rules",
        lambda: {"ota-review": ["alice", "u-1"]},
    )
    ensure_agent_app_access(user, "ota-review")


def test_unauthorized_member_gets_403_with_exact_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_app_access,
        "load_agent_access_rules",
        lambda: {"ota-review": ["someone-else"]},
    )
    with pytest.raises(HTTPException) as caught:
        ensure_agent_app_access(_user(), "ota-review")
    assert caught.value.status_code == 403
    assert caught.value.detail == ACCESS_DENIED_DETAIL == "无权限，请联系管理员"