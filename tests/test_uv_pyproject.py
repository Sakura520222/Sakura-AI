"""uv 项目清单契约 / uv project manifest contracts.

校验根 pyproject.toml 的依赖与 requirements.txt 逐条同步、Python 版本约束一致,
以及 uv 将根项目作为虚拟应用(不构建、不安装)。
Verifies that the root pyproject.toml dependencies stay line-by-line in sync with
requirements.txt (the pip/Docker source of truth), that Python version constraints
agree, and that uv treats the root project as a virtual application.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _requirements_entries(filename: str = "requirements.txt") -> list[str]:
    """解析 requirements.txt,剥离行内注释与空行后的需求条目列表。

    Parse requirements.txt into requirement specifiers with inline
    comments and blank lines stripped.
    """
    entries: list[str] = []
    for raw in (ROOT / filename).read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            entries.append(" ".join(line.split()))  # 归一化空白 / normalize whitespace
    return entries


def test_pyproject_dependencies_mirror_requirements_txt() -> None:
    """requirements.txt 与 pyproject dependencies 集合一致(顺序无关)。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert sorted(data["project"]["dependencies"]) == sorted(_requirements_entries())


def test_pyproject_targets_python_314() -> None:
    """requires-python 与 .python-version 必须一致指向 3.14。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["requires-python"] == ">=3.14"
    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.14"


def test_uv_treats_project_as_virtual_application() -> None:
    """根项目为虚拟应用:不构建、不安装,以 python -m backend.main 运行。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["tool"]["uv"]["package"] is False
    assert "build-system" not in data
    assert "scripts" not in data["project"]


def test_dev_group_installs_updater_editable() -> None:
    """dev 组通过 editable path 依赖安装 updater 及其 dev extra。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "sakura-ai-updater[dev]" in data["dependency-groups"]["dev"]
    source = data["tool"]["uv"]["sources"]["sakura-ai-updater"]
    assert source["editable"] is True
    assert source["path"] == "updater"


def test_classic_pip_dev_requirements_match_uv_group() -> None:
    """Both documented development installs provide the same test dependencies."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    group = set(data["dependency-groups"]["dev"])
    group.remove("sakura-ai-updater[dev]")
    assert set(_requirements_entries("requirements-dev.txt")) == {
        "-r requirements.txt",
        "-e ./updater[dev]",
        *group,
    }


def test_uv_lock_declares_supported_environments() -> None:
    """锁文件显式限定 Windows、Linux 与 Apple Silicon macOS 平台范围。

    Intel Mac / macOS <=13 不在覆盖内:上游 onnxruntime 未发布对应
    Python 3.14 wheel(且无 sdist),pip 方式同样不可用。
    """
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    environments = data["tool"]["uv"]["environments"]
    assert "sys_platform == 'linux'" in environments
    assert "sys_platform == 'win32'" in environments
    assert "sys_platform == 'darwin' and platform_machine == 'arm64'" in environments

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    for field in ("resolution-markers", "supported-markers"):
        markers = lock[field]
        assert "sys_platform == 'linux'" in markers
        assert "sys_platform == 'win32'" in markers
        assert "platform_machine == 'arm64' and sys_platform == 'darwin'" in markers
    assert not any(
        "x86_64' and sys_platform == 'darwin'" in e
        or "darwin' and platform_machine == 'x86_64'" in e
        for e in environments
    )


def test_development_guide_installs_updater_for_pip_tests() -> None:
    """文档站的 pip 开发入口须同时安装 updater 与测试驱动。

    根测试套件递归收集 updater/tests 并导入 src layout 的
    sakura_ai_updater；requirements-dev.txt 包含其 editable 安装。
    """
    guide = (ROOT / "docs" / "development.md").read_text(encoding="utf-8")
    assert "python -m pip install -r requirements-dev.txt" in guide
    assert "updater[dev]" in guide

    for name, fragment in (("README.md", ""), ("README_EN.md", "#english-summary")):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert f"](https://sakura-ai.pyabunny.com/development{fragment})" in text
