"""라이브러리 보기 정책. 목록 갱신 때 만든 인덱스를 조건 변경마다 재사용한다."""
from .reel import natural_title_key
from .series import next_episode
from .translation_source import TRANSCRIPT

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import PurePath
from typing import TypedDict


# 폴더 패널 폭(rem). 화면은 이 범위 안에서 격자에 카드 한 열이 남는 폭까지만 넓힌다.
# 기본 폭은 기본 창(1100px)에서 작은 카드가 3열로 남는 가장 넓은 폭이다. 13rem이면 2열로 준다.
FOLDER_PANEL_WIDTH = {'default': 12.0, 'min': 10.0, 'max': 40.0}

CHOICES = {
    'viewing': (('', '모든 시청 상태'), ('unwatched', '안 봄'), ('abandoned', '보다 만'),
                ('finished', '다 봄'), ('favorite', '즐겨 보는 영상')),
    'original': (('', '원어 자막 전체'), ('yes', '원어 자막 있음'), ('no', '원어 자막 없음')),
    'translated': (('', '번역·다듬은 자막 전체'), ('yes', '번역·다듬은 자막 있음'), ('no', '번역·다듬은 자막 없음')),
    'added_preset': (('', '추가일 전체'), ('today', '오늘'), ('7', '최근 7일'), ('30', '최근 30일'), ('custom', '직접 지정')),
    'modified_preset': (('', '수정한 날짜 전체'), ('today', '오늘'), ('7', '최근 7일'), ('30', '최근 30일'), ('custom', '직접 지정')),
    'viewed_preset': (('', '마지막 시청 전체'), ('today', '오늘'), ('7', '최근 7일'), ('30', '최근 30일'), ('custom', '직접 지정')),
    'sort': (('title', '제목'), ('added', '추가일'), ('modified', '수정한 날짜'), ('viewed', '마지막 시청'), ('duration', '길이'), ('count', '시청 횟수')),
    'card_size': (('small', '작게'), ('medium', '보통'), ('large', '크게')),
}


class LibraryViewOptions(TypedDict):
    query: str
    # 폴더 패널이 열려 있는지. 여닫기는 자리만 바꾸고 고른 폴더(folder)는 그대로 적용된다.
    folders_open: bool
    # 고른 폴더. 비어 있으면 영상 전체다.
    folder: str
    # 고른 폴더의 하위 폴더에 든 영상까지 한데 보일지. 꺼져 있으면 하위 폴더는 폴더 카드로, 영상은 그 폴더에 바로 든 것만 보인다.
    include_subfolders: bool
    tags: list[int]
    viewing: str
    original: str
    translated: str
    external: bool
    highlights: bool
    missing: bool
    added_preset: str
    added_from: str
    added_to: str
    modified_preset: str
    modified_from: str
    modified_to: str
    viewed_preset: str
    viewed_from: str
    viewed_to: str
    sort: str
    descending: bool
    card_size: str
    # 기본 펼침(감시 폴더는 펼침, 그 아래 폴더는 접힘)과 반대로 둔 폴더. 새로 생긴 폴더는 기본 펼침을 따른다.
    toggled_folders: list[str]
    folder_panel_width: float


def default_options() -> LibraryViewOptions:
    return dict(query='', folders_open=False, folder='', include_subfolders=False, tags=[], viewing='', original='', translated='',
                external=False, highlights=False, missing=False, added_preset='', added_from='', added_to='',
                modified_preset='', modified_from='', modified_to='',
                viewed_preset='', viewed_from='', viewed_to='', sort='title', descending=False, card_size='medium',
                toggled_folders=[], folder_panel_width=FOLDER_PANEL_WIDTH['default'])


FILTER_DEFAULTS = {key: value for key, value in default_options().items()
                   if key not in ('folders_open', 'folder', 'include_subfolders', 'sort', 'descending', 'card_size', 'toggled_folders', 'folder_panel_width')}


def upgrade_options(value):
    """v1.2.0까지의 보기 조건(mode·collapsed_folders)을 지금 모양으로 바꿔 읽는다.

    옛 보기 조건은 패널을 닫으면(mode='all') 고른 폴더를 적용하지 않았다. 지금은 닫아도 적용하므로, 닫혀 있던 값은
    고른 폴더를 비워 업데이트 뒤에도 같은 영상이 보이게 한다. 접힌 폴더 목록은 버려 새 기본 펼침으로 시작한다.
    저장된 값을 한 번 옮기지 않고 읽을 때마다 바꾼다. 보기 조건은 백업에 함께 담겨, 옛 백업을 복원하면 옛 모양이 다시 들어온다.
    """
    if not isinstance(value, dict) or not value.keys() & {'mode', 'collapsed_folders'}:
        return value
    value = dict(value)
    opened = value.pop('mode', 'all') == 'folders'
    value.pop('collapsed_folders', None)
    value.setdefault('folders_open', opened)
    if not opened:
        value['folder'] = ''
    return value


def normalize_options(value) -> LibraryViewOptions:
    if not isinstance(value, dict):
        raise ValueError('라이브러리 보기 조건이 올바르지 않습니다.')
    result = default_options()
    if value.keys() - result.keys():
        raise ValueError('알 수 없는 라이브러리 조건입니다.')
    for key, item in value.items():
        if key == 'tags':
            if not isinstance(item, list) or any(type(t) is not int or t <= 0 for t in item):
                raise ValueError('태그 목록이 올바르지 않습니다.')
            item = sorted(set(item))
        elif key == 'toggled_folders':
            if not isinstance(item, list) or any(not isinstance(t, str) for t in item):
                raise ValueError('폴더 펼침 목록이 올바르지 않습니다.')
            item = sorted(set(item))
        elif key == 'folder_panel_width':
            # JSON은 13.0을 13으로 보낸다. 정수도 받되 참·거짓과 유한하지 않은 값은 받지 않는다.
            if type(item) not in (int, float) or item != item or item in (float('inf'), float('-inf')):
                raise ValueError('폴더 패널 폭이 올바르지 않습니다.')
            item = min(FOLDER_PANEL_WIDTH['max'], max(FOLDER_PANEL_WIDTH['min'], float(item)))
        elif type(item) is not type(result[key]):
            raise ValueError('라이브러리 조건의 형식이 올바르지 않습니다.')
        if key in CHOICES and item not in dict(CHOICES[key]):
            raise ValueError('지원하지 않는 라이브러리 조건입니다.')
        if key.endswith(('_from', '_to')) and item:
            date.fromisoformat(item)
        result[key] = item
    for prefix in ('added', 'modified', 'viewed'):
        start, end = result[prefix + '_from'], result[prefix + '_to']
        if result[prefix + '_preset'] == 'custom' and start and end and start > end:
            raise ValueError('시작 날짜는 끝 날짜보다 늦을 수 없습니다.')
    return result


def matches_title_tags(title, video_tags, query, required_tags):
    return query in title and required_tags <= video_tags


class LibraryFolderCard(TypedDict):
    """격자에 영상 카드와 나란히 놓이는 하위 폴더 하나. id·name·path는 폴더 패널의 그 폴더와 같다."""
    id: str
    name: str
    path: str
    # 하위 폴더까지 합친 영상 가운데 지금 필터에 맞는 수. 필터가 없으면 폴더 패널의 수와 같다.
    count: int
    # 바로 아래 폴더 가운데 지금 필터에 맞는 영상이 (하위 어디에든) 든 폴더 수. 들어가면 보일 폴더 카드 수와 같고, 필터가 없으면 바로 아래 폴더 전부다.
    folders: int
    # 하위 폴더까지 합친 영상 가운데 가장 최근에 추가한 날(로컬 날짜, YYYY-MM-DD).
    added: str


class LibraryFolderResume(TypedDict):
    """폴더에서 바로 재생할 영상 하나. 그 폴더와 하위 폴더의 영상 가운데 지금 필터에 맞는 것에서 고른다."""
    folder: str
    # resume: 가장 최근에 본 영상이 보다 만 영상이라 그 영상을 이어 본다. next: 다 본 영상이라 아직 다 안 본 다음 영상을 본다.
    kind: str
    video: int
    title: str
    # resume일 때만 있다. 이어볼 위치(초)와 그 위치가 영상 길이의 몇 %인지다.
    resume_point: float | None
    stopped_percent: float | None


# 폴더에서 바로 재생하는 동작의 종류(LibraryFolderResume.kind)와 화면에 보이는 이름.
FOLDER_RESUME_KINDS = {'resume': '이어보기', 'next': '다음 화'}


class LibraryFolder(TypedDict):
    id: str
    parent: str
    name: str
    path: str
    count: int
    depth: int
    # folder: 등록된 위치로 만든 폴더. direct·missing: 위치로 만든 폴더가 아닌 묶음(직접 추가·파일 없음)으로, 트리 맨 아래에 따로 놓인다.
    kind: str


# 위치로 만든 폴더가 아닌 묶음. 폴더 ID이자 kind이고, 값은 화면에 보이는 이름이다.
FOLDER_GROUPS = {'direct': '직접 추가', 'missing': '파일 없음'}


def nearest_folder(folder_id, known):
    """사라진 폴더 대신 고를 폴더. 같은 감시 폴더 안에서 남아 있는 가장 가까운 상위 폴더이고, 없으면 영상 전체('')다."""
    root, separator, path = folder_id.partition('|')
    if not separator:
        return ''
    root, path = PurePath(root), PurePath(path)
    while path != root and root in path.parents:
        path = path.parent
        if f'{root}|{path}' in known:
            return f'{root}|{path}'
    return ''


class LibraryChipRange(TypedDict):
    """직접 지정한 날짜 범위. ISO 날짜이고 비어 있는 끝은 None이다. 표시 모양은 화면이 정한다."""
    start: str | None
    end: str | None


class LibraryChip(TypedDict):
    key: str
    label: str
    range: LibraryChipRange | None
    reset: LibraryViewOptions


def filter_chips(options, tags) -> list[LibraryChip]:
    chips = []
    if options['query']:
        chips.append(dict(key='query', label='제목: ' + options['query'], range=None))
    for key in ('viewing', 'original', 'translated'):
        if options[key]:
            chips.append(dict(key=key, label=dict(CHOICES[key])[options[key]], range=None))
    for key, label in (('external', '외부 자막 있음'), ('highlights', '하이라이트 있음'), ('missing', '파일 없음')):
        if options[key]:
            chips.append(dict(key=key, label=label, range=None))
    for prefix, label in (('added', '추가일'), ('modified', '수정한 날짜'), ('viewed', '마지막 시청')):
        preset = options[prefix + '_preset']
        start, end = options[prefix + '_from'], options[prefix + '_to']
        if preset == 'custom' and (start or end):
            # 직접 지정 범위는 이름만 넣고 날짜는 범위로 넘긴다. 화면이 '이름: 날짜 ~ 날짜'로 보인다.
            chips.append(dict(key=prefix + '_preset', label=label, range=dict(start=start or None, end=end or None)))
        elif preset and preset != 'custom':
            chips.append(dict(key=prefix + '_preset', label=f"{label}: {dict(CHOICES[prefix + '_preset'])[preset]}", range=None))
    for tag_id in options['tags']:
        if tag_id in tags:
            chips.append(dict(key=f'tag:{tag_id}', label=tags[tag_id], range=None))
    for chip in chips:
        key = chip['key']
        reset = dict(options)
        if key.startswith('tag:'):
            reset['tags'] = [tid for tid in options['tags'] if tid != int(key[4:])]
        else:
            reset[key] = FILTER_DEFAULTS[key]
            if key.endswith('_preset'):
                reset[key.replace('_preset', '_from')] = ''
                reset[key.replace('_preset', '_to')] = ''
        chip['reset'] = reset
    return chips


def date_range(preset, start, end, today):
    """프리셋이나 직접 지정 범위를 로컬 날짜 경계로 바꾼다. 양 끝 날짜를 포함한다."""
    if preset in ('today', '7', '30'):
        days = 1 if preset == 'today' else int(preset)
        return today - timedelta(days=days - 1), today
    if preset == 'custom':
        return (date.fromisoformat(start) if start else None,
                date.fromisoformat(end) if end else None)
    return None, None


def local_date(value):
    """시각을 로컬 날짜로 바꾼다. 플랫폼이 변환하지 못하는 값은 모름(None)으로 본다."""
    if value is None:
        return None
    try:
        return value.astimezone().date()
    except (OSError, OverflowError, ValueError):
        return None


@dataclass
class LibraryViewIndex:
    snapshot: object
    folders: list[LibraryFolder]
    members: dict[str, set[int]]
    original: set[int]
    translated: set[int]
    external: set[int]
    highlights: set[int]
    titles: dict[int, str]
    tags: dict[int, set[int]]
    # 폴더마다 그 폴더에 바로 든 영상(위치의 바로 위 폴더). members는 하위 폴더까지 합친 묶음이다.
    # 위치로 만든 폴더가 아닌 묶음(직접 추가·파일 없음)은 든 영상 전부가 바로 든 영상이다.
    direct: dict[str, set[int]] = field(default_factory=dict)
    # 폴더마다 바로 든 영상을 제목의 자연 정렬(숫자를 수로 읽음)로 늘어놓은 것. 처음 물을 때 만들어 이 색인이 사는 동안 둔다.
    natural_order: dict[str, list[int]] = field(default_factory=dict, init=False, repr=False, compare=False)

    def shows_folder_cards(self, options) -> bool:
        """고른 폴더의 하위 폴더를 폴더 카드로 보이는 보기인가. 영상 전체와 직접 추가·파일 없음에는 폴더 카드가 없고,
        "하위 폴더 포함"을 켰거나 검색어가 있으면 폴더 카드 대신 하위 폴더의 영상까지 보인다."""
        folder = options['folder']
        return bool(folder) and folder not in FOLDER_GROUPS and not options['include_subfolders'] and not options['query'].strip()

    def holding_folders(self, video_id) -> list[LibraryFolder]:
        """그 영상이 바로 든 폴더. 폴더 패널과 같은 순서다. 위치가 여럿이면 여럿이고, 감시 폴더 밖의 위치는 직접 추가, 위치가 없으면 파일 없음이다.

        감시 폴더가 겹쳐(바깥 폴더와 그 안의 폴더를 둘 다 감시) 같은 위치가 트리에 두 번 있으면 가장 안쪽 감시 폴더의 것 하나만 준다."""
        holding = [node for node in self.folders if video_id in self.direct.get(node['id'], ())]
        nearest = {}
        for node in holding:
            if node['path'] not in nearest or node['depth'] < nearest[node['path']]['depth']:
                nearest[node['path']] = node
        return [node for node in holding if nearest[node['path']] is node]

    def select(self, options, now) -> list[int]:
        """보기 조건에 맞아 격자에 보이는 영상."""
        return self.view(options, now)[0]

    def view(self, options, now) -> tuple[list[int], list[LibraryFolderCard]]:
        """격자에 보일 영상과 그 앞에 놓일 폴더 카드. 폴더 카드는 폴더 패널과 같은 순서다.

        폴더 카드를 보이는 보기에서는 영상이 그 폴더에 바로 든 것만이고, 필터에 맞는 영상이 하위 어디에든 있는 폴더만 카드로 나온다."""
        options = normalize_options(options)
        ids = self.folder_scope(options, now)
        if not self.shows_folder_cards(options):
            return ids, []
        folder, matching = options['folder'], set(ids)
        children = {}
        for node in self.folders:
            children.setdefault(node['parent'], []).append(node)
        registered = {video.id: video.registered_at for video in self.snapshot.videos}
        cards = []
        for node in children.get(folder, ()):
            found = self.members[node['id']] & matching
            if found:
                added = local_date(max(registered[vid] for vid in self.members[node['id']]))
                inside = sum(1 for child in children.get(node['id'], ()) if self.members[child['id']] & matching)
                cards.append(dict(id=node['id'], name=node['name'], path=node['path'], count=len(found),
                                  folders=inside, added=added.isoformat() if added else ''))
        direct = self.direct.get(folder, set())
        return [vid for vid in ids if vid in direct], cards

    def _filter(self, options, now):
        """영상이 검색어·태그·필터에 맞는지 가리는 함수와 영상별 수정한 날짜. 고른 폴더는 보지 않는다."""
        query = options['query'].strip().casefold()
        required_tags = set(options['tags'])
        ranges = {}
        today = now.astimezone().date()
        for prefix in ('added', 'modified', 'viewed'):
            ranges[prefix] = date_range(options[prefix + '_preset'], options[prefix + '_from'],
                                        options[prefix + '_to'], today)
        active = {prefix: bounds for prefix, bounds in ranges.items()
                  if bounds[0] is not None or bounds[1] is not None}
        # 수정한 날짜는 조건이나 정렬이 있을 때만, 영상마다 한 번만 계산해 재사용한다.
        modified = ({video.id: video.modified_at for video in self.snapshot.videos}
                    if 'modified' in active or options['sort'] == 'modified' else {})

        def matches(video):
            vid = video.id
            status = self.snapshot.statuses[vid]  # #96 공용 _ViewingState 계산 결과
            if not matches_title_tags(self.titles[vid], self.tags.get(vid, set()), query, required_tags):
                return False
            state = options['viewing']
            if state and not (not status.finished and not status.abandoned if state == 'unwatched' else getattr(status, state)):
                return False
            for key in ('original', 'translated'):
                if options[key] and ((vid in getattr(self, key)) != (options[key] == 'yes')):
                    return False
            if any(options[key] and vid not in getattr(self, key) for key in ('external', 'highlights')):
                return False
            if options['missing'] and not video.missing:
                return False
            for prefix, (start, end) in active.items():
                value = (modified[vid] if prefix == 'modified'
                         else video.registered_at if prefix == 'added' else status.last_viewed_at)
                day = local_date(value)
                if day is None or (start and day < start) or (end and day > end):
                    return False
            return True

        return matches, modified

    def folder_scope(self, options, now) -> list[int]:
        """고른 폴더와 그 하위 폴더의 영상 가운데 조건에 맞는 것을 지금 정렬로 줄 세운 목록(영상 전체면 모든 영상에서).
        "하위 폴더 포함"과 상관없다. 무작위 재생의 "이 폴더에서"가 이 목록에서 고른다."""
        options = normalize_options(options)
        # 고른 폴더는 폴더 패널이 닫혀 있어도 적용한다.
        members = self.members.get(options['folder'], set()) if options['folder'] else None
        matches, modified = self._filter(options, now)

        def sort_key(video):
            if options['sort'] == 'title':
                return self.titles[video.id]
            if options['sort'] == 'added':
                return video.registered_at.timestamp()
            if options['sort'] == 'modified':
                value = modified[video.id]
                return value.timestamp() if value else 0
            if options['sort'] == 'viewed':
                value = self.snapshot.statuses[video.id].last_viewed_at
                return value.timestamp() if value else 0
            if options['sort'] == 'duration':
                return video.duration
            stats = self.snapshot.video_statistics.get(video.id)
            return stats.viewing_count if stats else 0

        videos = sorted((v for v in self.snapshot.videos if (members is None or v.id in members) and matches(v)), key=lambda v: v.id)
        videos.sort(key=sort_key, reverse=options['descending'])
        if options['sort'] == 'viewed':
            videos.sort(key=lambda v: self.snapshot.statuses[v.id].last_viewed_at is None)
        elif options['sort'] == 'modified':
            videos.sort(key=lambda v: modified[v.id] is None)
        return [v.id for v in videos]

    def folder_resumes(self, options, now) -> list[LibraryFolderResume]:
        """위치로 만든 폴더마다 바로 이어 보거나 다음으로 볼 영상. 대상이 있는 폴더만 폴더 패널 순서로 담는다.

        범위는 그 폴더와 하위 폴더의 영상 가운데 조건에 맞는 것이다. 고른 폴더와 "하위 폴더 포함"은 상관없다.
        그 안에서 틀어보기를 뺀 시청이 가장 최근인 영상이 보다 만 영상이면 그 영상을 이어 보고, 다 본 영상이면 아직 다 안 본 다음 영상을 찾는다.
        시청은 스냅숏의 시청 상태만 본다."""
        matches, _ = self._filter(normalize_options(options), now)
        statuses = self.snapshot.statuses
        videos = {video.id: video for video in self.snapshot.videos}
        fits = {}

        def fitting(video_id):
            # 같은 영상을 그 영상이 든 폴더와 위쪽 폴더마다 다시 묻는다. 조건 판정은 영상마다 한 번만 한다.
            if video_id not in fits:
                fits[video_id] = matches(videos[video_id])
            return fits[video_id]

        positions = {node['id']: position for position, node in enumerate(self.folders)}
        holders = {}
        for node in self.folders:
            if node['kind'] == 'folder':
                for video_id in self.direct.get(node['id'], ()):
                    holders.setdefault(video_id, []).append(node)
        # 최근에 본 영상부터 그 영상이 든 폴더와 위쪽 폴더에 적는다. 이미 적힌 폴더는 위쪽 폴더도 모두 적혀 있다.
        latest = {}
        watched = sorted((video_id for video_id in holders if statuses[video_id].last_counted_at is not None),
                         key=lambda video_id: (statuses[video_id].last_counted_at, video_id), reverse=True)
        for video_id in watched:
            if fitting(video_id):
                for node in holders[video_id]:
                    while node['id'] not in latest:
                        latest[node['id']] = video_id
                        if not node['parent']:
                            break
                        node = self.folders[positions[node['parent']]]
        series = {video_id: group for group in self.snapshot.series for video_id in group.video_ids}

        def titles_in(folder_id):
            if folder_id not in self.natural_order:
                self.natural_order[folder_id] = sorted(self.direct.get(folder_id, ()), key=lambda video_id: (natural_title_key(self.titles[video_id]), video_id))
            return self.natural_order[folder_id]

        def following(folder, finished_id):
            """다 본 영상 다음에 볼 영상. 시리즈의 다음 볼 화가 먼저이고, 그다음은 그 영상이 바로 든 폴더의 제목 자연 정렬에서 뒤의 영상,
            그다음은 폴더 패널 순서로 뒤에 놓인 하위 폴더의 영상이다. 그 폴더 범위의 아직 다 안 본 영상만 고른다."""
            def unfinished(video_id):
                return video_id in self.members[folder['id']] and not statuses[video_id].finished and fitting(video_id)

            if finished_id in series:
                episode = next_episode(series[finished_id].video_ids, statuses)
                if episode is not None and unfinished(episode):
                    return episode
            first = positions[folder['id']]
            position = min(positions[node['id']] for node in holders[finished_id] if positions[node['id']] >= first)
            titles = titles_in(self.folders[position]['id'])
            titles = titles[titles.index(finished_id) + 1:]
            while True:
                found = next((video_id for video_id in titles if unfinished(video_id)), None)
                position += 1
                if found is not None or position == len(self.folders) or self.folders[position]['depth'] <= folder['depth']:
                    return found
                titles = titles_in(self.folders[position]['id'])

        resumes = []
        for folder in self.folders:
            video_id = latest.get(folder['id'])
            if video_id is None:
                continue
            status = statuses[video_id]
            if status.resume_point is not None:
                kind = 'resume'
            elif status.finished and (video_id := following(folder, video_id)) is not None:
                kind = 'next'
            else:
                continue
            resumes.append(dict(folder=folder['id'], kind=kind, video=video_id, title=videos[video_id].title,
                                resume_point=status.resume_point, stopped_percent=status.stopped_percent))
        return resumes


def name_watched_folders(roots):
    """감시 폴더 이름에 드라이브를 붙인다('영상 (D:)'). 그래도 같은 이름이 있으면 그 폴더들은 위치 전체를 이름으로 쓴다."""
    for node in roots:
        path = PurePath(node['path'])
        drive = path.drive.rstrip('\\/')
        if path.name and drive:
            node['name'] = f'{path.name} ({drive})'
    names = {}
    for node in roots:
        names.setdefault(node['name'].casefold(), []).append(node)
    for same in names.values():
        if len(same) > 1:
            for node in same:
                node['name'] = node['path']


def folder_trail(folder_id, watched_folders) -> list[LibraryFolder]:
    """맨 위 폴더부터 그 폴더까지의 길을 폴더 ID와 감시 폴더 목록만으로 낸다. 인덱스를 만들기 전인 첫 화면에서 쓴다.
    디스크와 DB의 영상을 읽지 않으므로 영상 수는 0이고, 그 폴더에 지금도 영상이 있는지는 보지 않는다.
    영상 전체('')이거나 감시 폴더가 아니게 된 위치면 비어 있다."""
    if folder_id in FOLDER_GROUPS:
        label = FOLDER_GROUPS[folder_id]
        return [dict(id=folder_id, parent='', name=label, path=label, count=0, depth=0, kind=folder_id)]
    root, separator, target = folder_id.partition('|')
    roots = [dict(name=folder.path.name or str(folder.path), path=str(folder.path)) for folder in watched_folders]
    names = {node['path']: node for node in roots}
    if not separator or root not in names or not PurePath(target).is_relative_to(root):
        return []
    name_watched_folders(roots)
    trail, parent, path = [], '', PurePath(root)
    for depth, part in enumerate(('', *PurePath(target).relative_to(root).parts)):
        if depth:
            path /= part
        key = f'{root}|{path}'
        trail.append(dict(id=key, parent=parent, name=path.name if depth else names[root]['name'], path=str(path), count=0, depth=depth, kind='folder'))
        parent = key
    return trail


def build_index(snapshot, watched_folders, connect):
    """디스크와 자막 본문을 읽지 않는다. 각 존재 검사는 인덱스에서 첫 행만 찾는다."""
    with connect() as db:
        rows = db.execute('''SELECT v.id,
            EXISTS(SELECT 1 FROM transcripts t WHERE t.video_id=v.id),
            EXISTS(SELECT 1 FROM transcripts t JOIN transcript_lines l ON l.transcript_id=t.id
                   JOIN translation_lines tr ON tr.line_id=l.id WHERE t.video_id=v.id AND tr.source=?),
            EXISTS(SELECT 1 FROM external_subtitle_files f JOIN external_subtitles s ON s.file_id=f.id
                   JOIN external_subtitle_lines l ON l.subtitle_id=s.id WHERE f.video_id=v.id),
            EXISTS(SELECT 1 FROM highlights h WHERE h.video_id=v.id)
            FROM videos v WHERE v.excluded=0''', (TRANSCRIPT,)).fetchall()
    presence = [{r[0] for r in rows if r[column]} for column in range(1, 5)]
    nodes, members, direct_members = {}, {}, {}
    roots = [f.path for f in watched_folders]
    for video in snapshot.videos:
        direct = False
        for location in video.locations:
            matching = [root for root in roots if location.path.is_relative_to(root)]
            direct = direct or not matching
            for root in matching:
                parent = ''
                parts = location.path.parent.relative_to(root).parts
                path = root
                for depth in range(len(parts) + 1):
                    if depth:
                        path /= parts[depth - 1]
                    key = f'{root}|{path}'
                    nodes[key] = dict(id=key, parent=parent, name=path.name or str(path), path=str(path), count=0, depth=depth, kind='folder')
                    members.setdefault(key, set()).add(video.id)
                    parent = key
                direct_members.setdefault(parent, set()).add(video.id)
        for key, include in (('direct', direct), ('missing', video.missing)):
            if include:
                nodes[key] = dict(id=key, parent='', name=FOLDER_GROUPS[key], path=FOLDER_GROUPS[key], count=0, depth=0, kind=key)
                members.setdefault(key, set()).add(video.id)
                direct_members.setdefault(key, set()).add(video.id)
    name_watched_folders([node for node in nodes.values() if node['kind'] == 'folder' and not node['parent']])
    children = {}
    for node in nodes.values():
        node['count'] = len(members[node['id']])
        children.setdefault(node['parent'], []).append(node)
    folders = []
    def visit(parent):
        # 직접 추가·파일 없음은 감시 폴더 사이에 섞지 않고 맨 아래에 둔다.
        for node in sorted(children.get(parent, []), key=lambda n: (n['kind'] != 'folder', natural_title_key(n['name'].casefold()), n['id'])):
            folders.append(node)
            visit(node['id'])
    visit('')
    return LibraryViewIndex(snapshot, folders, members, *presence,
                            {v.id: v.title.casefold() for v in snapshot.videos},
                            {vid: {t.id for t in tags} for vid, tags in snapshot.tags.items()}, direct_members)
