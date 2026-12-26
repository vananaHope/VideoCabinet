"""폴더 패널의 글자로 찾기와 모두 펴기·접기의 판정을 Qt 창 없이 검사한다."""
import pytest

from test_web_highlight_rendering import check_rendering

pytestmark = pytest.mark.frontend_tools


def test_typed_text_matches_names_by_keystroke_order():
    check_rendering(r"""
      const {typedKey, findTyped} = load('@/lib/type-ahead');
      // 한글 음절은 친 순서의 낱자로 풀린다. 겹모음·겹받침은 두 번 친 것이고 쌍자음은 키 하나다.
      assert.strictEqual(typedKey('애니'), 'ㅇㅐㄴㅣ');
      assert.strictEqual(typedKey('과'), 'ㄱㅗㅏ');
      assert.strictEqual(typedKey('값'), 'ㄱㅏㅂㅅ');
      assert.strictEqual(typedKey('ㅄ'), 'ㅂㅅ');
      assert.strictEqual(typedKey('밖'), 'ㅂㅏㄲ');
      assert.strictEqual(typedKey('Movie 2화'), 'movie 2ㅎㅗㅏ');

      const names = ['영상 전체', '감시 (D:)', '애니', '2화', '10화', '영화', 'Movies', 'music', '직접 추가'];
      const find = (typed, current = 0) => names[findTyped(names, typed, current)];
      // "애니"를 치는 동안의 조합 글자(ㅇ → 애 → 앤 → 애니)마다 맞는 폴더에 머문다. 조합 중의 "앤"은 다음 글자의 첫소리를 받침으로 갖고 있다.
      assert.strictEqual(find('ㅇ'), '애니');
      for (const typed of ['애', '앤', '애니']) assert.strictEqual(find(typed, 2), '애니');
      // 맞지 않게 되면 그 뒤에서 찾는다. "영"은 영화다(지금 고른 영상 전체는 이미 맞으므로 그대로 둔다).
      assert.strictEqual(find('여', 2), '영화');
      assert.strictEqual(find('영', 0), '영상 전체');
      assert.strictEqual(find('영호', 0), '영화');
      // 같은 글자를 거듭 치면 그 글자로 시작하는 폴더를 돌아가며 고른다.
      assert.strictEqual(find('m', 0), 'Movies');
      assert.strictEqual(find('mm', 6), 'music');
      assert.strictEqual(find('mmm', 7), 'Movies');
      assert.strictEqual(find('ㅇㅇ', 2), '영화');
      // 영문은 대소문자를 가리지 않고, 여러 글자는 지금 폴더부터 찾는다.
      assert.strictEqual(find('MU', 6), 'music');
      assert.strictEqual(find('mo', 6), 'Movies');
      assert.strictEqual(find('1', 0), '10화');
      // 없는 이름과 빈 글자(공백뿐)는 아무 데도 가지 않는다.
      assert.strictEqual(findTyped(names, 'zzz', 0), -1);
      assert.strictEqual(findTyped(names, '  ', 0), -1);
      assert.strictEqual(findTyped([], 'a', -1), -1);
    """)


SYLLABLE_NAMES = r"""
  const {typedKey, findTyped} = load('@/lib/type-ahead');
  const names = ['영상 전체', '가가호호', '가나다', '각도', '나비', '가을', '감자', '과자', '과일', 'abab', 'ab'];
  const find = (typed, current) => names[findTyped(names, typed, current)];
"""


def test_one_hangul_syllable_stays_on_a_folder_that_starts_with_its_letters():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(find('가', 2), '가나다');
      assert.strictEqual(find('가', 3), '각도');
      assert.strictEqual(find('가', 4), '가을');
    """)


def test_repeating_a_hangul_syllable_cycles_folders_whose_first_syllable_is_it():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(find('가가', 2), '가을');
      assert.strictEqual(find('가가가', 5), '가가호호');
    """)


def test_repeated_hangul_syllable_is_not_read_as_the_start_of_a_longer_name():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(find('가가', 1), '가나다');
      assert.strictEqual(find('가가가가', 1), '가나다');
    """)


def test_repeated_hangul_syllable_cycles_the_same_when_typed_text_is_already_letters():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(typedKey('가가'), 'ㄱㅏㄱㅏ');
      assert.strictEqual(find(typedKey('가가'), 2), '가을');
      assert.strictEqual(find(typedKey('가가가'), 5), '가가호호');
    """)


def test_repeating_a_hangul_syllable_with_two_vowels_or_a_final_consonant_cycles_too():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(find('과과', 7), '과일');
      assert.strictEqual(find('과과과', 8), '과자');
      assert.strictEqual(find('각각', 0), '각도');
      assert.strictEqual(find('감감', 6), '감자');
    """)


def test_half_typed_next_syllable_goes_nowhere_when_no_folder_starts_with_it():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(findTyped(names, '가각', 5), -1);
      assert.strictEqual(findTyped(names, '낙', 4), -1);
    """)


def test_another_letter_after_a_repeated_hangul_syllable_is_read_as_one_name_again():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(find('가갛', 5), '가가호호');
      assert.strictEqual(find('가가호', 5), '가가호호');
    """)


def test_different_syllables_and_repeats_longer_than_one_syllable_are_read_as_one_name():
    check_rendering(SYLLABLE_NAMES + r"""
      assert.strictEqual(find('가나', 5), '가나다');
      assert.strictEqual(findTyped(names, '가나가나', 2), -1);
      assert.strictEqual(find('abab', 9), 'abab');
    """)


def test_typed_repeat_is_the_one_letter_typed_and_how_many_times():
    check_rendering(r"""
      const {typedRepeat} = load('@/lib/type-ahead');
      assert.deepStrictEqual(typedRepeat('가'), {letter: 'ㄱㅏ', times: 1, syllable: '가'});
      assert.deepStrictEqual(typedRepeat('가가'), {letter: 'ㄱㅏ', times: 2, syllable: '가'});
      assert.deepStrictEqual(typedRepeat('가가가'), {letter: 'ㄱㅏ', times: 3, syllable: '가'});
      assert.deepStrictEqual(typedRepeat('ㄱㅏㄱㅏ'), {letter: 'ㄱㅏ', times: 2, syllable: '가'});
      assert.deepStrictEqual(typedRepeat('각'), {letter: 'ㄱㅏㄱ', times: 1, syllable: '각'});
      assert.deepStrictEqual(typedRepeat('가ㄱ'), {letter: 'ㄱㅏㄱ', times: 1, syllable: '각'});
      assert.deepStrictEqual(typedRepeat('각각'), {letter: 'ㄱㅏㄱ', times: 2, syllable: '각'});
      assert.deepStrictEqual(typedRepeat('과과'), {letter: 'ㄱㅗㅏ', times: 2, syllable: '과'});
      assert.deepStrictEqual(typedRepeat('ㄱ'), {letter: 'ㄱ', times: 1});
      assert.deepStrictEqual(typedRepeat('ㄱㄱㄱ'), {letter: 'ㄱ', times: 3});
      assert.deepStrictEqual(typedRepeat('m'), {letter: 'm', times: 1});
      assert.deepStrictEqual(typedRepeat('MM'), {letter: 'm', times: 2});
      for (const typed of ['', ' ', '가각', '가나', '가나가나', 'ab', 'abab']) assert.strictEqual(typedRepeat(typed), undefined, typed);
    """)


def test_expand_subtree_toggles_only_folders_that_have_children():
    check_rendering(r"""
      const {expandSubtree, isExpanded, ALL_VIDEOS} = load('@/lib/library-folders');
      const node = (id, parent, depth, kind = 'folder') => ({id, parent, depth, kind, name: id, path: id, count: 1});
      // 폴더 패널의 순서: 상위 폴더 바로 뒤에 그 하위 폴더.
      const folders = [node('A', '', 0), node('A/x', 'A', 1), node('A/x/1', 'A/x', 2), node('A/x/1/a', 'A/x/1', 3), node('A/y', 'A', 1),
        node('B', '', 0), node('B/z', 'B', 1), node('B/z/2', 'B/z', 2), node('direct', '', 0, 'direct')];
      const open = toggled => folders.filter(folder => folders.some(child => child.parent === folder.id) && isExpanded(folder, new Set(toggled))).map(folder => folder.id);
      // 기본 펼침은 감시 폴더만이다.
      assert.deepStrictEqual(open([]), ['A', 'B']);
      // 한 폴더 아래를 모두 펴면 그 폴더와 그 아래만 펴지고, 하위 폴더가 없는 폴더는 건드리지 않는다.
      const expanded = expandSubtree(folders, [], 'A/x', true);
      assert.deepStrictEqual(expanded.sort(), ['A/x', 'A/x/1']);
      assert.deepStrictEqual(open(expanded), ['A', 'A/x', 'A/x/1', 'B']);
      // 모두 접으면 그 폴더와 그 아래만 접힌다. 다른 감시 폴더는 그대로다.
      assert.deepStrictEqual(open(expandSubtree(folders, expanded, 'A', false)), ['B']);
      // 영상 전체에서는 트리 전체다.
      const everything = expandSubtree(folders, [], ALL_VIDEOS, true);
      assert.deepStrictEqual(open(everything), ['A', 'A/x', 'A/x/1', 'B', 'B/z']);
      assert.deepStrictEqual(open(expandSubtree(folders, everything, ALL_VIDEOS, false)), []);
      // 이미 그 상태면 그대로이고, 없는 폴더는 아무것도 바꾸지 않는다.
      assert.deepStrictEqual(expandSubtree(folders, expanded, 'A/x', true).sort(), expanded.sort());
      assert.deepStrictEqual(expandSubtree(folders, ['A/y'], 'nowhere', true), ['A/y']);
    """)
