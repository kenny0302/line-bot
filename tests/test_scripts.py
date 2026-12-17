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
    # 部署時 remote-deploy.sh 會帶著真的 BUCKET、BACKUP_S3 等設定來跑測試，不能傳進被測的腳本
    kept = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR") if name in os.environ}
    kept |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True, env={**kept, **env}, timeout=20)


def test_real_deploy_settings_do_not_reach_the_scripts(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_S3", "s3://real/backups")
    assert "real" not in run(tmp_path, "env").stdout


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


@pytest.mark.parametrize(
    "wait",
    [
        "time.sleep(30)",
        "threading.Thread(target=time.sleep, args=(30,)).start()",
        "asyncio.run(asyncio.sleep(30))",
    ],
)
def test_tests_that_really_wait_fail_at_once(project, wait):
    shutil.copy(REPO / "tests/conftest.py", project / "tests")
    (project / "tests/test_calc.py").write_text(
        f"import asyncio, threading, time\n\n\ndef test_wait():\n    {wait}\n\n\ndef test_next():\n    time.sleep(0.01)\n"
    )
    r = run(project, sys.executable, "-m", "pytest", "-q", "tests")
    assert r.returncode == 1 and "真的等待 30 秒" in r.stdout and " passed" in r.stdout, r.stdout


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


SERVER_AWS = """#!{python}
import json, os, shutil, subprocess, sys
from pathlib import Path
args, bucket, server = sys.argv[1:], Path("{root}/s3"), "{root}/server"
if args[:2] == ["s3", "cp"]:
    shutil.copy(args[2], bucket / "x")
elif args[:2] == ["s3", "presign"]:
    print(bucket / "x")
elif args[:2] == ["s3", "rm"]:
    (bucket / "x").unlink(missing_ok=True)
elif args[:2] == ["ssm", "send-command"]:
    script = "\\n".join(json.loads(args[args.index("--parameters") + 1])["commands"])
    r = subprocess.run(["sh", "-c", script.replace("/opt/line-bot/deploy", server)], capture_output=True, text=True)
    status = "Failed" if r.returncode else "Success"
    out = {{"Status": status, "StandardOutputContent": r.stdout, "StandardErrorContent": r.stderr}}
    (bucket / "result").write_text(json.dumps(out))
    print("cid")
else:
    print(json.loads((bucket / "result").read_text())[args[args.index("--query") + 1]])
"""


@pytest.fixture
def push(deploy, tmp_path):
    """push-env.sh 對著一台假的伺服器：指令真的會執行。回傳（執行，伺服器的 .env，重啟次數）。"""
    start, _ = deploy
    for name in ("server", "s3"):
        (tmp_path / name).mkdir()
    for name, text in {
        "aws": SERVER_AWS.format(python=sys.executable, root=tmp_path),
        "curl": '#!/bin/sh\ncp "$4" "$3"\n',
        "docker": f"#!/bin/sh\necho x >> {tmp_path}/restarts\n",
    }.items():
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
    env, restarts = tmp_path / "server/.env", tmp_path / "restarts"

    def go(local, server, answer="y\n"):
        (tmp_path / "repo/.env").write_text(local)
        if server is not None:
            env.write_text(server)
        r = run(
            tmp_path / "repo", "./deploy/push-env.sh", stdin=answer,
            PATH=f"{tmp_path}/bin{os.pathsep}{os.environ['PATH']}", POLL_SECONDS="0",
        )
        # 值不能出現在畫面上；S3 與伺服器不留暫存檔
        assert "secret" not in r.stdout + r.stderr
        assert not (tmp_path / "s3/x").exists() and {p.name for p in env.parent.iterdir()} <= {".env"}
        return r

    return go, env, lambda: len(restarts.read_text().split()) if restarts.exists() else 0


SERVER = "DOMAIN=example.invalid\nKEY=secret-1\n"


def test_settings_only_on_the_server_are_never_lost(push):
    go, env, restarts = push
    server = SERVER + "VIDEO_MODEL=secret-2\nUNUSED=\n"
    r = go("KEY=secret-3\n", server)
    assert r.returncode == 1 and "  VIDEO_MODEL\n" in r.stderr and "UNUSED" not in r.stderr
    assert env.read_text() == server and restarts() == 0
    # 真的不要的設定寫成空的
    assert go("KEY=secret-3\nVIDEO_MODEL=\n", server).returncode == 0
    assert "VIDEO_MODEL=\n" in env.read_text() and restarts() == 1


def test_overwriting_needs_a_yes(push):
    go, env, restarts = push
    local = "KEY=secret-a=b\nNEW=secret-2\nPUBLIC_URL=secret-local"
    for answer in ("", "n\n"):
        r = go(local, SERVER, answer)
        assert r.returncode == 1 and "值：\n  KEY\n會新增：\n  NEW\n" in r.stdout
        assert env.read_text() == SERVER and restarts() == 0
    assert go(local, SERVER).returncode == 0
    assert env.read_text() == "KEY=secret-a=b\nNEW=secret-2\nDOMAIN=example.invalid\n" and restarts() == 1


def test_same_settings_do_not_restart_the_bot(push):
    go, _, restarts = push
    assert go("# 註解\nKEY=secret-1\n", "DATA_DIR=/app\nKEY=old\n" + SERVER, "").returncode == 0
    assert restarts() == 0


def test_failed_restart_can_be_made_up_for(push, tmp_path):
    """設定已經寫進去但重啟失敗：再跑一次時兩邊相同，仍然要能重啟。"""
    go, env, restarts = push
    docker = tmp_path / "bin/docker"
    works = docker.read_text()
    docker.write_text("#!/bin/sh\nexit 1\n")
    r = go("KEY=secret-3\n", SERVER)
    assert r.returncode == 1 and "再跑一次" in r.stderr and "secret-3" in env.read_text()
    docker.write_text(works)
    r = go("KEY=secret-3\n", None)
    assert r.returncode == 0 and "相同" in r.stdout and restarts() == 1


def test_difference_after_an_equals_sign_is_noticed(push):
    go, _, _ = push
    assert "  KEY\n" in go("KEY=secret-a=c\n", SERVER.replace("secret-1", "secret-a=b"), "n\n").stdout


def test_settings_the_server_decides_are_kept(push):
    go, env, _ = push
    kept = "PUBLIC_URL=secret-cdn\n"
    assert go("KEY=secret-3\nPUBLIC_URL=secret-local\n", SERVER + kept).returncode == 0
    assert env.read_text() == "KEY=secret-3\nDOMAIN=example.invalid\n" + kept


def test_exported_settings_are_compared_too(push):
    go, env, _ = push
    server = SERVER + "  export LOST=secret-2\n"
    assert "  LOST\n" in go("KEY=secret-1\n", server).stderr
    assert "  LOST\n" in go("KEY=secret-1\nexport LOST=secret-3\n", server).stdout and "secret-3" in env.read_text()


def test_backup_target_can_come_from_the_local_env(push):
    """deploy/remote.env 沒有 BACKUP_S3 時，照著錯誤訊息補進 .env 就能更新。"""
    go, env, _ = push
    server = SERVER + "BACKUP_S3=secret-2\n"
    assert "  BACKUP_S3\n" in go("KEY=secret-3\n", server).stderr
    assert go("KEY=secret-3\nBACKUP_S3=secret-2\n", server).returncode == 0 and "BACKUP_S3=secret-2" in env.read_text()


def test_first_push_to_a_new_server(push):
    go, env, _ = push
    assert go("KEY=secret-1\n", None).returncode == 0 and "KEY=secret-1" in env.read_text()


def test_unreadable_server_settings_stop_the_push(push, tmp_path):
    go, env, restarts = push
    (tmp_path / "bin/awk").write_text("#!/bin/sh\nexit 2\n")
    (tmp_path / "bin/awk").chmod(0o755)
    assert go("KEY=secret-3\n", SERVER).returncode != 0
    assert env.read_text() == SERVER and restarts() == 0
