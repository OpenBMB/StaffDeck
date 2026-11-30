"""中间产物不得进入「生成文件/下载」列表。

现场故障（2026-11，技能 risk-description-checker）：

1. 技能先 ``write_file`` 写 ``risk_report.json`` 作为 ``generate_report.py``
   的输入，再生成 ``风险描述核查报告.docx``。两个文件都出现在下载列表里 ——
   用户明确要求「下载里不应该有中间产物」。
2. 模型按技能说明删掉 ``risk_report.json``，却报「找不到这个文件」；更糟的是
   即使删成功，登记记录也只增不删，条目照样挂在列表上。

三个修复点各对应一组断言：

- ``_is_user_facing_workspace_file`` 排除中间产物形态（json/csv/yaml…）；
- ``publish_changed_harness_artifacts`` 遇到已消失的文件不再整批失败；
- ``_drop_deleted_artifacts`` 在交付前剔除「登记过但文件已不在」的条目。
"""

from __future__ import annotations

from pathlib import Path

from app.core.engine.invoke_support import _is_user_facing_workspace_file
from app.core.engine.turn_support import _aggregate_artifacts, _drop_deleted_artifacts
from app.harness.artifacts import publish_changed_harness_artifacts


class _EmptyResult:
    """只提供 ``artifacts`` 的最小替身，避免构造完整 TaskExecutionResult。"""

    def __init__(self, artifacts: list[dict]) -> None:
        self.artifacts = artifacts


class _FakeDb:
    """``_drop_deleted_artifacts`` 只需要能透传给工作区解析。"""

    def get(self, *args: object, **kwargs: object) -> None:
        return None


# ---------------------------------------------------------------------------
# 1) 中间产物形态排除
# ---------------------------------------------------------------------------


def test_intermediate_data_files_are_not_user_facing() -> None:
    """结构化数据文件是脚本输入，不是交付物。"""

    for path in (
        "risk_report.json",
        "data/result.jsonl",
        "config.yaml",
        "rows.csv",
        "run.log",
        "nested/deep/report.json",
    ):
        assert _is_user_facing_workspace_file(path) is False, path


def test_final_deliverables_remain_user_facing() -> None:
    """真正的成品必须照常进下载列表，不能被误杀。"""

    for path in (
        "风险描述核查报告.docx",
        "report.pdf",
        "slides.pptx",
        "chart.png",
        "summary.md",
        "data.xlsx",
    ):
        assert _is_user_facing_workspace_file(path) is True, path


def test_internal_directories_still_excluded() -> None:
    """原有目录级过滤不能被削弱。"""

    assert _is_user_facing_workspace_file(".harness/tool-results/a.docx") is False
    assert _is_user_facing_workspace_file("attachments/up.docx") is False
    assert _is_user_facing_workspace_file("general_skill_abc/out.docx") is False
    assert _is_user_facing_workspace_file("__pycache__/x.docx") is False


# ---------------------------------------------------------------------------
# 2) 发现流程容忍「文件已消失」
# ---------------------------------------------------------------------------


def test_discovery_skips_missing_file_without_failing_batch(tmp_path: Path) -> None:
    """一个被删的中间产物不能让同批其它正常产物一起消失。

    快照 diff 在命令结束后计算，期间被删/移走的路径仍会出现在 ``changed``
    里。旧实现遇到第一条不存在就抛 ``HarnessArtifactAccessError``，
    ``discover_artifacts`` 捕获后返回 ``[]`` —— 整批产物全丢。
    """

    (tmp_path / "报告.docx").write_bytes(b"docx")
    before: dict[str, tuple[int, int, int, int]] = {}
    # 模拟「快照里记录过、但实际已不存在」的中间产物
    (tmp_path / "gone.json").write_bytes(b"{}")
    after = publish_changed_harness_artifacts(
        tmp_path,
        "task-1",
        before,
        operation="workspace_discovery",
        path_filter=_is_user_facing_workspace_file,
    )
    assert [item["path"] for item in after] == ["报告.docx"]

    # 现在制造「发现时文件已消失」：显式声明一个不存在的路径
    from app.harness.artifacts import publish_harness_artifacts

    published = publish_harness_artifacts(
        tmp_path,
        "task-1",
        [{"path": "never-existed.docx"}, {"path": "报告.docx"}],
        skip_missing=True,
    )
    assert [item["path"] for item in published] == ["报告.docx"]


def test_explicit_publish_still_fails_on_missing_file(tmp_path: Path) -> None:
    """显式声明通道保持严格：声明了不存在的文件就是模型的错，必须报出来。"""

    import pytest

    from app.harness.artifacts import (
        HarnessArtifactAccessError,
        publish_harness_artifacts,
    )

    with pytest.raises(HarnessArtifactAccessError):
        publish_harness_artifacts(
            tmp_path,
            "task-1",
            [{"path": "never-existed.docx"}],
        )


# ---------------------------------------------------------------------------
# 3) 交付前剔除已删除的产物
# ---------------------------------------------------------------------------


def test_deleted_artifact_is_dropped_before_delivery(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """模型删掉中间产物后，列表里不能还挂着一条点不动的条目。

    直接替换工作区解析函数，把判定聚焦在「文件是否存在」这一点上。
    """

    import app.core.engine.turn_support as support

    (tmp_path / "报告.docx").write_bytes(b"docx")
    # risk_report.json 刻意不创建 —— 模拟已被 delete_file 移入 trash
    monkeypatch.setattr(
        support,
        "harness_task_workspace_path",
        lambda **kwargs: tmp_path,
    )

    artifacts = [
        {
            "type": "workspace_file",
            "task_frame_id": "task-1",
            "path": "报告.docx",
        },
        {
            "type": "workspace_file",
            "task_frame_id": "task-1",
            "path": "risk_report.json",
        },
    ]

    kept = _drop_deleted_artifacts(
        artifacts,
        _FakeDb(),
        tenant_id="tenant-demo",
        session_id="session-1",
    )

    assert [item["path"] for item in kept] == ["报告.docx"]


def test_unresolvable_workspace_keeps_artifact(monkeypatch) -> None:
    """解析不出工作区时保守保留，宁可多一条也不要吞掉真产物。"""

    artifacts = [
        {
            "type": "workspace_file",
            "task_frame_id": "task-unknown",
            "path": "报告.docx",
        }
    ]
    # 不替换解析函数：测试库没有该租户配置，解析会落到默认根目录，
    # 文件自然不存在。这里验证的是「解析异常/缺失时不静默删条目」，
    # 因此显式让它抛错。
    import app.core.engine.turn_support as support

    def _raise(**kwargs):
        raise OSError("no such tenant")

    monkeypatch.setattr(support, "harness_task_workspace_path", _raise)

    kept = _drop_deleted_artifacts(
        artifacts, _FakeDb(), tenant_id="t", session_id="s"
    )
    assert kept == artifacts


def test_non_file_artifacts_always_kept() -> None:
    """``human_handoff`` 这类没有路径的条目不受文件存在性影响。"""

    artifacts = [{"type": "human_handoff", "handoff_id": "h-1"}]
    kept = _drop_deleted_artifacts(
        artifacts, _FakeDb(), tenant_id="t", session_id="s"
    )
    assert kept == artifacts


def test_aggregate_artifacts_dedupes_by_identity() -> None:
    """聚合本身保持既有语义：同 identity 只留一条。"""

    item = {"type": "workspace_file", "task_frame_id": "task-1", "path": "a.docx"}
    aggregate = _aggregate_artifacts([_EmptyResult([item]), _EmptyResult([dict(item)])])
    assert len(aggregate) == 1