"""Самообновление агента видит коммит процесса, а не HEAD папки. python tests/test_agent_update.py

Агент ноутбука работает из папки, где коммитят: после commit+push HEAD уже
равен GitHub, но процесс ещё на старом коде — он обязан перезапуститься.
"""
import os
import socket
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agent  # noqa: E402

agent.log.disabled = True      # не писать выдуманные коммиты в настоящий logs/agent.log
head = ["old"]
agent._running_commit = None
with patch.object(agent, "_run_git", lambda *a, **k: head[0]):
    assert agent._local_commit() == "old"      # процесс стартовал на old
    head[0] = "new"                            # в той же папке закоммитили и запушили
    assert agent._local_commit() == "old", "коммит процесса не должен сдвигаться за HEAD"
    with patch.object(agent, "_remote_commit", lambda: "new"), \
         patch.object(agent, "_remote_commit_host", lambda c: socket.gethostname()), \
         patch.object(agent, "_self_update_and_restart") as restart:
        agent.check_for_update(lock=None)
    restart.assert_called_once_with(None, "new")

# _pick_route() должен пробовать публичный /health (без 403), а server_alive() — слать X-Token на /status
seen_calls = []


class _FakeResp:
    def raise_for_status(self):
        return None

    def json(self):
        return {"sync_seconds_ago": 9999}


class _FakeSession:
    def get(self, url, **kwargs):
        seen_calls.append((url, kwargs.get("headers")))
        return _FakeResp()


router = agent._Net()
with patch.object(router, "_candidates", return_value=[("direct", _FakeSession())]):
    assert router._pick_route(False) is not None
assert seen_calls[-1][0].endswith("/health"), seen_calls

with patch.object(agent, "TOKEN", "tok-123"), \
     patch.object(agent, "STANDBY_TIMEOUT", 180), \
     patch.object(agent, "http", _FakeSession()):
    assert agent.server_alive() is False
assert seen_calls[-1][0].endswith("/status"), seen_calls
assert seen_calls[-1][1] == {"X-Token": "tok-123"}, seen_calls
print("OK")
