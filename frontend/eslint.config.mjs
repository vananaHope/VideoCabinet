import { readdirSync } from "node:fs"
import { plugin as shadcn } from "@shadcn/lint"
import tsParser from "@typescript-eslint/parser"
import { defineConfig } from "eslint/config"

const pageFiles = readdirSync(new URL("./src/pages/", import.meta.url)).filter(name => name.endsWith("Page.tsx"))
const channel = file => file.slice(0, -"Page.tsx".length).toLowerCase()
const pageBridgeRules = pageFiles.map(file => {
  const others = pageFiles.map(channel).filter(name => name !== channel(file))
  const property = `Property[key.name=/^(${others.join("|")})$/]`
  const message = `페이지는 자기 채널(${channel(file)})과 공통 shell 브리지만 쓴다. 다른 페이지 채널(${others.join(", ")})을 받지 말고 탭 이동 같은 페이지 사이 일은 shell(예: shell.navigate)로 한다.`
  return {
    files: [`src/pages/${file}`],
    rules: {
      "no-restricted-syntax": ["error",
        { selector: `CallExpression[callee.object.callee.name='connectBridge'] > :function > ObjectPattern > ${property}`, message },
        { selector: `VariableDeclarator[init.argument.callee.name='connectBridge'] > ObjectPattern > ${property}`, message },
        { selector: `MemberExpression[object.argument.callee.name='connectBridge'][property.name=/^(${others.join("|")})$/]`, message }]
    }
  }
})

export default defineConfig([
  { ignores: ["node_modules/**"] },
  { linterOptions: { noInlineConfig: true } },
  {
    files: ["**/*.{js,mjs,jsx,ts,tsx}"],
    languageOptions: { parser: tsParser, parserOptions: { ecmaFeatures: { jsx: true } } },
    plugins: { shadcn },
    settings: { shadcn: { componentImports: ["^@/components/"] } },
    rules: {
      "shadcn/no-restyle": ["error", { allow: ["layout"] }],
      "shadcn/no-raw-colors": "error",
      "shadcn/no-arbitrary-values": "error",
      "shadcn/no-inline-styles": "error",
      "shadcn/no-unknown-classes": "error",
      "shadcn/require-static-classes": "error"
    }
  },
  ...pageBridgeRules
])
