# -*- coding: utf-8 -*-
"""兼容启动入口：python server.py / python -m catdesk.server 都能启动。"""
import sys
from catdesk.server import run

if __name__ == "__main__":
    port = 47830
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    run(port)
