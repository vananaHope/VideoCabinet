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

/**
 * 친 글자에 맞는 항목의 순번. 없으면 -1이다. current는 지금 고른 항목의 순번이다.
 * 같은 글자만 거듭 쳤으면(ㅇ, ㅇㅇ, aaa) 그 글자로 시작하는 항목을 지금 것 다음부터 돌아가며 고른다.
 * 그 밖에는 지금 항목부터 찾아, 이미 맞는 항목이면 거기에 머문다.
 */
export function findTyped(names: readonly string[], typed: string, current: number): number {
  const key = [...typedKey(typed.trimStart())]
  if (!key.length) return -1
  const repeated = key.every(unit => unit === key[0])
  const prefix = repeated ? key[0] : key.join("")
  const start = repeated ? current + 1 : Math.max(0, current)
  for (let step = 0; step < names.length; step++) {
    const index = (start + step) % names.length
    if (typedKey(names[index]).startsWith(prefix)) return index
  }
  return -1
}
