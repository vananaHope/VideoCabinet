"""llama-server 대신 띄우는 자식. 사용법: fake_llama_server.py <포트> <동작> [요청 기록 파일]

기동: loading은 준비되지 않고, crash는 오류를 쓰고 끝난다. 나머지는 503을 두 번 준 뒤 준비된다.
번역 요청: hang은 답하지 않고, die는 오류를 쓰고 끝나고, small-context는 10줄이 넘으면 문맥 초과로 거절한다.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import time

port, mode, record = int(sys.argv[1]), sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None
if mode == 'crash':
    sys.exit('error: failed to load model')
checks = 0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global checks
        checks += self.path == '/health'
        ready = mode != 'loading' and checks > 2
        self.answer(200 if ready else 503, {
            'pid': os.getpid(), 'environment': sorted(n for n in os.environ if n.startswith('LLAMA_')),
            'cwd': os.getcwd()})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        prompt = request['messages'][0]['content'].split('SUBTITLE_DATA_JSON:\n')[1]
        targets = json.JSONDecoder().raw_decode(prompt)[0]['targets']
        if record:
            with open(record, 'a', encoding='utf-8') as output:
                output.write(json.dumps({'pid': os.getpid(), 'path': self.path, 'lines': len(targets),
                                         'authorization': self.headers['Authorization'],
                                         **{k: v for k, v in request.items() if k != 'messages'}}) + '\n')
        if mode == 'hang':
            time.sleep(600)
        if mode == 'die':
            print('ggml_vulkan: device lost', flush=True)
            os._exit(3)
        if mode == 'small-context' and len(targets) > 10:
            return self.answer(400, {'error': {'code': 400, 'type': 'exceed_context_size_error', 'message':
                                               'request (9000 tokens) exceeds the available context size (8192 tokens)'}})
        lines = [{'id': line['id'], 'text': 'Gemma ' + line['text']} for line in targets]
        self.answer(200, {'choices': [{'finish_reason': 'stop', 'message': {
            'role': 'assistant', 'content': json.dumps({'lines': lines, 'glossary': []})}}]})


ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()
