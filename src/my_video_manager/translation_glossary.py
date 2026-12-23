"""번역 작업의 용어집 값. 저장 방식과 무관하게 첫 번역과 최근 사용 순서를 유지한다."""

from dataclasses import dataclass
import json
import re


GLOSSARY_LIMIT = 200
GLOSSARY_TERM_LENGTH = 60
GLOSSARY_PROMPT_BYTES = 24 * 1024
_WORD_CHARACTER = (
    r'[^\W\u1100-\u11ff\u3040-\u30ff\u3130-\u318f\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U000323af]')
_WORD_EDGE = re.compile(_WORD_CHARACTER)


@dataclass(frozen=True)
class GlossaryEntry:
    source: str
    target: str


def parse_glossary(value) -> tuple[GlossaryEntry, ...]:
    """잘못된 항목만 버린다. 번역 줄의 성공 여부에는 영향을 주지 않는다."""
    if not isinstance(value, list):
        return ()
    return tuple(GlossaryEntry(item['source'].strip(), item['target'].strip())
                 for item in value if isinstance(item, dict) and set(item) == {'source', 'target'}
                 and all(isinstance(item[key], str) and item[key].strip()
                         and len(item[key]) <= GLOSSARY_TERM_LENGTH
                         and not any(c in item[key] for c in '\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029') for key in ('source', 'target')))


def prompt_glossary(entries):
    """UTF-8 JSON 예산 안에 최근 항목부터 담고 저장 순서로 반환한다."""
    valid = parse_glossary([{'source': e.source, 'target': e.target} for e in entries])
    selected = []
    size = 2  # JSON 배열의 대괄호
    for entry in reversed(valid[-GLOSSARY_LIMIT:]):
        item = {'source': entry.source, 'target': entry.target}
        cost = len(json.dumps(item, ensure_ascii=False).encode('utf-8')) + (2 if selected else 0)
        if size + cost > GLOSSARY_PROMPT_BYTES:
            break
        selected.append(item)
        size += cost
    return list(reversed(selected))


def _searchable(lines):
    # 화면·외부 자막은 한 줄 안에서도 줄을 바꾼다. 용어가 그 자리에 걸쳐도 찾되 다른 자막 줄까지 잇지는 않는다.
    return '\n'.join(' '.join(line.text.split()) for line in lines)


def _appears(term, text):
    term = ' '.join(term.split())
    # CJK는 조사나 다른 글자에 붙어 쓰인다. 'Jon은'처럼 CJK와 맞닿은 자리도 CJK 외 단어의 경계로 본다.
    left = f'(?<!{_WORD_CHARACTER})' if _WORD_EDGE.match(term[0]) else ''
    right = f'(?!{_WORD_CHARACTER})' if _WORD_EDGE.match(term[-1]) else ''
    return re.search(left + re.escape(term) + right, text) is not None


@dataclass(frozen=True)
class Glossary:
    # 오래 사용하지 않은 항목부터. 이 순서를 저장하면 재시작 후에도 정책을 유지할 수 있다.
    entries: tuple[GlossaryEntry, ...] = ()

    def merged(self, additions):
        """이미 검증해 저장한 용어를 합친다. 먼저 정한 대응을 지키고 뒤에 나온 용어를 최근 사용으로 센다."""
        entries = {entry.source: entry for entry in self.entries}
        for entry in additions:
            entries[entry.source] = entries.pop(entry.source, entry)
        return Glossary(tuple(entries.values())[-GLOSSARY_LIMIT:])

    def updated(self, lines, translations, additions=()):
        """원문 줄과 번역 줄 양쪽에 실제로 나온 새 용어만 등록한다."""
        original, translated = _searchable(lines), _searchable(translations)
        entries = {entry.source: entry for entry in self.entries}
        for entry in additions:
            source, target = entry.source.strip(), entry.target.strip()
            if source in entries:
                # 기존 대응을 바꾸지 않되 다시 보고된 용어는 최근 사용으로 센다.
                entries[source] = entries.pop(source)
            elif source and target and _appears(source, original) and _appears(target, translated):
                entries[source] = GlossaryEntry(source, target)
        for source in tuple(entries):
            if _appears(source, original):
                entries[source] = entries.pop(source)
        return Glossary(tuple(entries.values())[-GLOSSARY_LIMIT:])


class GlossaryStore:
    """번역 결과나 진행 중 작업이 남아 있는 동안 출처·세대 사이에 공유하는 영상 단위 저장소."""

    @staticmethod
    def begin_job(db, video_id):
        # 진행 저장 대상은 대기열 행에 속한다. 새 행을 만들기 전에 모든 출처를 확인한다.
        db.execute('DELETE FROM translation_glossary WHERE video_id=? '
                   'AND NOT EXISTS (SELECT 1 FROM translation_lines WHERE video_id=?) '
                   'AND NOT EXISTS (SELECT 1 FROM translation_queue WHERE video_id=?)',
                   (video_id, video_id, video_id))

    @staticmethod
    def load(db, video_id):
        return Glossary(tuple(GlossaryEntry(*row) for row in db.execute(
            'SELECT source, target FROM translation_glossary WHERE video_id=? ORDER BY ordinal', (video_id,))))

    @staticmethod
    def save(db, video_id, glossary):
        db.execute('DELETE FROM translation_glossary WHERE video_id=?', (video_id,))
        db.executemany('INSERT INTO translation_glossary VALUES (?, ?, ?, ?)',
                       [(video_id, entry.source, entry.target, i) for i, entry in enumerate(glossary.entries)])
