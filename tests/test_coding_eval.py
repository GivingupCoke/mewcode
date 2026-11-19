"""Offline contracts for the coding benchmark adapter. No model calls or Docker."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from evals.coding import benchmark as bench


def rows(count=8):
    return [
        {
            "instance_id": f"example__repo-{i}",
            "repo": "example/repo",
            "base_commit": "a" * 40,
            "problem_statement": f"Fix issue {i} with a regression test.",
            "patch": "SECRET_SOLUTION",
            "test_patch": "SECRET_ACCEPTANCE_TEST",
            "hints_text": "SECRET_HINT",
            "FAIL_TO_PASS": ["hidden_test"],
            "PASS_TO_PASS": ["existing_test"],
        }
        for i in range(count)
    ]


@pytest.fixture
def prepared(tmp_path):
    source = tmp_path / "dataset.jsonl"
    source.write_text("".join(json.dumps(row) + "\n" for row in rows()))
    code = tmp_path / "source"
    (code / "mewcode").mkdir(parents=True)
    (code / "mewcode" / "__init__.py").write_text("# fixture\n")
    (code / "pyproject.toml").write_text("# fixture\n")
    (code / "uv.lock").write_text("# fixture\n")
    target = tmp_path / "prepared"
    bench.prepare(
        source,
        target,
        source_root=code,
        revision="b" * 40,
        debug_count=2,
        test_count=4,
        seed=42,
    )
    return target


def test_prepare_selects_disjoint_reproducible_tasks(prepared, tmp_path):
    manifest = bench.load_manifest(prepared)
    assert len(manifest["tasks"]) == 6
    assert len({task["instance_id"] for task in manifest["tasks"]}) == 6
    assert [task["split"] for task in manifest["tasks"]].count("debug") == 2
    assert len(list(bench.selected(manifest, "test"))) == 4
    second = tmp_path / "second"
    bench.prepare(
        tmp_path / "dataset.jsonl",
        second,
        source_root=tmp_path / "source",
        revision="b" * 40,
        debug_count=2,
        test_count=4,
        seed=42,
    )
    assert bench.load_manifest(second)["tasks"] == manifest["tasks"]


def test_agent_inputs_and_build_context_exclude_answers(prepared):
    manifest = bench.load_manifest(prepared)
    assert "SECRET" not in json.dumps(manifest)
    for path in (prepared / "tasks").glob("*/prompt.txt"):
        assert "SECRET" not in path.read_text()
    assert "SECRET_SOLUTION" in (prepared / "evaluation.jsonl").read_text()
    assert not (prepared / "build" / "evaluation.jsonl").exists()
    assert not (prepared / "build" / "tasks").exists()


def test_preparation_refuses_overwrite(prepared, tmp_path):
    with pytest.raises(FileExistsError):
        bench.prepare(
            tmp_path / "dataset.jsonl",
            prepared,
            source_root=tmp_path / "source",
            revision="b" * 40,
            debug_count=2,
            test_count=4,
            seed=42,
        )


def test_prepare_cli_freezes_the_same_tasks(prepared, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bench, "SOURCE_ROOT", tmp_path / "source")
    output = tmp_path / "cli-prepared"
    assert (
        bench.main(
            [
                "prepare",
                "--input",
                str(tmp_path / "dataset.jsonl"),
                "--output",
                str(output),
                "--revision",
                "b" * 40,
                "--debug-count",
                "2",
                "--test-count",
                "4",
                "--seed",
                "42",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"prepared": str(output), "tasks": 6}
    assert (
        bench.load_manifest(output)["tasks"] == bench.load_manifest(prepared)["tasks"]
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("instance_id", "../../escape"),
        ("base_commit", "main; touch bad"),
        ("image", "image --privileged"),
        ("problem_statement", ""),
    ],
)
def test_rejects_bad_task_metadata(tmp_path, field, value):
    row = rows(1)[0]
    row[field] = value
    with pytest.raises(ValueError):
        bench.public_task(row, "debug")


def test_duplicate_ids_rejected_before_writing(tmp_path):
    source = tmp_path / "duplicate.jsonl"
    source.write_text("\n".join(json.dumps(row) for row in rows(1) * 2))
    target = tmp_path / "out"
    with pytest.raises(ValueError, match="duplicate"):
        bench.prepare(
            source,
            target,
            source_root=tmp_path,
            revision="b" * 40,
            debug_count=1,
            test_count=1,
            seed=42,
        )
    assert not target.exists()


def test_dry_run_cli_never_starts_process(prepared, tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("dry run executed a process")

    monkeypatch.setattr(bench.subprocess, "run", unexpected)
    output = tmp_path / "run"
    assert (
        bench.main(["run", "--prepared", str(prepared), "--output", str(output)]) == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["execute"] is False
    assert len(plan["tasks"]) == 2
    assert not output.exists()


def test_grading_is_preview_only_and_uses_frozen_dataset(
    prepared, tmp_path, monkeypatch, capsys
):
    def unexpected(*args, **kwargs):
        pytest.fail("grade preview executed a process")

    monkeypatch.setattr(bench.subprocess, "run", unexpected)
    predictions = tmp_path / "predictions.jsonl"
    predictions.write_text("")
    assert (
        bench.main(
            [
                "grade",
                "--prepared",
                str(prepared),
                "--predictions",
                str(predictions),
                "--split",
                "test",
                "--run-id",
                "offline-preview",
            ]
        )
        == 0
    )
    command = json.loads(capsys.readouterr().out)["command"]
    assert str(prepared / "evaluation.jsonl") in command
    assert "swebench.harness.run_evaluation" in command
    assert len(command[command.index("--instance_ids") + 1 :]) == 4


def test_patch_includes_new_deleted_staged_and_committed_files(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Fixture")
    (tmp_path / "old.py").write_text("old = 1\n")
    (tmp_path / "gone.py").write_text("gone = 1\n")
    git("add", ".")
    git("commit", "-qm", "base")
    tree = git("write-tree")
    (tmp_path / "old.py").write_text("old = 2\n")
    git("add", ".")
    git("commit", "-qm", "agent committed a fix")
    (tmp_path / "gone.py").unlink()
    (tmp_path / "new.py").write_text("new = 1\n")
    (tmp_path / ".mewcode").mkdir()
    (tmp_path / ".mewcode" / "private.json").write_text("private state")
    patch = subprocess.check_output(
        ["bash", "-c", bench.patch_script(tree)], cwd=tmp_path, text=True
    )
    assert "+old = 2" in patch
    assert "new file mode" in patch
    assert "deleted file mode" in patch
    assert "private" not in patch


def test_parse_partial_events_preserves_usage_and_missing_end(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "model_call",
                "input_tokens": 12,
                "cache_read_tokens": 3,
                "output_tokens": 2,
            }
        )
        + "\n"
        '{"type": "unfinished"'
    )
    record = bench.event_metrics(path)
    assert record["model_calls"] == 1
    assert record["usage"]["input_tokens"] == 12
    assert record["run_end_present"] is False
    assert record["usage_scope"] == "main_agent_only"


def test_missing_events_are_unknown_not_zero(tmp_path):
    assert bench.event_metrics(tmp_path / "missing")["usage"] is None


def test_summarize_keeps_failures_and_does_not_claim_resolved():
    summary = bench.summarize(
        [
            {"instance_id": "a", "status": "completed", "patch": "fix"},
            {"instance_id": "b", "status": "timeout", "patch": ""},
            {"instance_id": "c", "status": "environment_error", "patch": ""},
        ]
    )
    assert summary["tasks"] == 3
    assert summary["statuses"]["timeout"] == 1
    assert summary["resolved"] is None


def test_summary_keeps_planned_denominator_after_interruption():
    summary = bench.summarize(
        [
            {"instance_id": "a", "status": "completed", "patch": "fix"},
        ],
        planned_tasks=30,
    )
    assert summary["planned_tasks"] == 30
    assert summary["unattempted_tasks"] == 29
    assert summary["run_complete"] is False


@pytest.mark.parametrize(
    "name", ["evaluation.jsonl", "tasks/example__repo-3/prompt.txt"]
)
def test_frozen_inputs_reject_edits(prepared, name):
    path = prepared / name
    if not path.exists():
        path = next((prepared / "tasks").glob("*/prompt.txt"))
    path.write_text(path.read_text() + "modified")
    with pytest.raises(ValueError, match="modified"):
        bench.load_manifest(prepared)


@pytest.mark.parametrize(
    "mode,status",
    [
        ("success", "completed"),
        ("timeout", "timeout"),
        ("error", "agent_error"),
        ("setup_error", "environment_error"),
        ("truncated_log", "event_log_error"),
        ("cleanup_error", "completed"),
    ],
)
def test_container_execution_exports_results_and_cleans_up(
    prepared, tmp_path, monkeypatch, mode, status
):
    task = bench.load_manifest(prepared)["tasks"][0]
    output = tmp_path / "run"
    output.mkdir()
    providers = tmp_path / "providers.yaml"
    providers.write_text("fixture, never read by a real model")
    commands = []

    def fake_docker(command, **kwargs):
        commands.append(command)
        if command[1] == "rm" and mode == "cleanup_error":
            return subprocess.CompletedProcess(command, 1)
        if "runpy.run_module('mewcode',run_name='__main__')" in command[-1]:
            assert command[:2] == ["docker", "exec"]
            assert "bypassPermissions" in command[-1]
            if mode == "timeout":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 1 if mode == "error" else 0)
        if command[1] == "exec" and "git write-tree" in command[-1]:
            if mode == "setup_error":
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0, stdout="c" * 40 + "\n")
        if command[1] == "exec" and "source /root/.bashrc" in command[-1]:
            return subprocess.CompletedProcess(
                command, 0, stdout="/opt/miniconda3/envs/testbed/bin:/usr/bin"
            )
        if command[1] == "exec" and "git diff --binary" in command[-1]:
            return subprocess.CompletedProcess(
                command, 0, stdout="diff --git a/a.py b/a.py\n"
            )
        if command[1] == "cp" and command[2].endswith(":/tmp/mewcode-events.jsonl"):
            if mode == "truncated_log":
                Path(command[3]).write_bytes(
                    b'{"type":"model_call","input_tokens":12}\n'
                    b'{"type":"error","message":"\xe4\xb8'
                )
            else:
                Path(command[3]).write_text(
                    json.dumps(
                        {
                            "type": "run_end",
                            "status": "ok",
                            "usage": {"input_tokens": 10},
                        }
                    )
                    + "\n"
                )
        return subprocess.CompletedProcess(command, 0, stdout="")

    monkeypatch.setattr(bench.subprocess, "run", fake_docker)
    record = bench.run_task(
        task,
        prepared,
        output,
        providers=providers,
        image="fixture",
        timeout=10,
        max_calls=3,
    )
    assert record["status"] == status
    assert any(command[1:3] == ["rm", "-f"] for command in commands)
    run = next(c for c in commands if c[1] == "run")
    assert "--cpus" not in run
    assert ["--memory", "4g"] == run[run.index("--memory") : run.index("--memory") + 2]
    launch = next(c for c in commands if "runpy.run_module" in c[-1]) if mode != "setup_error" else None
    if launch is not None:
        assert launch[launch.index("--env") + 1] == (
            "PATH=/opt/miniconda3/envs/testbed/bin:/usr/bin"
        )
    if mode == "timeout":
        stop = next(i for i, c in enumerate(commands) if c[1] == "stop")
        start = next(i for i, c in enumerate(commands) if c[1] == "start")
        export = next(
            i for i, c in enumerate(commands) if "git diff --binary" in c[-1]
        )
        assert stop < start < export
        # Edits made before the deadline are still graded.
        assert record["patch"].startswith("diff --git")
    if mode == "success":
        assert record["patch"].startswith("diff --git")
    if mode == "truncated_log":
        assert record["usage"]["input_tokens"] == 12
        assert record["partial_event_log"] is True
    if mode == "cleanup_error":
        assert "removal failed" in record["cleanup_error"]
        assert bench.summarize([record])["cleanup_errors"] == 1
    assert (output / task["instance_id"] / "record.json").exists()
    assert not any("evaluation.jsonl" in str(command) for command in commands)


@pytest.mark.parametrize(
    "filename",
    [
        "generated.py",
        "generated name.py",
        "generated\nname.py",
        "generated[1].py",
        "-generated.py",
    ],
)
def test_container_baseline_preserves_tracked_ignored_files(
    prepared, tmp_path, monkeypatch, filename
):
    repository = tmp_path / "repository"
    repository.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    real_run = subprocess.run

    def git(*args):
        return real_run(
            ["git", *args], cwd=repository, text=True, capture_output=True, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Fixture")
    (repository / ".gitignore").write_text("*.py\n")
    (repository / filename).write_text("value = 1\n")
    git("add", ".gitignore")
    git("add", "-f", "--", filename)
    git("commit", "-qm", "base")
    task = dict(
        bench.load_manifest(prepared)["tasks"][0], base_commit=git("rev-parse", "HEAD")
    )
    output = tmp_path / "run"
    output.mkdir()

    def fake_docker(command, **kwargs):
        if command[1] == "exec" and "git write-tree" in command[-1]:
            return real_run(
                ["bash", "-c", command[-1]],
                cwd=repository,
                text=True,
                capture_output=True,
                check=True,
            )
        if command[1] == "exec" and "source /root/.bashrc" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout="/usr/bin")
        if "runpy.run_module('mewcode',run_name='__main__')" in command[-1]:
            (repository / filename).write_text("value = 2\n")
        if command[1] == "exec" and "git diff --binary" in command[-1]:
            return real_run(
                ["bash", "-c", command[-1]],
                cwd=repository,
                text=True,
                capture_output=True,
                check=True,
            )
        if command[1] == "cp" and command[2].endswith(":/tmp/mewcode-events.jsonl"):
            Path(command[3]).write_text('{"type":"run_end","status":"ok"}\n')
        return subprocess.CompletedProcess(command, 0, stdout="")

    monkeypatch.setattr(bench.subprocess, "run", fake_docker)
    record = bench.run_task(
        task,
        prepared,
        output,
        providers=tmp_path / "provider",
        image="fixture",
        timeout=10,
        max_calls=3,
    )
    assert record["status"] == "completed"
    assert "-value = 1" in record["patch"]
    assert "+value = 2" in record["patch"]


@pytest.mark.parametrize(
    "statuses,cleanup_errors,exit_code",
    [
        ({"completed": 2}, 0, 0),
        ({"completed": 2}, 1, 1),
        ({"environment_error": 1}, 0, 1),
        ({"event_log_error": 1}, 0, 1),
        ({"cancelled": 1}, 0, 130),
    ],
)
def test_run_cli_reports_execution_failures(
    prepared, tmp_path, monkeypatch, statuses, cleanup_errors, exit_code
):
    monkeypatch.setattr(
        bench,
        "run",
        lambda *args, **kwargs: {
            "statuses": statuses,
            "cleanup_errors": cleanup_errors,
        },
    )
    assert (
        bench.main(
            [
                "run",
                "--prepared",
                str(prepared),
                "--output",
                str(tmp_path / "run"),
                "--providers",
                str(tmp_path / "provider"),
                "--execute",
            ]
        )
        == exit_code
    )


def test_batch_keeps_build_failures_in_predictions(prepared, tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "check_runtime", lambda path: {"model": "fixture"})

    def failed_build(command, **kwargs):
        assert command[:2] == ["docker", "build"]
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(bench.subprocess, "run", failed_build)
    output = tmp_path / "run"
    summary = bench.run(
        prepared,
        output,
        split="debug",
        providers=tmp_path / "provider",
        timeout=1,
        max_calls=1,
    )
    predictions = [
        json.loads(line)
        for line in (output / "predictions.jsonl").read_text().splitlines()
    ]
    assert len(predictions) == 2
    assert summary["statuses"] == {"environment_error": 2}
    assert all(row["model_patch"] == "" for row in predictions)
    assert summary["resolved"] is None


def test_batch_cancellation_retains_record_and_remaining_count(
    prepared, tmp_path, monkeypatch
):
    monkeypatch.setattr(bench, "check_runtime", lambda path: {"model": "fixture"})

    def cancelled(command, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(bench.subprocess, "run", cancelled)
    output = tmp_path / "run"
    summary = bench.run(
        prepared,
        output,
        split="debug",
        providers=tmp_path / "provider",
        timeout=1,
        max_calls=1,
    )
    assert summary["statuses"] == {"cancelled": 1}
    assert summary["planned_tasks"] == 2
    assert summary["unattempted_tasks"] == 1
    assert summary["run_complete"] is False
    assert len((output / "predictions.jsonl").read_text().splitlines()) == 1


def test_container_session_log_is_collected_before_removal(prepared, tmp_path, monkeypatch):
    task = bench.load_manifest(prepared)["tasks"][0]
    output = tmp_path / "run"
    output.mkdir()
    providers = tmp_path / "providers.yaml"
    providers.write_text("fixture, never read by a real model")
    order = []

    def fake_docker(command, **kwargs):
        if command[1] == "exec" and "git write-tree" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout="c" * 40 + "\n")
        if command[1] == "cp" and command[2].endswith(":/testbed/.mewcode/sessions"):
            order.append("sessions")
            target = Path(command[3])
            target.mkdir()
            (target / "session_x.meta").write_text("{}")
            (target / "session_x.jsonl").write_text('{"type": "user", "content": "fix it"}\n')
        elif command[1] == "cp":
            Path(command[3]).write_text(json.dumps({"type": "run_end", "status": "ok"}) + "\n")
        elif command[1] == "rm":
            order.append("rm")
        return subprocess.CompletedProcess(command, 0, stdout="")

    monkeypatch.setattr(bench.subprocess, "run", fake_docker)
    record = bench.run_task(
        task, prepared, output, providers=providers, image="fixture", timeout=10, max_calls=3
    )

    directory = output / task["instance_id"]
    assert order == ["sessions", "rm"]
    assert record["session_log"] == "session.jsonl"
    assert "fix it" in (directory / "session.jsonl").read_text()
    assert not (directory / "sessions").exists()


def _minimal_docker(commands, *, restart_fails=False):
    def fake_docker(command, **kwargs):
        commands.append(command)
        if command[1] == "start" and restart_fails:
            raise subprocess.CalledProcessError(1, command)
        if "runpy.run_module('mewcode',run_name='__main__')" in command[-1]:
            if restart_fails:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 0)
        if command[1] == "exec" and "git write-tree" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout="c" * 40 + "\n")
        if command[1] == "exec" and "source /root/.bashrc" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout="/testbed/bin")
        if command[1] == "cp" and command[2].endswith(":/tmp/mewcode-events.jsonl"):
            Path(command[3]).write_text('{"type":"run_end","status":"ok"}\n')
        return subprocess.CompletedProcess(command, 0, stdout="")

    return fake_docker


@pytest.mark.parametrize(
    "max_calls,expected",
    [(None, "shell_dialect: bash\n"), (7, "max_iterations: 7\nshell_dialect: bash\n")],
)
def test_model_calls_are_uncapped_unless_requested(
    prepared, tmp_path, monkeypatch, max_calls, expected
):
    task = bench.load_manifest(prepared)["tasks"][0]
    output = tmp_path / "run"
    output.mkdir()
    monkeypatch.setattr(bench.subprocess, "run", _minimal_docker([]))
    bench.run_task(
        task, prepared, output, providers=tmp_path / "p", image="fixture",
        timeout=10, max_calls=max_calls,
    )
    config = output / task["instance_id"] / "config.yaml"
    assert config.read_text() == expected


def test_failed_restart_after_timeout_is_still_a_timeout(prepared, tmp_path, monkeypatch):
    task = bench.load_manifest(prepared)["tasks"][0]
    output = tmp_path / "run"
    output.mkdir()
    commands = []
    monkeypatch.setattr(
        bench.subprocess, "run", _minimal_docker(commands, restart_fails=True)
    )
    record = bench.run_task(
        task, prepared, output, providers=tmp_path / "p", image="fixture",
        timeout=10, max_calls=None,
    )
    assert record["status"] == "timeout"
    assert record["patch"] == ""
    assert any(command[1:3] == ["rm", "-f"] for command in commands)


def test_run_defaults_are_an_hour_fuse_and_no_call_cap() -> None:
    args = bench._build_parser().parse_args(
        ["run", "--prepared", "x", "--output", "y"]
    )
    assert args.timeout == 3600
    assert args.max_model_calls is None


# --- running tasks in parallel ----------------------------------------------


def _agent_container(command) -> str | None:
    """The container name of the MewCode launch inside ``docker exec``."""
    if command[1] == "exec" and "runpy.run_module('mewcode',run_name='__main__')" in command[-1]:
        return command[command.index("/opt/mewcode-src/.venv/bin/python") - 1]
    return None


def test_parallel_run_attempts_every_task_once(prepared, tmp_path, monkeypatch):
    import threading
    import time as clock

    monkeypatch.setattr(bench, "check_runtime", lambda path: {"model": "fixture"})
    commands = []
    minimal = _minimal_docker(commands)
    lock = threading.Lock()
    running = {"now": 0, "most": 0}

    def fake_docker(command, **kwargs):
        if _agent_container(command):
            with lock:
                running["now"] += 1
                running["most"] = max(running["most"], running["now"])
            clock.sleep(0.2)
            with lock:
                running["now"] -= 1
        return minimal(command, **kwargs)

    monkeypatch.setattr(bench.subprocess, "run", fake_docker)
    output = tmp_path / "run"
    summary = bench.run(
        prepared, output, split="test", providers=tmp_path / "p",
        timeout=10, max_calls=None, workers=3,
    )

    predictions = [
        json.loads(line) for line in (output / "predictions.jsonl").read_text().splitlines()
    ]
    planned = [task["instance_id"] for task in bench.load_manifest(prepared)["tasks"]
               if task["split"] == "test"]
    assert sorted(row["instance_id"] for row in predictions) == sorted(planned)
    assert summary["statuses"] == {"completed": 4}
    assert summary["run_complete"] is True
    assert 1 < running["most"] <= 3
    assert json.loads((output / "settings.json").read_text())["workers"] == 3


def test_parallel_cancellation_stops_running_containers(prepared, tmp_path, monkeypatch):
    import os
    import signal
    import threading

    monkeypatch.setattr(bench, "check_runtime", lambda path: {"model": "fixture"})
    commands = []
    minimal = _minimal_docker(commands)
    lock = threading.Lock()
    stopped: dict[str, threading.Event] = {}
    started = []

    def fake_docker(command, **kwargs):
        name = _agent_container(command)
        if name:
            with lock:
                event = stopped.setdefault(name, threading.Event())
                started.append(name)
                if len(started) == 2:
                    # Ctrl-C goes to the whole process while both agents run.
                    os.kill(os.getpid(), signal.SIGINT)
            event.wait(10)
            commands.append(command)
            return subprocess.CompletedProcess(command, 137)
        if command[1] == "stop":
            with lock:
                stopped.setdefault(command[-1], threading.Event()).set()
        return minimal(command, **kwargs)

    monkeypatch.setattr(bench.subprocess, "run", fake_docker)
    output = tmp_path / "run"
    # The SIGINT above has to reach the runner as Ctrl-C. A process started
    # in the background by a non-interactive shell inherits SIGINT ignored,
    # and Python keeps it ignored; the test then failed there.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        summary = bench.run(
            prepared, output, split="test", providers=tmp_path / "p",
            timeout=60, max_calls=None, workers=2,
        )
    finally:
        signal.signal(signal.SIGINT, previous)

    assert len(started) == 2
    assert all(stopped[name].is_set() for name in started)
    assert summary["statuses"] == {"cancelled": 2}
    assert summary["unattempted_tasks"] == 2
    assert summary["run_complete"] is False
    started_runs = [c for c in commands if c[1] == "run"]
    assert len(started_runs) == 2
    assert len((output / "predictions.jsonl").read_text().splitlines()) == 2
    # Each cancelled container was still cleaned up.
    removed = {c[-1] for c in commands if c[1:3] == ["rm", "-f"]}
    assert set(started) <= removed



def test_cancellation_while_tasks_are_still_being_submitted(prepared, tmp_path, monkeypatch):
    # Ctrl-C reached the main thread while it was still queueing tasks
    # (flaked the test above once on a loaded machine): the running containers
    # were never stopped and the queued tasks still started.
    import threading

    monkeypatch.setattr(bench, "check_runtime", lambda path: {"model": "fixture"})
    commands = []
    minimal = _minimal_docker(commands)
    lock = threading.Lock()
    stopped: dict[str, threading.Event] = {}
    started = []
    both_running = threading.Event()

    def fake_docker(command, **kwargs):
        name = _agent_container(command)
        if name:
            with lock:
                event = stopped.setdefault(name, threading.Event())
                started.append(name)
                if len(started) == 2:
                    both_running.set()
            event.wait(10)
            commands.append(command)
            return subprocess.CompletedProcess(command, 137)
        if command[1] == "stop":
            with lock:
                stopped.setdefault(command[-1], threading.Event()).set()
        return minimal(command, **kwargs)

    class InterruptedPool(bench.ThreadPoolExecutor):
        submitted = 0

        def submit(self, fn, /, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            InterruptedPool.submitted += 1
            if InterruptedPool.submitted == 4:
                # The signal handler runs right after the last task is
                # queued, before its future is even recorded.
                both_running.wait(10)
                raise KeyboardInterrupt
            return future

    monkeypatch.setattr(bench.subprocess, "run", fake_docker)
    monkeypatch.setattr(bench, "ThreadPoolExecutor", InterruptedPool)
    output = tmp_path / "run"
    try:
        summary = bench.run(
            prepared, output, split="test", providers=tmp_path / "p",
            timeout=60, max_calls=None, workers=2,
        )
    except KeyboardInterrupt:
        # Uncaught, it would also stop the whole pytest session.
        pytest.fail("Ctrl-C while tasks were being submitted escaped the parallel runner")

    assert len(started) == 2
    assert all(stopped[name].is_set() for name in started)
    assert summary["statuses"] == {"cancelled": 2}
    assert summary["unattempted_tasks"] == 2
    assert summary["run_complete"] is False
    removed = {c[-1] for c in commands if c[1:3] == ["rm", "-f"]}
    assert set(started) <= removed


@pytest.mark.parametrize("workers", ["1", "2"])
def test_sigterm_cancels_a_run_like_ctrl_c(prepared, tmp_path, monkeypatch, capsys, workers):
    # ``kill`` ends a run in the background, where Ctrl-C cannot reach it.
    # SIGTERM used to end Python at once, leaving every running container
    # (an endless sleep) behind; it now goes through the Ctrl-C cleanup.
    import os
    import signal
    import threading

    monkeypatch.setattr(bench, "check_runtime", lambda path: {"model": "fixture"})
    commands = []
    minimal = _minimal_docker(commands)
    lock = threading.Lock()
    stopped: dict[str, threading.Event] = {}
    started = []
    expected = int(workers)
    unhandled = threading.Event()

    def fake_docker(command, **kwargs):
        name = _agent_container(command)
        if name:
            with lock:
                event = stopped.setdefault(name, threading.Event())
                started.append(name)
                if len(started) == expected:
                    if signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
                        # Sending it would end the test process itself.
                        unhandled.set()
                    else:
                        os.kill(os.getpid(), signal.SIGTERM)
            if unhandled.is_set():
                commands.append(command)
                return subprocess.CompletedProcess(command, 0)
            # A serial run is interrupted in this very call, as with Ctrl-C.
            event.wait(10)
            commands.append(command)
            return subprocess.CompletedProcess(command, 137)
        if command[1] == "stop":
            with lock:
                stopped.setdefault(command[-1], threading.Event()).set()
        return minimal(command, **kwargs)

    monkeypatch.setattr(bench.subprocess, "run", fake_docker)
    before = signal.getsignal(signal.SIGTERM)
    output = tmp_path / "run"
    code = bench.main([
        "run", "--prepared", str(prepared), "--output", str(output), "--split", "test",
        "--providers", str(tmp_path / "p"), "--execute", "--workers", workers,
    ])

    assert not unhandled.is_set(), "the run executes without a SIGTERM handler"
    assert code == 130
    assert len(started) == expected
    summary = json.loads(capsys.readouterr().out)
    assert summary["statuses"] == {"cancelled": expected}
    assert summary["run_complete"] is False
    removed = {c[-1] for c in commands if c[1:3] == ["rm", "-f"]}
    assert set(started) <= removed
    # The handler is only in place while the run executes.
    assert signal.getsignal(signal.SIGTERM) is before


def test_workers_must_be_positive(prepared, tmp_path, capsys):
    assert bench.main([
        "run", "--prepared", str(prepared), "--output", str(tmp_path / "run"),
        "--workers", "0",
    ]) == 1
    assert "workers must be positive" in capsys.readouterr().err
    with pytest.raises(ValueError, match="workers"):
        bench.run(
            prepared, tmp_path / "direct", split="debug", providers=tmp_path / "p",
            timeout=1, max_calls=None, workers=0,
        )
    assert bench._build_parser().parse_args(
        ["run", "--prepared", "x", "--output", "y"]
    ).workers == 1
