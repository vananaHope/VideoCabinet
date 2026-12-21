/**
 * 글자로 찾기. 목록에서 글자를 치면 그 이름으로 시작하는 항목으로 간다(Windows 탐색기와 같다).
 *
 * 한글은 음절이 아니라 친 순서의 낱자로 견준다. 조합 중인 글자는 다음 글자의 첫소리를 받침으로 잠깐 갖고 있어서
 * ("애니"를 치는 도중의 "앤"), 음절 그대로 견주면 치는 동안 맞는 이름을 놓쳤다가 다시 찾는다.
 */
const INITIALS = [..."ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"]
const MEDIALS = ["ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅗㅏ", "ㅗㅐ", "ㅗㅣ", "ㅛ", "ㅜ", "ㅜㅓ", "ㅜㅔ", "ㅜㅣ", "ㅠ", "ㅡ", "ㅡㅣ", "ㅣ"]
const FINALS = ["", "ㄱ", "ㄲ", "ㄱㅅ", "ㄴ", "ㄴㅈ", "ㄴㅎ", "ㄷ", "ㄹ", "ㄹㄱ", "ㄹㅁ", "ㄹㅂ", "ㄹㅅ", "ㄹㅌ", "ㄹㅍ", "ㄹㅎ", "ㅁ", "ㅂ", "ㅂㅅ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]
// 음절이 되기 전의 겹모음·겹받침 낱자도 두 번 친 것으로 푼다. 쌍자음(ㄲ·ㅆ 등)은 키 하나라 그대로 둔다.
const COMPOUNDS: Record<string, string> = {
  "ㅘ": "ㅗㅏ", "ㅙ": "ㅗㅐ", "ㅚ": "ㅗㅣ", "ㅝ": "ㅜㅓ", "ㅞ": "ㅜㅔ", "ㅟ": "ㅜㅣ", "ㅢ": "ㅡㅣ",
  "ㄳ": "ㄱㅅ", "ㄵ": "ㄴㅈ", "ㄶ": "ㄴㅎ", "ㄺ": "ㄹㄱ", "ㄻ": "ㄹㅁ", "ㄼ": "ㄹㅂ", "ㄽ": "ㄹㅅ", "ㄾ": "ㄹㅌ", "ㄿ": "ㄹㅍ", "ㅀ": "ㄹㅎ", "ㅄ": "ㅂㅅ",
}
const SYLLABLES = 0xac00
const SYLLABLE_COUNT = 11172

/** 견줄 때 쓰는 모양. 영문은 소문자로, 한글 음절은 친 순서의 낱자로 푼다. */
export function typedKey(text: string): string {
  let key = ""
  for (const char of text.normalize("NFC").toLowerCase()) {
    const code = char.charCodeAt(0) - SYLLABLES
    if (char.length === 1 && code >= 0 && code < SYLLABLE_COUNT) key += INITIALS[Math.floor(code / 588)] + MEDIALS[Math.floor(code % 588 / 28)] + FINALS[code % 28]
    else key += COMPOUNDS[char] ?? char
  }
  return key
}

function singleSyllable(key: string): string | undefined {
  const initial = INITIALS.indexOf(key[0])
  if (initial < 0) return undefined
  for (const [medial, vowels] of MEDIALS.entries()) {
    const final = key.startsWith(vowels, 1) ? FINALS.indexOf(key.slice(1 + vowels.length)) : -1
    if (final >= 0) return String.fromCharCode(SYLLABLES + initial * 588 + medial * 28 + final)
  }
  return undefined
}

/** 같은 것만 거듭 친 낱자열이면 그 하나. 낱자·영문·숫자는 한 번만 쳐도 되고, 한글 완성 음절은 두 번 이상 쳤을 때다. */
function repeatedUnit(key: string): string | undefined {
  const units = [...key]
  if (units.every(unit => unit === units[0])) return units[0]
  for (let size = 2; size * 2 <= key.length; size++) {
    const unit = key.slice(0, size)
    if (key.length % size === 0 && key === unit.repeat(key.length / size) && singleSyllable(unit)) return unit
  }
  return undefined
}

/**
 * 같은 글자를 거듭 친 것이면(ㅇㅇ, aaa, 가가) 마지막 한 번을 치기 전의 글자. typedKey의 모양으로 준다.
 * 처음 한 번이거나 거듭 친 것이 아니면 없다.
 */
export function beforeLastRepeat(typed: string): string | undefined {
  const key = typedKey(typed.trimStart())
  const unit = repeatedUnit(key)
  return unit !== undefined && key.length > unit.length ? key.slice(unit.length) : undefined
}

/**
 * 친 글자에 맞는 항목의 순번. 없으면 -1이다. current는 지금 고른 항목의 순번이다.
 * 같은 글자만 거듭 쳤으면(ㅇ, ㅇㅇ, aaa, 가가) 그 글자로 시작하는 항목을 지금 것 다음부터 돌아가며 고른다.
 * 한글 음절은 두 번째부터 거듭 친 것이다. 하나만 친 음절은 조합 중일 수 있어("간"을 치는 도중의 "가") 낱자로 견준다.
 * 그 밖에는 지금 항목부터 찾아, 이미 맞는 항목이면 거기에 머문다.
 */
export function findTyped(names: readonly string[], typed: string, current: number): number {
  const key = typedKey(typed.trimStart())
  if (!key) return -1
  const unit = repeatedUnit(key)
  const syllable = unit === undefined ? undefined : singleSyllable(unit)
  const matches = (name: string) => syllable ? name.normalize("NFC").startsWith(syllable) : typedKey(name).startsWith(unit ?? key)
  const start = unit === undefined ? Math.max(0, current) : current + 1
  for (let step = 0; step < names.length; step++) {
    const index = (start + step) % names.length
    if (matches(names[index])) return index
  }
  return -1
}
