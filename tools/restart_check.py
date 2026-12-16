"""Run from the host with an initialized Docker Compose stack."""
import json
import subprocess
from uuid import uuid4

dc = ["docker", "compose", "--profile", "local"]
cli = [*dc, "exec", "-T", "agent", "python", "-m", "nimbus.client"]
namespace = "restart_" + uuid4().hex
session = ["--ns", namespace, "--session", "before"]


def run(args):
    return subprocess.check_output(args, text=True).strip()


run([*cli, "remember", "os", "инструкции для Linux", *session])
run([*cli, "ask", "Какую ОС я просил запомнить?", *session])
before = json.loads(run([*cli, "history", *session]))
assert len(before) == 1 and before[0]["state"] == "completed", before
run([*dc, "restart", "agent"])
run([*dc, "up", "-d", "--no-recreate", "--wait", "agent"])
after = json.loads(run([*cli, "history", *session]))
assert before == after
reply = run([*cli, "ask", "Какие инструкции я просил запомнить?", "--ns", namespace, "--session", "new"])
assert "Linux" in reply and "'state': 'completed'" in reply, reply
print(json.dumps({"history_before": before, "history_after": after, "new_dialog": reply}, ensure_ascii=False))
