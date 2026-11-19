"""StrategyConfig 文件过滤规则测试。

锁住 file_filters 的行为契约：哪些文件算代码文件（进入审查）、
哪些应被跳过。覆盖传统代码扩展名以及 3.0.0 重构起纳入审查的
文档/配置类文本文件。
"""

import pytest

from backend.core.config import StrategyConfig


@pytest.fixture
def strategy() -> StrategyConfig:
    return StrategyConfig()


# --- is_code_file：传统代码文件 ---


def test_is_code_file_python(strategy):
    assert strategy.is_code_file("backend/main.py") is True


def test_is_code_file_javascript(strategy):
    assert strategy.is_code_file("src/app.js") is True


# --- is_code_file：文档与配置类文本（3.0.0 起纳入） ---


def test_is_code_file_yaml(strategy):
    assert strategy.is_code_file("config/strategies.yaml") is True


def test_is_code_file_yml(strategy):
    assert strategy.is_code_file("docs/guide.yml") is True


def test_is_code_file_markdown(strategy):
    assert strategy.is_code_file("README.md") is True


def test_is_code_file_json(strategy):
    assert strategy.is_code_file("package.json") is True


def test_is_code_file_toml(strategy):
    assert strategy.is_code_file("pyproject.toml") is True


def test_is_code_file_cfg(strategy):
    assert strategy.is_code_file("conf/app.cfg") is True


def test_is_code_file_ini(strategy):
    assert strategy.is_code_file("settings.ini") is True


def test_is_code_file_txt(strategy):
    assert strategy.is_code_file("CHANGELOG.txt") is True


def test_is_code_file_dockerfile(strategy):
    assert strategy.is_code_file("Dockerfile") is True


def test_is_code_file_dockerfile_in_subdir(strategy):
    assert strategy.is_code_file("docker/Dockerfile") is True


def test_is_code_file_makefile(strategy):
    assert strategy.is_code_file("Makefile") is True


# --- is_code_file：不应算作代码文件 ---


def test_is_code_file_binary_not_code(strategy):
    assert strategy.is_code_file("assets/logo.png") is False


def test_is_code_file_lock_not_code(strategy):
    assert strategy.is_code_file("poetry.lock") is False


def test_is_code_file_unknown_extension_not_code(strategy):
    assert strategy.is_code_file("data.bin") is False


def test_source_type_does_not_depend_on_previously_filtered_path(strategy):
    assert strategy.is_code_file("vendor/package.js")
    assert strategy.is_code_file("dist/settings.yaml")
