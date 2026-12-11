"""本机翻译服务探测: 全部用假 PATH、假目录、假进程, 不碰真实系统."""

from pathlib import Path

from amane.llm.service_detect import MODELS_HINT, DetectSource, detect_local_service


def touch(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return str(path)


def run(port: int | None = 11434, *, environ: dict[str, str] | None = None, **kw):
    kw.setdefault("which", lambda _name: None)
    kw.setdefault("listener", lambda _port: None)
    kw.setdefault("exe_of", lambda _pid: None)
    kw.setdefault("proc_env", lambda _pid: {})
    kw.setdefault("user_env", lambda _name: None)
    return detect_local_service(port, environ=environ or {}, **kw)


def test_listening_process_comes_first_then_path_then_install_dir(tmp_path: Path) -> None:
    live = touch(tmp_path / "live" / "ollama.exe")
    on_path = touch(tmp_path / "bin" / "ollama.exe")
    local = tmp_path / "local"
    installed = touch(local / "Programs" / "Ollama" / "ollama.exe")
    result = run(
        environ={"LOCALAPPDATA": str(local)},
        which=lambda name: on_path if name == "ollama" else None,
        listener=lambda _p: 42,
        exe_of=lambda pid: live if pid == 42 else None,
    )
    assert [(c.path, c.source) for c in result.candidates] == [
        (live, DetectSource.LISTENING),
        (on_path, DetectSource.PATH),
        (installed, DetectSource.INSTALL_DIR),
    ]
    assert result.candidates[0].running and result.best == live and result.kind == "ollama"


def test_install_dirs_come_from_environment_not_a_fixed_user(tmp_path: Path) -> None:
    local = tmp_path / "someone" / "AppData"
    exe = touch(local / "Programs" / "Ollama" / "ollama.exe")
    assert run(environ={"LOCALAPPDATA": str(local)}).best == exe
    assert run(environ={"LOCALAPPDATA": str(tmp_path / "other")}).best is None
    # 用户个人的目录结构不在探测范围内
    touch(tmp_path / "home" / "DevTools" / "ollama" / "ollama.exe")
    assert run(environ={"USERPROFILE": str(tmp_path / "home")}).best is None


def test_missing_files_and_duplicates_are_skipped(tmp_path: Path) -> None:
    exe = touch(tmp_path / "ollama.exe")
    result = run(which=lambda _n: exe, listener=lambda _p: 1, exe_of=lambda _p: exe)
    assert len(result.candidates) == 1
    ghost = run(which=lambda _n: str(tmp_path / "gone.exe"))
    assert ghost.candidates == [] and any("没有找到" in n for n in ghost.notes)


def test_env_hints_from_environment_registry_and_process(tmp_path: Path) -> None:
    result = run(
        environ={"OLLAMA_MODELS": "D:/models", "UNRELATED": "x"},
        user_env=lambda name: "2" if name == "OLLAMA_MAX_LOADED_MODELS" else None,
        listener=lambda _p: 7,
        proc_env=lambda _pid: {"OLLAMA_KEEP_ALIVE": "5m", "SECRET_TOKEN": "nope"},
    )
    assert result.env == {"OLLAMA_MODELS": "D:/models", "OLLAMA_MAX_LOADED_MODELS": "2", "OLLAMA_KEEP_ALIVE": "5m"}
    assert MODELS_HINT not in result.notes


def test_models_hint_when_not_found_and_unreadable_process_is_ignored() -> None:
    def boom(_pid: int) -> dict[str, str]:
        raise PermissionError

    result = run(listener=lambda _p: 7, proc_env=boom)
    assert MODELS_HINT in result.notes


def test_non_ollama_listener_is_listed_but_never_auto_fillable(tmp_path: Path) -> None:
    exe = touch(tmp_path / "vllm.exe")
    other = touch(tmp_path / "bin" / "ollama.exe")
    result = run(port=8000, which=lambda _n: other, listener=lambda _p: 9, exe_of=lambda _p: exe)
    assert [(c.path, c.confirmed) for c in result.candidates] == [(exe, False)] and result.kind is None
    assert result.best is None
    assert run(port=8000).candidates == [] and run(port=None).candidates == []


def test_ollama_port_held_by_other_program_is_not_confirmed(tmp_path: Path) -> None:
    exe = touch(tmp_path / "nginx.exe")
    result = run(port=11434, listener=lambda _p: 9, exe_of=lambda _p: exe)
    assert result.candidates[0].running and not result.candidates[0].confirmed
    assert result.best is None
    real = touch(tmp_path / "bin" / "ollama.exe")
    again = run(
        port=11434, which=lambda n: real if n == "ollama" else None, listener=lambda _p: 9, exe_of=lambda _p: exe
    )
    assert again.best == real  # 确认的候选排在无关进程之后也照样被选中
