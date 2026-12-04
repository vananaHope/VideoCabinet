from wait_helpers import CHILD_READY_TIMEOUT

import subprocess
import sys

from my_video_manager.translation_models import (
    CLI_EFFORTS, CLI_PROVIDERS, PROVIDERS, TRANSLATION_CHOICES, model_choice, provider,
)


def test_model_types_import_without_loading_translation_adapters():
    result = subprocess.run([sys.executable, "-c", """
import sys
from my_video_manager.translation_models import ModelPolicy, TranslationModelChoice
choice = TranslationModelChoice('codex', 'custom', '직접 입력')
assert choice.policy is None and choice.reasoning_efforts is None
assert ModelPolicy('unknown').training is None
assert not any(name in sys.modules for name in (
    'my_video_manager.opencode_go', 'my_video_manager.translation_cli',
    'my_video_manager.translation', 'my_video_manager.secret_store'))
"""], capture_output=True, text=True, timeout=CHILD_READY_TIMEOUT)
    assert result.returncode == 0, result.stderr


def test_antigravity_provider_models_and_effort_policy():
    agy = provider("antigravity")
    assert agy.label == "Antigravity (CLI)"
    assert agy.default_model == "gemini-4-neon-high"
    assert agy.batch_size == 120
    assert "antigravity" in CLI_PROVIDERS
    assert dict(TRANSLATION_CHOICES)["antigravity"] == "Antigravity (CLI)"
    assert all(p.id in dict(TRANSLATION_CHOICES) for p in PROVIDERS)
    # 기본 제공 모델은 ID에 강도 접미사가 있어 별도 --effort를 숨긴다.
    assert model_choice("antigravity", "gemini-4-neon-high").reasoning_efforts == ()
    assert model_choice("antigravity", "gemini-4-neon-high").reasoning_supported is False
    # 직접 입력이라도 강도 접미사가 있으면 충돌 방지를 위해 --effort를 비활성화한다.
    assert model_choice("antigravity", "gemini-3.8-flash-high").reasoning_efforts == ()
    # CLI 기본값('')과 접미사 없는 커스텀 모델은 --effort를 허용한다.
    assert model_choice("antigravity", "").reasoning_efforts == CLI_EFFORTS
    assert model_choice("antigravity", "custom-model").reasoning_efforts == CLI_EFFORTS
    assert model_choice("antigravity", "custom-model").policy is None
