"""llama-server 대신 띄우는 자식. 사용법: fake_llama_server.py <포트> <동작>

ready는 503을 두 번 준 뒤 준비되고, loading은 계속 503이며, crash는 오류를 쓰고 끝난다.
"""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys

port, mode = int(sys.argv[1]), sys.argv[2]
if mode == 'crash':
    sys.exit('error: failed to load model')
checks = 0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        global checks
        checks += self.path == '/health'
        ready = mode == 'ready' and checks > 2
        body = json.dumps({'pid': os.getpid(), 'environment': sorted(n for n in os.environ if n.startswith('LLAMA_')),
                           'cwd': os.getcwd()}).encode()
        self.send_response(200 if ready else 503)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


HTTPServer(('127.0.0.1', port), Handler).serve_forever()
