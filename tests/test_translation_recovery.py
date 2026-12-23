"""묶음 응답의 용어 검증과 부분 복구를 공개 코어 API, 가짜 번역 주체, 실제 SQLite DB로 검증한다."""
from datetime import datetime, timedelta, timezone
import json
import logging
import sqlite3

from wait_helpers import CHILD_READY_TIMEOUT

import pytest

from my_video_manager.core import AppCore
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine, TranslationError, TranslationResponse, Translations
from my_video_manager.translation_glossary import GlossaryEntry
from my_video_manager.translation_source import ONSCREEN
from test_onscreen_translation import read_screen, screen
from test_opencode_go import LocalTransport, completion, server
from test_translation import Media, Transcriber, finish, source
from test_translation_cli import fake_cli
from test_translation_connection import connected


class ScriptedTranslator:
    """호출마다 정한 응답을 돌려주고, 정한 응답이 없으면 모든 줄을 번역한다."""

    def __init__(self):
        self.calls = []
        self.script = []

    def translate(self, lines, language, **kwargs):
        self.calls.append((lines, kwargs))
        action = self.script.pop(0) if self.script else complete
        return action(lines)

    @property
    def requested(self):
        return [[line.text for line in lines] for lines, _ in self.calls]


def translated(lines, glossary=()):
    return TranslationResponse(tuple(TranslatedLine(l.id, '번역 ' + l.text) for l in lines), tuple(glossary))


complete = translated


def missing_first(lines):
    return translated(lines[1:])


def blank_first(lines):
    return TranslationResponse((TranslatedLine(lines[0].id, ' '),) + translated(lines[1:]).lines)


def duplicate_first(lines):
    return TranslationResponse((TranslatedLine(lines[0].id, '다른 번역'),) + translated(lines).lines)


def extra_instead_of_first(lines):
    return TranslationResponse((TranslatedLine('extra', '여분'),) + translated(lines[1:]).lines)


def not_text_first(lines):
    return TranslationResponse((TranslatedLine(lines[0].id, None),) + translated(lines[1:]).lines)


def unusable(lines):
    return TranslationResponse(())


def malformed(lines):
    raise TranslationError('format', '깨진 응답')


@pytest.fixture
def library(tmp_path):
    adapter, transcriber = ScriptedTranslator(), Transcriber()
    clock = [datetime(2026, 12, 23, tzinfo=timezone.utc)]

    def create(texts=('one', 'two', 'three', 'four'), *, language='en', batch_size=None, translator=adapter,
               transport=None):
        transcriber.result = TranscriberResult(language, tuple(
            TranscriptSegment(i, i + 1, text) for i, text in enumerate(texts)), model='test')
        core = AppCore(media=Media(), clock=lambda: clock[0], database=tmp_path / 'data/library.sqlite3',
                       transcriber=transcriber, translator=translator, translation_batch_size=batch_size,
                       translation_transport=transport)
        if not core.videos():
            path = tmp_path / 'video.mkv'
            path.write_bytes(b'video')
            core.add_file(path)
        video = core.videos()[0].id
        if core.transcript(video) is None:
            source(core, video)
        return core, video

    return create, adapter, clock


def registered_terms(create, adapter, texts, language, response):
    """첫 묶음에서 제안한 용어 중 재시작 뒤 다음 묶음에 전달된 것."""
    core, _ = create((*texts, 'tail'), language=language, batch_size=len(texts))
    adapter.script = [response]
    assert core.process_next_translation().completed_lines == len(texts)
    core, _ = create()
    core.process_next_translation()
    return [(entry.source, entry.target) for entry in adapter.calls[-1][1]['glossary']]


@pytest.mark.parametrize('language,original,korean,term,registered', [
    ('en', 'Jon is here', '존이 왔다', ('Jon', '존'), True),
    ('en', 'Jon is here', '존이 왔다', (' Jon ', ' 존 '), True),
    ('en', 'Jon is here', '존이 왔다', ('Mary', '존'), False),       # 원문에 없음
    ('en', 'Jon is here', '존이 왔다', ('Jon', '욘'), False),        # 번역문에 없음
    ('en', 'Jon is here', '존이 왔다', ('Mary', '메리'), False),
    ('en', 'Jon is here', '존이 왔다', (' ', '존'), False),
    ('en', 'Jon is here', '존이 왔다', ('Jon', ' '), False),
    ('en', 'Alright then', '알렉스 좋아', ('Al', '알'), False),       # 다른 단어의 일부
    ('en', 'Al works at NASA', '앨은 NASA에서 일한다', ('NASA', 'NASA'), True),   # 영문 뒤 조사
    ('en', 'The IT crowd', '우리는 ITEM을 샀다', ('IT', 'IT'), False),
    ('en', 'Unit 7 reporting', '제7부대 보고', ('7', '7'), True),
    ('en', 'Unit 7 reporting', '제17부대 보고', ('7', '7'), False),
    ('en', 'Welcome to New\nYork', '뉴\n욕에 온 걸 환영', ('New York', '뉴 욕'), True),   # 한 자막 줄 안의 줄바꿈
    ('ja', '太郎が来た', '타로가 왔다', ('太郎', '타로'), True),
    ('zh', '今天小明来了', '오늘 샤오밍이 왔다', ('小明', '샤오밍'), True),
    ('ko', '한빛은 왔어요', '한빛은 왔어요.', ('한빛', '한빛'), True),
])
def test_only_terms_used_in_both_texts_are_registered(library, language, original, korean, term, registered):
    create, adapter, _ = library
    result = registered_terms(create, adapter, [original], language, lambda lines: TranslationResponse(
        tuple(TranslatedLine(line.id, korean) for line in lines), (GlossaryEntry(*term),)))
    assert result == ([(term[0].strip(), term[1].strip())] if registered else [])


def test_term_is_not_matched_across_subtitle_lines(library):
    create, adapter, _ = library
    assert registered_terms(create, adapter, ['Something New', 'York is far'], 'en', lambda lines: TranslationResponse(
        tuple(TranslatedLine(line.id, '뉴욕') for line in lines), (GlossaryEntry('New York', '뉴욕'),))) == []


def test_first_verified_spelling_wins_over_unverified_proposal(library):
    create, adapter, _ = library
    assert registered_terms(create, adapter, ['Jon'], 'en', lambda lines: TranslationResponse(
        (TranslatedLine(lines[0].id, '존'),),
        (GlossaryEntry('Jon', '욘'), GlossaryEntry('Jon', '존')))) == [('Jon', '존')]


def test_registered_term_keeps_spelling_and_moves_to_most_recent(library):
    create, adapter, _ = library
    core, _ = create(('Jon met Mary', 'Jon left', 'tail'), batch_size=1)
    adapter.script = [
        lambda lines: TranslationResponse((TranslatedLine(lines[0].id, '존이 메리를 만났다'),),
                                          (GlossaryEntry('Jon', '존'), GlossaryEntry('Mary', '메리'))),
        lambda lines: TranslationResponse((TranslatedLine(lines[0].id, '욘이 떠났다'),), (GlossaryEntry('Jon', '욘'),))]
    finish(core)
    assert [[(e.source, e.target) for e in kwargs['glossary']] for _, kwargs in adapter.calls[1:]] == [
        [('Jon', '존'), ('Mary', '메리')], [('Mary', '메리'), ('Jon', '존')]]


@pytest.mark.parametrize('broken', [missing_first, blank_first, duplicate_first, extra_instead_of_first, not_text_first])
def test_only_unusable_lines_are_requested_again(library, broken):
    create, adapter, _ = library
    core, video = create()
    adapter.script = [broken]
    assert core.process_next_translation().state == 'completed'
    assert adapter.requested == [['one', 'two', 'three', 'four'], ['one']]
    core, _ = create()
    assert [line.text for line in core.translation(video).lines] == ['번역 one', '번역 two', '번역 three', '번역 four']


def test_extra_ids_alone_need_no_recovery(library):
    create, adapter, _ = library
    core, video = create()
    adapter.script = [lambda lines: TranslationResponse(
        (TranslatedLine('extra', '여분'),) + translated(lines[::-1]).lines + (TranslatedLine('extra', '여분'),))]
    assert core.process_next_translation().state == 'completed'
    assert len(adapter.calls) == 1
    assert [line.text for line in core.translation(video).lines] == ['번역 one', '번역 two', '번역 three', '번역 four']


def test_second_recovery_requests_only_what_is_still_missing_with_accepted_context(library):
    create, adapter, _ = library
    core, video = create()
    adapter.script = [lambda lines: translated(lines[::2]), missing_first]
    assert core.process_next_translation().state == 'completed'
    assert adapter.requested == [['one', 'two', 'three', 'four'], ['two', 'four'], ['two']]
    # 이미 받은 줄은 다시 번역시키지 않고 번역이 붙은 앞 문맥으로만 보낸다.
    assert [(line.text, line.translation) for line in adapter.calls[1][1]['context']] == [
        ('one', '번역 one'), ('three', '번역 three')]
    assert [(line.text, line.translation) for line in adapter.calls[2][1]['context']] == [('one', '번역 one')]
    assert [line.text for line in core.translation(video).lines] == ['번역 one', '번역 two', '번역 three', '번역 four']


def test_successful_recovery_does_not_shrink_following_batches(library):
    create, adapter, _ = library
    core, _ = create([f'line {i}' for i in range(60)], batch_size=20)
    adapter.script = [missing_first]
    finish(core)
    assert [len(lines) for lines, _ in adapter.calls] == [20, 1, 20, 20]


@pytest.mark.parametrize('script,sizes', [
    ([missing_first, unusable, unusable], [20, 1, 1, 10]),   # 두 번 복구해도 남음
    ([unusable], [20, 10]),                                  # 첫 응답에 쓸 줄이 없음
    ([malformed], [20, 10]),                                 # 첫 응답을 읽지 못함
    ([missing_first, malformed], [20, 1, 10]),               # 복구 응답을 읽지 못함
])
def test_unrecoverable_batches_fall_back_to_shrinking(library, script, sizes):
    create, adapter, _ = library
    core, video = create([f'line {i}' for i in range(20)], batch_size=20)
    adapter.script = list(script)
    assert core.process_next_translation().completed_lines == 10
    assert [len(lines) for lines, _ in adapter.calls] == sizes
    finish(core)
    assert len(core.translation(video).lines) == 20


def test_exhausted_recovery_ends_in_format_failure_without_saving_partial_lines(library):
    create, adapter, _ = library
    core, video = create()
    adapter.script = [missing_first, unusable, unusable] * 3
    result = core.process_next_translation()
    assert result.state == 'failed' and result.completed_lines == 0 and '형식' in result.error
    assert [len(lines) for lines, _ in adapter.calls] == [4, 1, 1] * 3
    assert core.translation(video) is None


def test_usage_limit_during_recovery_holds_the_batch(library):
    create, adapter, clock = library
    core, video = create()

    def limited(lines):
        raise TranslationError('usage_limit', 'limit')

    adapter.script = [missing_first, limited]
    result = core.process_next_translation()
    assert result.state == 'held' and result.completed_lines == 0
    clock[0] += timedelta(minutes=16)
    assert core.process_next_translation().state == 'completed'
    assert adapter.requested[-1] == ['one', 'two', 'three', 'four']


@pytest.mark.usefixtures('portable_dpapi')
def test_database_error_is_not_handed_over_to_fallback_provider(connected, monkeypatch):
    core, http, cli, store, _, _ = connected
    store.save('fake-key-1234')
    source(core, core.videos()[0].id)

    def locked(*args):
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(Translations, '_context', locked)
    result = core.process_next_translation()
    assert result.state == 'failed' and result.notice == ''
    assert not cli.calls and not http.requests


def test_glossary_from_every_response_is_checked_against_the_whole_batch(library):
    create, adapter, _ = library
    core, _ = create(('Jon', 'Mary', 'tail'), batch_size=2)
    adapter.script = [
        # 첫 응답에서 빠진 줄의 용어도, 복구 응답에서 앞서 받은 줄의 용어도 전체 묶음으로 확인한다.
        lambda lines: TranslationResponse((TranslatedLine(lines[1].id, '메리'),),
                                          (GlossaryEntry('Jon', '존'), GlossaryEntry('Bob', '밥'))),
        lambda lines: TranslationResponse((TranslatedLine(lines[0].id, '존'),), (GlossaryEntry('Mary', '메리'),))]
    core.process_next_translation()
    assert adapter.calls[1][1]['glossary'] == ()  # 아직 확인하지 않은 제안은 복구 요청에 퍼뜨리지 않는다.
    core.process_next_translation()
    assert {(e.source, e.target) for e in adapter.calls[-1][1]['glossary']} == {('Jon', '존'), ('Mary', '메리')}


def test_refinement_keeps_blank_lines_as_original_and_recovers_missing_ones(library):
    create, adapter, _ = library
    core, video = create(('음, 어', '할수 있어', '그래'), language='ko')
    adapter.script = [lambda lines: TranslationResponse((
        TranslatedLine(lines[0].id, ' '), TranslatedLine(lines[2].id, '그래.')))]
    assert core.process_next_translation().state == 'completed'
    assert adapter.requested == [['음, 어', '할수 있어', '그래'], ['할수 있어']]
    assert [line.text for line in core.translation(video).lines] == ['음, 어', '번역 할수 있어', '그래.']


@pytest.mark.parametrize('change', ['cancel', 'remove', 'edit', 'regenerate'])
@pytest.mark.parametrize('during', [0, 1])
def test_recovery_stops_when_cancelled_or_replaced(library, change, during):
    create, adapter, _ = library
    core, video = create()
    transcript = core.transcript(video)

    def interrupted(lines):
        if change == 'cancel':
            core.stop_translation_processing()
        elif change == 'remove':
            core.remove_from_subtitle_queue(video)
        elif change == 'edit':
            core.edit_transcript_line(video, transcript.lines[0].id, 'changed')
        else:
            core.request_subtitles(video)
        return missing_first(lines) if during == 0 else unusable(lines)

    adapter.script = [missing_first] * during + [interrupted]
    core.process_next_translation()
    assert len(adapter.calls) == during + 1
    assert core.translation(video) is None
    assert all(entry.completed_lines == 0 for entry in core.translation_queue())
    if change == 'cancel':
        core.resume_subtitle_processing()
        finish(core)
        assert len(core.translation(video).lines) == 4


def test_onscreen_translation_recovers_and_verifies_terms(screen):
    core, media, adapter, *_ = screen
    video = core.videos()[0].id
    original = read_screen(core, media, video)

    def respond(lines, kwargs):
        # 화면 번역은 빈 줄을 원문으로 채우지 않고 다시 요청한다.
        if len(adapter.calls) == 1:
            return TranslationResponse((TranslatedLine(lines[0].id, ''), TranslatedLine(lines[1].id, '다음')),
                                       (GlossaryEntry('Jon', '존'), GlossaryEntry('Ghost', '유령')))
        return TranslationResponse(tuple(TranslatedLine(line.id, '존 쇼') for line in lines))

    adapter.action = respond
    assert core.process_next_translation().completed_lines == 2
    assert [[line.id for line in lines] for lines, _, _ in adapter.calls] == [
        [original[0].id, original[1].id], [original[0].id]]
    assert adapter.calls[1][2]['source'] == ONSCREEN
    finish(core)
    assert adapter.calls[-1][2]['glossary'] == (GlossaryEntry('Jon', '존'),)
    assert [line.text for line in core.translation(video, source=ONSCREEN).lines] == ['존 쇼', '다음', '존 쇼']


@pytest.mark.usefixtures('portable_dpapi')
@pytest.mark.parametrize('provider', ['codex', 'claude', 'antigravity', 'opencode_go'])
@pytest.mark.parametrize('recovers', [True, False])
def test_real_adapters_recover_missing_lines(library, tmp_path, server, provider, recovers, caplog):
    caplog.set_level(logging.INFO)
    create, _, _ = library
    capture = tmp_path / 'calls.jsonl'
    script = '''
import json, sys
from pathlib import Path
args = sys.argv[1:]
raw = sys.stdin.read()
prompt = json.loads(raw.splitlines()[0])['message']['content'] if '--input-format' in args else raw
targets = json.loads(prompt.split('SUBTITLE_DATA_JSON:\\n')[1])['targets']
with Path(CAPTURE).open('a', encoding='utf-8') as stream:
    stream.write(json.dumps([l['text'] for l in targets]) + '\\n')
print('cli-warning', file=sys.stderr)
result = {'lines': [{'id': l['id'], 'text': 'ok'} for l in targets if l['text'] != 'two' or (RECOVERS and len(targets) == 1)],
          'glossary': []}
if '--output-last-message' in args:
    Path(args[args.index('--output-last-message') + 1]).write_text(json.dumps(result), encoding='utf-8')
elif '--input-format' in args:
    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': result}}))
else:
    print(json.dumps({'structured_output': result}))
'''.replace('CAPTURE', repr(str(capture))).replace('RECOVERS', repr(recovers))
    calls = []

    class RespondingTransport(LocalTransport):
        def request(self, method, url, **kwargs):
            content = json.loads(kwargs['body'])['messages'][0]['content']
            targets = json.JSONDecoder().raw_decode(content.split('SUBTITLE_DATA_JSON:\n')[1])[0]['targets']
            calls.append([line['text'] for line in targets])
            server.reply = 200, {}, json.dumps(completion(json.dumps({'lines': [
                {'id': l['id'], 'text': 'ok'} for l in targets
                if l['text'] != 'two' or (recovers and len(targets) == 1)]}))).encode()
            return super().request(method, url, **kwargs)

    core, video = create(('one', 'two', 'three'), transport=RespondingTransport(server.server_port),
                         translator=fake_cli(tmp_path, script, cli=provider, timeout=CHILD_READY_TIMEOUT))
    if provider == 'opencode_go':
        core.save_translation_settings(provider, core.translation_settings()['selections'], False,
                                       key_action='replace', key='fake-key')
    else:
        core.set_translation_cli(provider)
    result = core.process_next_translation()
    if provider != 'opencode_go':
        calls = [json.loads(row) for row in capture.read_text(encoding='utf-8').splitlines()]
    records = [json.loads(message.removeprefix('subscription_cli_failure ')) for message in caplog.messages
               if message.startswith('subscription_cli_failure ')]
    if recovers:
        assert result.state == 'completed'
        assert calls == [['one', 'two', 'three'], ['two']]
        assert [line.text for line in core.translation(video).lines] == ['ok'] * 3
        assert records == []  # 복구한 묶음은 CLI 실패로 남기지 않는다.
    else:
        assert result.state == 'failed'
        assert calls == [['one', 'two', 'three'], ['two'], ['two']] * 3
        # 실패로 끝나면 예전처럼 CLI 종료 코드와 stderr를 진단 기록에 남긴다.
        assert [(r['classification'], r['exit_code'], r['stderr']) for r in records] == (
            [] if provider == 'opencode_go' else [('format', 0, ['[가림]'])] * 3)


def test_translation_instructions_forbid_empty_text(library):
    from my_video_manager.translation_cli import translation_prompt
    create, _, _ = library
    core, video = create()
    lines = core.transcript(video).lines
    for language, origin in (('en', {}), ('ko', {}), ('en', {'source': ONSCREEN})):
        assert 'Return exactly one nonempty Korean' in translation_prompt(lines, language, **origin)
