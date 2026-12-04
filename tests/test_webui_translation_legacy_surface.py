"""WebUI locale catalog and dynamic configuration translation contracts."""

import json
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

from scripts import sync_webui_translations

TRANSLATIONS_DIR = (
    Path(__file__).resolve().parents[1] / "backend" / "webui" / "translations"
)
LEGACY_SUPPLIER_KEYS = {
    "ai_provider",
    "openai_api_base",
    "openai_api_key",
    "openai_model",
    "openai_temperature",
    "openai_max_tokens",
    "summary_provider",
    "summary_api_base",
    "summary_api_key",
    "summary_model",
    "agent_team_model_provider",
    "agent_team_api_base",
    "agent_team_api_key",
    "agent_team_model",
    "agent_team_review_model",
    "agent_team_summary_model",
    "scan_model",
}
LEGACY_SAKURA_ROLE_KEYS = {
    "sakura_extraction_provider",
    "sakura_extraction_api_base",
    "sakura_extraction_api_key",
    "sakura_extraction_model",
    "sakura_use_summary_model",
}
LEGACY_DYNAMIC_KEYS = LEGACY_SUPPLIER_KEYS | LEGACY_SAKURA_ROLE_KEYS


def test_webui_compiles_only_yaml_overrides(tmp_path, monkeypatch):
    translations = tmp_path / "backend/webui/translations"
    translations.mkdir(parents=True)
    frontend = tmp_path / "web/src/app"
    frontend.mkdir(parents=True)
    (tmp_path / "web/src/features/version").mkdir(parents=True)
    messages = []
    for key, zh, en in (("ready", "已就绪", "Ready"), ("run", "运行", "Run")):
        messages.append(
            {
                "key": key,
                "zh": zh,
                "en": en,
                "sourceKey": json.dumps(
                    [zh, en], ensure_ascii=False, separators=(",", ":")
                ),
            }
        )
    for language, labels in (
        ("zh-CN", {"ready": "已就绪", "run": "执行"}),
        ("en", {"ready": "Ready", "run": "Run"}),
    ):
        (translations / f"{language}.yaml").write_text(
            sync_webui_translations.MARKER
            + yaml.safe_dump({"webui_v2": labels}, allow_unicode=True),
            encoding="utf-8",
        )
    monkeypatch.setattr(sync_webui_translations, "ROOT", tmp_path)
    monkeypatch.setattr(
        sync_webui_translations.subprocess,
        "run",
        lambda args, **_: CompletedProcess(args, 0, stdout=json.dumps(messages)),
    )
    monkeypatch.setattr(sys, "argv", ["sync_webui_translations.py", "--write"])

    sync_webui_translations.main()

    compiled = json.loads((frontend / "messages.json").read_text(encoding="utf-8"))
    assert compiled == {messages[1]["sourceKey"]: ["执行", "Run"]}
    assert "已就绪" in (translations / "zh-CN.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("filename", ["zh-CN.yaml", "en.yaml"])
def test_dynamic_config_translations_drop_legacy_llm_supplier_keys(filename):
    """Labels/descriptions/options must not advertise removed dynamic fields."""
    with (TRANSLATIONS_DIR / filename).open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream)["config"]

    assert LEGACY_DYNAMIC_KEYS.isdisjoint(config.get("label", {}))
    assert LEGACY_DYNAMIC_KEYS.isdisjoint(config.get("desc", {}))
    assert "summary_model" not in config.get("group", {})
    assert not any(
        key.startswith("summary_provider_") for key in config.get("option", {})
    )
    assert "agent_team_model_provider_main" not in config.get("option", {})


@pytest.mark.parametrize("filename", ["zh-CN.yaml", "en.yaml"])
def test_provider_catalog_and_role_binding_translation_surface_remains(filename):
    """Account/catalog and main/summary role-binding copy remains available."""
    with (TRANSLATIONS_DIR / filename).open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream)["config"]

    assert config["ai_provider"]
    assert config["ai_api_base"]
    assert config["ai_api_key"]
    assert config["option"]["ai_provider_openai"]
    from backend.core.config import RETIRED_RETRIEVAL_CONFIG_KEYS

    assert RETIRED_RETRIEVAL_CONFIG_KEYS.isdisjoint(config["label"])
    assert RETIRED_RETRIEVAL_CONFIG_KEYS.isdisjoint(config["desc"])
    assert "role binding" in config["ai_role_bindings_desc"].lower()
    assert "summary" in config["ai_account_editor_desc"].lower()


@pytest.mark.parametrize("filename", ["zh-CN.yaml", "en.yaml"])
def test_issue_vision_dynamic_config_has_localized_label_and_description(filename):
    with (TRANSLATIONS_DIR / filename).open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream)["config"]

    assert config["label"]["issue_vision_enabled"]
    assert config["desc"]["issue_vision_enabled"]
