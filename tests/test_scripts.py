"""開發與部署腳本：失敗時要說得出來，不能當成成功。aws 用替身，不會碰到真的伺服器。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def run(cwd, *cmd, stdin=None, **env):
    return subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True, env={**os.environ, **env}, timeout=20)


def git(cwd, *args):
    run(cwd, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args).check_returncode()


@pytest.fixture
def project(tmp_path):
    """一個只有 add() 與一個測試的小專案。"""
    files = {
        "src/calc.py": "def add(a, b):\n    return a + b\n",
        "tests/test_calc.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    git(tmp_path, "init", "-q")
    return tmp_path


def mutate(project, new, *args):
    mutants = json.dumps({"m": [["src/calc.py", "    return a + b", new]]})
    return run(project, sys.executable, str(REPO / "scripts/mutate.py"), *args, "-", stdin=mutants)


@pytest.mark.parametrize(
    "new, verdict, code",
    [
        ("    return a - b", "抓到", 0),
        ("    return b + a", "存活", 1),
        ("    return (", "無效", 1),
        ("    while True: pass", "逾時", 1),
    ],
)
def test_mutants_are_judged_by_what_the_tests_did(project, new, verdict, code):
    before = (project / "src/calc.py").read_text()
    r = mutate(project, new, "--timeout", "5")
    assert r.stdout.startswith(verdict) and r.returncode == code, r.stdout + r.stderr
    assert (project / "src/calc.py").read_text() == before


def test_mutants_are_not_judged_when_the_tests_already_fail(project):
    test = project / "tests/test_calc.py"
    test.write_text(test.read_text().replace("== 3", "== 4"))
    r = mutate(project, "    return a - b")
    assert r.returncode == 2 and "抓到" not in r.stdout and "還沒全過" in r.stderr


FAKE_AWS = """#!{python}
import json, os, sys
args, log = sys.argv[1:], os.environ["AWS_LOG"]
if args[:2] == ["ssm", "send-command"]:
    script = "\\n".join(json.loads(args[args.index("--parameters") + 1])["commands"])
    with open(log, "a") as f:
        f.write(json.dumps(script) + "\\n")
    print("cid")
elif args[:2] == ["ssm", "get-command-invocation"]:
    if os.environ.get("AWS_DOWN"):
        sys.exit("ExpiredToken")
    last = json.loads(open(log).read().splitlines()[-1])
    failed = bool(os.environ.get("FAIL_ON")) and os.environ["FAIL_ON"] in last
    print({{"Status": "Failed" if failed else "Success", "StandardOutputContent": "out", "StandardErrorContent": "err"}}[
        args[args.index("--query") + 1]])
"""


@pytest.fixture
def deploy(tmp_path):
    """部署腳本的副本；check.sh 與 bundle.sh 換成什麼都不做的。回傳（執行腳本, 送到伺服器的指令）。"""
    root, log = tmp_path / "repo", tmp_path / "aws.log"
    shutil.copytree(REPO / "deploy", root / "deploy", ignore=shutil.ignore_patterns("remote.env", ".env", "data"))
    (root / "deploy/remote.env").write_text("INSTANCE_ID=i-1\nBUCKET=b\nDOMAIN=example.invalid\n")
    (root / "scripts").mkdir()
    for name, text in {"scripts/check.sh": "", "deploy/bundle.sh": "echo dist/x.tgz\n"}.items():
        (root / name).write_text(f"#!/bin/sh\n{text}")
        (root / name).chmod(0o755)
    git(root, "init", "-q")
    git(root, "add", "-A", "-f")
    git(root, "commit", "-qm", "x")
    aws = tmp_path / "bin/aws"
    aws.parent.mkdir()
    aws.write_text(FAKE_AWS.format(python=sys.executable))
    aws.chmod(0o755)

    def start(script, *args, **env):
        path = f"{aws.parent}{os.pathsep}{os.environ['PATH']}"
        return run(root, f"./deploy/{script}", *args, PATH=path, AWS_LOG=str(log), POLL_SECONDS="0", **env)

    return start, lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_remote_run_shows_output_and_passes_on_failure(deploy):
    start, sent = deploy
    ok = start("remote-run.sh", "echo 'a b'", "docker compose ps")
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, "out\n", "err\n")
    assert sent()[-1].splitlines()[-2:] == ["echo 'a b'", "docker compose ps"]
    failed = start("remote-run.sh", "bad", FAIL_ON="bad")
    assert failed.returncode == 1 and "Failed" in failed.stderr


def test_remote_run_gives_up_when_the_result_cannot_be_read(deploy):
    start, _ = deploy
    r = start("remote-run.sh", "echo", AWS_DOWN="1")
    assert r.returncode == 1 and "ExpiredToken" in r.stderr


def test_remote_run_sends_a_python_file_into_the_bot_container(deploy, tmp_path):
    import base64

    start, sent = deploy
    (tmp_path / "q.py").write_text("print('故事')\n")
    assert start("remote-run.sh", "--python", str(tmp_path / "q.py")).returncode == 0
    _, encoded, *rest = sent()[-1].splitlines()[-1].split()
    assert base64.b64decode(encoded).decode() == "print('故事')\n"
    assert " ".join(rest) == "| base64 -d | docker compose exec -T bot python -"
    assert start("remote-run.sh", "--python", "missing.py").returncode == 2


def test_deploy_backs_up_first(deploy):
    start, sent = deploy
    r = start("remote-deploy.sh")
    assert r.returncode == 0, r.stderr
    backup, install, health = sent()
    assert "line-bot-backup" in backup and "install.sh" in install and "Health" in health


def test_deploy_stops_when_the_backup_fails(deploy):
    start, sent = deploy
    r = start("remote-deploy.sh", FAIL_ON="line-bot-backup")
    assert r.returncode != 0 and len(sent()) == 1


@pytest.mark.parametrize(
    "script, fail_on", [("health.sh", "compose ps"), ("remote-deploy.sh", "install.sh"), ("remote-deploy.sh", "{{.Health}}")]
)
def test_remote_failure_fails_the_script(deploy, script, fail_on):
    start, _ = deploy
    assert start(script, FAIL_ON=fail_on).returncode != 0


@pytest.mark.parametrize("health, code", [("healthy", 0), ("unhealthy", 1), ("starting", 1), ("", 1)])
def test_health_check_fails_unless_the_bot_is_healthy(deploy, tmp_path, health, code):
    start, sent = deploy
    start("health.sh")
    docker = tmp_path / "bin/docker"
    docker.write_text(f"#!/bin/sh\ncase \"$*\" in *.Health*) echo '{health}';; esac\n")
    docker.chmod(0o755)
    r = run(tmp_path, "sh", "-c", sent()[-1], PATH=f"{docker.parent}{os.pathsep}{os.environ['PATH']}")
    assert r.returncode == code, r.stdout + r.stderr
