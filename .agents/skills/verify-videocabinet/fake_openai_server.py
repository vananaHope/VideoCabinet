"""이 PC에서만 도는 가짜 OpenAI 호환 서버. 자막 줄마다 앞에 'API '를 붙여 돌려준다.

    python .claude/skills/verify-videocabinet/fake_openai_server.py 18080

모델 목록은 1초 뒤에 온다. 주소에 /nolist를 넣으면(http://127.0.0.1:18080/nolist) 목록이 없는 서버처럼 404를 준다.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import time


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        time.sleep(1)
        if '/nolist/' in self.path:
            self.reply(404, {})
        else:
            self.reply(200, {'data': [{'id': 'demo-small'}, {'id': 'demo-large'}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        prompt = request['messages'][0]['content']
        targets = json.JSONDecoder().raw_decode(prompt.split('SUBTITLE_DATA_JSON:\n')[1])[0]['targets']
        answer = {'lines': [{'id': line['id'], 'text': 'API ' + line['text']} for line in targets], 'glossary': []}
        self.reply(200, {'choices': [{'finish_reason': 'stop',
                                      'message': {'role': 'assistant', 'content': json.dumps(answer)}}]})


ThreadingHTTPServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()
