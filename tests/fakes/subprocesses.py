import os

# 防止测试挂住。子进程正常退出或条件满足时立即继续。
SUBPROCESS_TIMEOUT = 60


def subprocess_env():
    return {
        key: os.environ[key]
        for key in ("PATH", "HOME", "TMPDIR", "LANG", "PION_AGENT_LANG", "PION_AGENT_HOME", "PION_AGENT_PROFILE")
        if key in os.environ
    }


LOOPBACK_FENCE = """
import socket
import sys

def fence(event, args):
    if event == "socket.getaddrinfo":
        assert args[0] in ("127.0.0.1", b"127.0.0.1")
    if event == "socket.connect" and args[0].family != socket.AF_UNIX:
        assert args[1][0] == "127.0.0.1"

sys.addaudithook(fence)
"""

RUN_PION = LOOPBACK_FENCE + """
import runpy
runpy.run_module("pion_agent", run_name="__main__", alter_sys=True)
"""
