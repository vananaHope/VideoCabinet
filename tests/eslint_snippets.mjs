// frontend/의 ESLint 설정으로 표준 입력의 코드 조각을 검사한다.
// 입력: [{ "file": "src/pages/SearchPage.tsx", "code": "..." }], 출력: 조각마다 [{ ruleId, message, line, fatal }].
import { createRequire } from "node:module"
import { pathToFileURL } from "node:url"

const [frontend] = process.argv.slice(2)
const require = createRequire(pathToFileURL(`${frontend}/package.json`))
const { ESLint } = await import(pathToFileURL(require.resolve("eslint")).href)
const eslint = new ESLint({ cwd: frontend })

let input = ""
for await (const chunk of process.stdin) input += chunk
const results = []
for (const { file, code } of JSON.parse(input)) {
  const [result] = await eslint.lintText(code, { filePath: `${frontend}/${file}` })
  results.push(result.messages.map(({ ruleId, message, line, fatal }) => ({ ruleId, message, line, fatal: Boolean(fatal) })))
}
process.stdout.write(JSON.stringify(results))
