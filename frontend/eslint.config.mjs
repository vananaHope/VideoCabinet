import { basename } from "node:path"
import { plugin as shadcn } from "@shadcn/lint"
import tsParser from "@typescript-eslint/parser"
import { defineConfig } from "eslint/config"

const BRIDGE_MODULE = /(^|\/)bridge$/

// 페이지 파일(src/pages/<Name>Page.tsx)이 connectBridge()로 받은 브리지 묶음에서 자기 채널과 shell만 꺼내는지 본다.
// 식마다 값의 종류를 거꾸로 풀어 본다: connect(connectBridge 함수) → promise(호출 결과) → bundle(await·then으로 받은 묶음).
const pageBridgeChannels = {
  meta: { type: "problem", schema: [] },
  create(context) {
    const own = basename(context.filename).replace(/Page\.tsx$/, "").toLowerCase()
    const allowed = new Set([own, "shell"])
    const { sourceCode } = context
    const WRAPPERS = new Set(["TSAsExpression", "TSNonNullExpression", "TSSatisfiesExpression", "TSTypeAssertion", "ChainExpression"])

    const findVariable = node => {
      for (let scope = sourceCode.getScope(node); scope; scope = scope.upper) {
        const variable = scope.set.get(node.name)
        if (variable) return variable
      }
      return null
    }
    const unwrap = node => WRAPPERS.has(node.type) ? unwrap(node.expression) : node
    const plainWrite = identifier => {
      const parent = identifier.parent
      return (parent.type === "VariableDeclarator" && parent.id === identifier)
        || (parent.type === "AssignmentExpression" && parent.left === identifier && parent.operator === "=")
    }

    // 정적으로 정해지는 문자열(리터럴, 식 없는 템플릿, 그런 값으로 초기화한 const). 모르면 null.
    function staticString(node, visited) {
      node = unwrap(node)
      if (node.type === "Literal") return typeof node.value === "string" ? node.value : null
      if (node.type === "TemplateLiteral") return node.expressions.length ? null : node.quasis[0].value.cooked
      if (node.type !== "Identifier") return null
      const variable = findVariable(node)
      if (!variable || visited.has(variable) || variable.defs.length !== 1) return null
      const [def] = variable.defs
      if (def.type !== "Variable" || def.parent.kind !== "const" || def.node.id !== def.name || !def.node.init) return null
      return staticString(def.node.init, new Set(visited).add(variable))
    }
    const keyName = (key, computed, visited = new Set()) =>
      !computed && key.type === "Identifier" ? key.name : staticString(key, visited)

    function variableKind(variable, visited) {
      if (visited.has(variable)) return null
      const next = new Set(visited).add(variable)
      for (const def of variable.defs) {
        if (def.type === "ImportBinding" && BRIDGE_MODULE.test(def.parent.source.value)) {
          if (def.node.type === "ImportNamespaceSpecifier") return "namespace"
          if (def.node.type === "ImportSpecifier" && (def.node.imported.name ?? def.node.imported.value) === "connectBridge") return "connect"
        }
        if (def.type === "Parameter" && def.node.params[0] === def.name && thenCallback(def.node, next)) return "bundle"
      }
      for (const reference of variable.references) {
        if (reference.isWrite() && reference.writeExpr && plainWrite(reference.identifier)) {
          const kind = expressionKind(reference.writeExpr, next)
          if (kind) return kind
        }
      }
      return null
    }
    function expressionKind(node, visited) {
      node = unwrap(node)
      switch (node.type) {
        case "Identifier": {
          const variable = findVariable(node)
          return variable ? variableKind(variable, visited) : null
        }
        case "MemberExpression":
          return expressionKind(node.object, visited) === "namespace" && keyName(node.property, node.computed, visited) === "connectBridge"
            ? "connect" : null
        case "CallExpression":
          return expressionKind(node.callee, visited) === "connect" ? "promise" : null
        case "AwaitExpression":
          return ["promise", "bundle"].includes(expressionKind(node.argument, visited)) ? "bundle" : null
        case "AssignmentExpression":
          return node.operator === "=" ? expressionKind(node.right, visited) : null
        case "SequenceExpression":
          return expressionKind(node.expressions.at(-1), visited)
        default:
          return null
      }
    }
    // fn이 promise.then(fn)의 콜백이면 첫 매개변수가 묶음이다.
    function thenCallback(fn, visited) {
      const call = fn.parent
      if (call?.type !== "CallExpression" || call.arguments[0] !== fn) return false
      const callee = unwrap(call.callee)
      return callee.type === "MemberExpression" && keyName(callee.property, callee.computed, visited) === "then"
        && expressionKind(callee.object, visited) === "promise"
    }

    const report = (node, name) => context.report({
      node,
      message: `페이지는 자기 채널(${own})과 공통 shell 브리지만 쓴다. ${name}은(는) 쓸 수 없다. 다른 페이지나 대화상자 일은 shell(예: shell.navigate) 또는 자기 채널 계약으로 한다.`
    })
    const checkName = (node, name) => { if (!allowed.has(name)) report(node, name ?? "계산된 채널 이름") }
    // 구조 분해 패턴이 묶음을 받는지: 선언·대입의 오른쪽, 또는 then 콜백의 첫 매개변수.
    const patternReceivesBundle = pattern => {
      let target = pattern
      let parent = pattern.parent
      if (parent.type === "AssignmentPattern" && parent.left === pattern) [target, parent] = [parent, parent.parent]
      if (parent.type === "VariableDeclarator" && parent.id === target) return parent.init && expressionKind(parent.init, new Set()) === "bundle"
      if (parent.type === "AssignmentExpression" && parent.left === target) return expressionKind(parent.right, new Set()) === "bundle"
      return /Function/.test(parent.type) && parent.params[0] === target && thenCallback(parent, new Set())
    }

    return {
      MemberExpression(node) {
        if (expressionKind(node.object, new Set()) === "bundle") checkName(node.property, keyName(node.property, node.computed))
      },
      ObjectPattern(node) {
        if (!patternReceivesBundle(node)) return
        for (const property of node.properties) {
          if (property.type === "RestElement") report(property, "나머지 채널(...)")
          else checkName(property.key, keyName(property.key, property.computed))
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
