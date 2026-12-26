"""실제로 도는 OpenAI 호환 로컬 서버(Ollama 등)로 자막 한 편을 번역해 본다. 창을 띄우지 않는다.

    python scripts/check_local_llm.py --base-url http://127.0.0.1:11434/v1 --model qwen2.5:3b

연결 확인과 모델 목록, 번역 대기열 완주, 줄마다 남는 번역 주체, 자동 용어집에 원문과 번역문에 나온 말만 들어가는지 본다.
작은 모델의 번역 품질은 판정하지 않고 결과를 적기만 한다. 실패하면 0이 아닌 코드로 끝난다.
"""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation_models import API_PROVIDER

LINES = (
    'Welcome to Harborview Station.', 'My name is Eleanor Finch.', 'I have worked here for eleven years.',
    'The last train leaves at midnight.', 'Did you bring the red suitcase?', 'Eleanor, the platform is empty.',
    'Harborview Station is closing next month.', "We should not stay here any longer.", 'I left the keys on the table.',
    'Call me when you arrive in London.', 'It has been raining since yesterday.', 'Thank you for everything, Eleanor.',
)


class Media:
    def read(self, path):
        return MediaInfo(60, 'mp4')

    def fingerprint(self, path):
        return 'local-llm-check'

    def capture(self, *arguments):
        """썸네일은 만들지 않는다."""


class Transcriber:
    def transcribe(self, path, spoken_language, **options):
        return TranscriberResult('en', tuple(TranscriptSegment(i * 3.0, i * 3.0 + 2, text) for i, text in enumerate(LINES)),
                                 model='demo')


def check(args, data):
    video = data / 'station.mp4'
    video.write_bytes(b'demo')
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=data / 'library.sqlite3',
                   transcriber=Transcriber())
    core.save_translation_api_settings(preset=args.preset, base_url=args.base_url, model=args.model)
    core.set_translation_cli(API_PROVIDER)
    connection = core.check_translation_api()
    print('연결 확인:', connection)
    assert connection.status == 'connected', '서버에 연결하지 못함'
    assert args.model in connection.models, f'모델 목록에 {args.model}이 없음'

    core.add_file(video)
    video_id = core.videos()[0].id
    core.request_subtitles(video_id)
    while core.process_next_subtitle() is not None:
        pass
    result = core.process_next_translation()
    print('대기열:', result)
    assert result.state == 'completed', '번역이 끝나지 않음'
    translated = [line.text for line in core.translation(video_id).lines]
    for original, text in zip(LINES, translated):
        print(f'  {original} → {text}')
    assert len(translated) == len(LINES), '빠진 줄이 있음'
    korean = sum(bool(re.search('[가-힣]', text)) for text in translated)
    assert korean > len(LINES) / 2, f'한국어로 나온 줄이 {korean}개뿐임'
    assert set(core.translation_line_providers(video_id).values()) == {API_PROVIDER}, '번역 주체가 다르게 기록됨'
    core.close()
    db = sqlite3.connect(data / 'library.sqlite3')
    glossary = db.execute('SELECT source, target FROM translation_glossary').fetchall()
    db.close()
    print('자동 용어집:', glossary)
    spoken, written = (' '.join(' '.join(lines).split()).casefold() for lines in (LINES, translated))
    invented = [pair for pair in glossary if pair[0].casefold() not in spoken or pair[1].casefold() not in written]
    assert not invented, f'자막에 없는 용어가 등록됨: {invented}'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base-url', default='http://127.0.0.1:11434/v1')
    parser.add_argument('--preset', default='ollama')
    parser.add_argument('--model', required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='local-llm-', ignore_cleanup_errors=True) as data:
        check(args, Path(data))
    print('통과')


if __name__ == '__main__':
    sys.exit(main())
