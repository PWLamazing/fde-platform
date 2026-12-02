"""Probe a P7 restore over TCP inside the VMware drill network namespace."""

from http.client import HTTPConnection
import json
import os
import socket
import sys
from threading import Thread
import time

import uvicorn

from backup import MAX_BUNDLE, verify
from p7_knowledge.api import create_app


def probe(config):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(config, container_loopback=True),
                                               log_level='critical', access_log=False,
                                               proxy_headers=False))
        worker = Thread(target=server.run, kwargs={'sockets':[listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic()+8
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.025)
            if not server.started:
                raise RuntimeError('recovered P7 did not start')
            client = HTTPConnection('127.0.0.1', port, timeout=3)
            try:
                client.request('GET', '/health')
                with client.getresponse() as response:
                    health = response.status
                    assert json.load(response) == {'status':'ok','mode':'p7-loopback-prototype'}
                client.request('POST', '/v1/commands', b'{}', {'Content-Type':'application/json'})
                with client.getresponse() as response:
                    anonymous = response.status
                    response.read()
                client.request('GET', '/health', headers={'Host':'outside.invalid'})
                with client.getresponse() as response:
                    assert response.status == 400
                    response.read()
            finally:
                client.close()
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            if worker.is_alive():
                raise RuntimeError('recovered P7 did not stop')
    return health, anonymous


if __name__ == '__main__':
    assert os.getuid() == 10002
    outcome = verify(sys.stdin.buffer.read(MAX_BUNDLE+1), sys.argv[1], probe=probe)
    print(json.dumps({**outcome, 'uid':os.getuid(), 'transport':'isolated-loopback-tcp',
                      'foreign_host_http':400}))
