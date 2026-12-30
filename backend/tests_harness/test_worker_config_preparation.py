import os

import pytest

from staffdeck_harness.bridge.worker import (
    HarnessV3WorkerConfig,
    launch_patch_files,
    user_patch_files,
)
from staffdeck_harness.contracts.errors import EngineUnavailable


def test_unprepared_oss_source_points_to_full_preparation(tmp_path):
    root = tmp_path / 'StaffDeck source'
    (root / 'distribution').mkdir(parents=True)
    (root / 'distribution/manifest.json').write_text('{}')
    (root / 'prepare.py').write_text('# source preparation')
    config = HarnessV3WorkerConfig(root / 'harness-engine', root / 'unused-home')

    with pytest.raises(EngineUnavailable) as error:
        config.validate()

    message = str(error.value)
    assert str(config.bin_js) in message
    assert 'python3 prepare.py --no-cli-link' in message
    assert str(root) in message
    assert 'Python SDK' in message
    assert 'run pnpm build:lib' not in message
    assert not config.harness_v3_home.exists()


@pytest.mark.parametrize('oss_parent', [False, True])
def test_external_engine_keeps_its_own_build_instructions(tmp_path, oss_parent):
    if oss_parent:
        (tmp_path / 'distribution').mkdir()
        (tmp_path / 'distribution/manifest.json').write_text('{}')
        (tmp_path / 'prepare.py').write_text('# prepares the bundled engine only')
    config = HarnessV3WorkerConfig(tmp_path / 'external-engine', tmp_path / 'unused-home')

    with pytest.raises(EngineUnavailable, match='run pnpm build:lib'):
        config.validate()

    assert not config.harness_v3_home.exists()


def test_prepared_source_still_checks_sdk_and_node(tmp_path, monkeypatch):
    config = HarnessV3WorkerConfig(tmp_path / 'harness-engine', tmp_path / 'unused-home')
    config.bin_js.parent.mkdir(parents=True)
    config.bin_js.write_text('// built entry point')
    with pytest.raises(EngineUnavailable, match='StaffDeck execution service SDK is missing'):
        config.validate()
    config.sdk_src.mkdir(parents=True)
    monkeypatch.setattr('staffdeck_harness.bridge.worker.shutil.which', lambda _name: None)
    with pytest.raises(EngineUnavailable, match='node binary'):
        config.validate()
    monkeypatch.setattr('staffdeck_harness.bridge.worker.shutil.which', lambda _name: '/bin/node')
    config.validate()
    assert not config.harness_v3_home.exists()


def test_user_patch_files_use_env_overlay_order(tmp_path, monkeypatch):
    first_patch = tmp_path / "first.patch.yml"
    first_patch.write_text("- id: session-title-llm\n  disabled: false\n")
    second_patch = tmp_path / "second.patch.yml"
    second_patch.write_text("- id: tool-web\n  disabled: false\n")
    monkeypatch.setenv(
        "STAFFDECK_HARNESS_PATCH",
        f"{first_patch}{os.pathsep}{second_patch}{os.pathsep}{tmp_path / 'missing.yml'}",
    )
    assert user_patch_files() == [first_patch, second_patch]


def test_launch_patch_files_put_generated_overlay_first(tmp_path, monkeypatch):
    generated = tmp_path / "staffdeck.patch.yml"
    generated.write_text("- id: system-prompt\n")
    user = tmp_path / "user.patch.yml"
    user.write_text("- id: session-title-llm\n  disabled: false\n")
    monkeypatch.setenv("STAFFDECK_HARNESS_PATCH", str(user))
    assert launch_patch_files(generated) == [generated, user]
