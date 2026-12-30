import runpy
import socket
import sys

import httpx
import sitecustomize

if (
    socket.socket.connect is not sitecustomize.connect
    or httpx.Client._send_single_request is not sitecustomize.send
    or httpx.AsyncClient._send_single_request is not sitecustomize.async_send
):
    raise RuntimeError("Nightly network guard did not start")

module = sys.argv[1]
sys.argv = [module, *sys.argv[2:]]
runpy.run_module(module, run_name="__main__", alter_sys=True)
