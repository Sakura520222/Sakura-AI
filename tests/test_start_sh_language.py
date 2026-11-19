"""User-facing language and terminal behavior of the standalone launcher."""

from __future__ import annotations

import errno
import os
import select
import stat
import subprocess
import time
from pathlib import Path

from tests.platform_support import posix_bash

ROOT = Path(__file__).parents[1]


def launcher_env(config_home: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("CI", "NO_COLOR", "SAKURA_START_LANG", "_START_SH_SOURCED"):
        env.pop(key, None)
    env.update(
        TERM="xterm-256color",
        XDG_CONFIG_HOME=str(config_home),
        SAKURA_INSTALL_ROOT=str(ROOT),
    )
    return env


def run_in_terminal(
    args: list[str], env: dict[str, str], answers: bytes = b""
) -> tuple[int, str]:
    bash = posix_bash()
    import pty

    pid, terminal = pty.fork()
    if pid == 0:
        try:
            os.chdir(ROOT)
            os.execve(bash, [bash, *args], env)
        finally:
            os._exit(127)

    output = bytearray()
    deadline = time.monotonic() + 12
    try:
        if answers:
            os.write(terminal, answers)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([terminal], [], [], remaining)[0]:
                raise TimeoutError("launcher did not exit")
            try:
                chunk = os.read(terminal, 8192)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            output.extend(chunk)
    except BaseException:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
        raise
    finally:
        os.close(terminal)

    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), output.decode("utf-8")


def test_first_terminal_selection_is_saved_and_override_is_ephemeral(tmp_path):
    env = launcher_env(tmp_path)
    preference = tmp_path / "sakura-ai" / "start.language"
    args = ["./start.sh", "--unknown-option"]

    code, output = run_in_terminal(args, env, b"3\n2\n")
    assert code == 1
    assert "Choose your language" in output
    assert "Enter 1 or 2" in output
    assert "Unknown option: --unknown-option" in output
    assert "\x1b[35m" in output and "\x1b[36m" in output
    assert preference.read_text() == "en\n"
    assert stat.S_IMODE(preference.stat().st_mode) == 0o600

    code, output = run_in_terminal(args, env)
    assert code == 1
    assert "Choose your language" not in output
    assert "Unknown option: --unknown-option" in output

    result = subprocess.run(
        [posix_bash(), "./start.sh", "--help"],
        cwd=ROOT,
        env={**env, "SAKURA_START_LANG": "zh-CN"},
        capture_output=True,
        check=True,
    )
    assert "语言与颜色" in result.stdout.decode("utf-8")
    assert b"\x1b" not in result.stdout
    assert preference.read_text() == "en\n"


def test_piped_installer_reads_the_choice_from_its_controlling_terminal(tmp_path):
    args = [
        "-c",
        """export _START_SH_SOURCED=1
source ./start.sh
_START_SH_PIPED=1
configure_startup_language </dev/null
printf 'selected=%s\n' "$UI_LANGUAGE"
""",
    ]
    result, output = run_in_terminal(args, launcher_env(tmp_path), b"2\n")
    assert result == 0
    assert "Choose your language" in output
    assert "selected=en" in output
    assert (tmp_path / "sakura-ai" / "start.language").read_text() == "en\n"


def test_ci_skips_language_selection_and_no_color_preserves_selection(tmp_path):
    env = launcher_env(tmp_path)
    args = ["./start.sh", "--unknown-option"]
    code, output = run_in_terminal(args, {**env, "CI": "1"})
    assert code == 1
    assert "Choose your language" not in output
    assert not (tmp_path / "sakura-ai").exists()

    code, output = run_in_terminal(args, {**env, "NO_COLOR": "1"}, b"1\n")
    assert code == 1
    assert "Choose your language" in output
    assert "未知参数" in output
    assert "\x1b" not in output


def test_no_color_disables_native_docker_pull_progress(tmp_path):
    command = """
export _START_SH_SOURCED=1
source ./start.sh
docker() { printf '%s\n' "$*"; }
COMPOSE='docker compose'
compose_pull_with_native_progress
docker_pull_native_progress 'sakura-ai:test'
"""
    result = subprocess.run(
        [posix_bash(), "-c", command],
        cwd=ROOT,
        env={**launcher_env(tmp_path), "NO_COLOR": "1"},
        capture_output=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        b"compose --ansi never pull",
        b"pull sakura-ai:test",
    ]


def test_setup_token_is_only_read_and_shown_on_terminal(tmp_path):
    bash = posix_bash()
    probe = tmp_path / "token-read"
    env = {
        **launcher_env(tmp_path),
        "PROBE_FILE": str(probe),
        "SAKURA_START_LANG": "en",
    }
    command = """
export _START_SH_SOURCED=1
source ./start.sh
current_setup_token() {
    printf 'called\n' > "$PROBE_FILE"
    printf '%043d\n' 0
}
show_current_setup_token
"""
    result = subprocess.run(
        [bash, "-x", "-c", command],
        cwd=ROOT,
        env=env,
        capture_output=True,
        check=True,
    )
    assert b"0" * 43 not in result.stdout + result.stderr
    assert not probe.exists()

    code, output = run_in_terminal(["-x", "-c", command], env)
    assert code == 0
    assert output.count("0" * 43) == 1
    assert "Keep the Setup Token private" in output
    assert probe.exists()
