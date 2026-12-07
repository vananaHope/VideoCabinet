import { basename } from "node:path"
import { plugin as shadcn } from "@shadcn/lint"
import tsParser from "@typescript-eslint/parser"
import { defineConfig } from "eslint/config"

const BRIDGE_MODULE = /(^|\/)bridge$/

// 페이지 파일(src/pages/<Name>Page.tsx)이 connectBridge()로 받은 브리지 묶음에서 자기 채널과 shell만 꺼내는지 본다.
const pageBridgeChannels = {
  meta: { type: "problem", schema: [] },
  create(context) {
    const own = basename(context.filename).replace(/Page\.tsx$/, "").toLowerCase()
    const allowed = new Set([own, "shell"])
    const { sourceCode } = context

    const findVariable = (node, name) => {
      for (let scope = sourceCode.getScope(node); scope; scope = scope.upper) {
        const variable = scope.set.get(name)
        if (variable) return variable
      }
      return null
    }
    const bridgeImport = (variable, kind) => variable?.defs.some(def => def.type === "ImportBinding"
      && BRIDGE_MODULE.test(def.parent.source.value) && def.node.type === kind
      && (kind !== "ImportSpecifier" || (def.node.imported.name ?? def.node.imported.value) === "connectBridge"))
    const isConnectBridgeCall = node => {
      const callee = node.callee
      if (callee.type === "Identifier") return bridgeImport(findVariable(node, callee.name), "ImportSpecifier")
      return callee.type === "MemberExpression" && !callee.computed && callee.property.name === "connectBridge"
        && callee.object.type === "Identifier" && bridgeImport(findVariable(node, callee.object.name), "ImportNamespaceSpecifier")
    }

    const report = (node, name) => context.report({
      node,
      message: `페이지는 자기 채널(${own})과 공통 shell 브리지만 쓴다. ${name}은(는) 쓸 수 없다. 다른 페이지나 대화상자 일은 shell(예: shell.navigate) 또는 자기 채널 계약으로 한다.`
    })
    const checkName = (node, name) => { if (!allowed.has(name)) report(node, name) }
    const propertyName = (key, computed) => !computed && key.type === "Identifier" ? key.name
      : key.type === "Literal" && typeof key.value === "string" ? key.value : null
    const checkPattern = pattern => {
      if (pattern.type === "Identifier") {
        const variable = sourceCode.getDeclaredVariables(pattern.parent).find(item => item.name === pattern.name)
          ?? findVariable(pattern, pattern.name)
        for (const reference of variable?.references ?? []) {
          if (reference.identifier !== pattern && reference.isRead()) checkBundle(reference.identifier)
        }
      } else if (pattern.type === "ObjectPattern") {
        for (const property of pattern.properties) {
          if (property.type === "RestElement") report(property, "나머지 채널(...)")
          else checkName(property.key, propertyName(property.key, property.computed) ?? "계산된 채널 이름")
        }
      } else if (pattern.type === "AssignmentPattern") {
        checkPattern(pattern.left)
      }
    }
    // node는 브리지 묶음 값 자체(await connectBridge(), 그 값을 받은 변수, then 콜백 매개변수)다.
    function checkBundle(node) {
      const parent = node.parent
      if (parent.type === "MemberExpression" && parent.object === node) {
        checkName(parent.property, propertyName(parent.property, parent.computed) ?? "계산된 채널 이름")
      } else if (parent.type === "VariableDeclarator" && parent.init === node) {
        checkPattern(parent.id)
      } else if (parent.type === "AssignmentExpression" && parent.right === node) {
        checkPattern(parent.left)
      } else if (parent.type === "TSAsExpression" || parent.type === "TSNonNullExpression" || parent.type === "ChainExpression") {
        checkBundle(parent)
      }
    }

    return {
      CallExpression(node) {
        if (!isConnectBridgeCall(node)) return
        const parent = node.parent
        if (parent.type === "AwaitExpression") checkBundle(parent)
        const call = parent.parent
        if (parent.type === "MemberExpression" && parent.object === node && !parent.computed && parent.property.name === "then"
          && call.type === "CallExpression" && call.callee === parent) {
          const callback = call.arguments[0]
          if (callback && /Function/.test(callback.type) && callback.params[0]) checkPattern(callback.params[0])
        }
      }
    }
  }
}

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
  {
    files: ["src/pages/*Page.tsx"],
    plugins: { local: { rules: { "page-bridge-channels": pageBridgeChannels } } },
    rules: { "local/page-bridge-channels": "error" }
  }
])
