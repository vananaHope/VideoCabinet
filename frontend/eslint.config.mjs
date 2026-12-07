import { basename } from "node:path"
import { plugin as shadcn } from "@shadcn/lint"
import tsParser from "@typescript-eslint/parser"
import { defineConfig } from "eslint/config"

const BRIDGE_MODULE = /(^|\/)bridge$/

// 페이지 파일(src/pages/<Name>Page.tsx)이 connectBridge()로 받은 브리지 묶음에서 자기 채널과 shell만 꺼내는지 본다.
// 식마다 값의 종류를 거꾸로 풀어 본다: connect(connectBridge 함수) → promise(호출 결과) → bundle(await·then으로 받은 묶음).
// 변수는 읽는 지점에 닿는 대입만 본다. 코드 경로 구간을 거슬러 가며 가장 최근 대입을 찾고, 분기·반복에서는 종류를 합친다.
const pageBridgeChannels = {
  meta: { type: "problem", schema: [] },
  create(context) {
    const own = basename(context.filename).replace(/Page\.tsx$/, "").toLowerCase()
    const allowed = new Set([own, "shell"])
    const { sourceCode } = context
    const WRAPPERS = new Set(["TSAsExpression", "TSNonNullExpression", "TSSatisfiesExpression", "TSTypeAssertion", "ChainExpression"])
    const PATTERNS = new Set([...WRAPPERS, "ObjectPattern", "ArrayPattern", "RestElement", "AssignmentPattern", "Property"])
    const LOGICAL_ASSIGNMENTS = new Set(["||=", "&&=", "??="])
    const NONE = new Set()

    const paths = []
    const pathOfFunction = new Map()
    const segmentStart = new Map()
    const segmentWrites = new Map()
    const positions = new Map()
    const writesOf = new Map()
    const writeSites = new Map()
    const members = []
    const patterns = []

    const findVariable = node => {
      for (let scope = sourceCode.getScope(node); scope; scope = scope.upper) {
        const variable = scope.set.get(node.name)
        if (variable) return variable
      }
      return null
    }
    const unwrap = node => WRAPPERS.has(node.type) ? unwrap(node.expression) : node
    const union = (...sets) => new Set(sets.flatMap(set => [...set]))
    const contains = (outer, node) => outer.range[0] <= node.range[0] && node.range[1] <= outer.range[1]

    // 대입이 끝나는 노드(선언자·대입식·증감식)와, 종류를 따질 값. 값을 모르는 대입은 이전 종류를 지우기만 한다.
    const writeSite = identifier => {
      let node = identifier
      while (PATTERNS.has(node.parent.type)) node = node.parent
      return ["VariableDeclarator", "AssignmentExpression", "UpdateExpression"].includes(node.parent.type) ? node.parent : node
    }
    const writeValue = (identifier, site) => {
      if (site.type === "VariableDeclarator" && site.id === identifier && site.init) {
        const loop = site.parent.parent
        return /^For(In|Of)Statement$/.test(loop.type) && loop.left === site.parent ? null : site.init
      }
      if (site.type !== "AssignmentExpression" || unwrap(site.left) !== identifier) return null
      return site.operator === "=" ? site.right : LOGICAL_ASSIGNMENTS.has(site.operator) ? site : null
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

    function definitionKinds(variable, visited) {
      const kinds = new Set()
      for (const def of variable.defs) {
        if (visited.has(def)) continue
        if (def.type === "ImportBinding" && BRIDGE_MODULE.test(def.parent.source.value)) {
          if (def.node.type === "ImportNamespaceSpecifier") kinds.add("namespace")
          if (def.node.type === "ImportSpecifier" && (def.node.imported.name ?? def.node.imported.value) === "connectBridge") kinds.add("connect")
        }
        if (def.type === "Parameter" && def.node.params[0] === def.name && thenCallback(def.node, new Set(visited).add(def))) kinds.add("bundle")
      }
      return kinds
    }
    // identifier 자리에서 variable을 읽을 때 닿는 대입·선언들의 종류.
    function readKinds(variable, identifier, visited) {
      let kinds = new Set()
      const ownPath = pathOfFunction.get(variable.scope.variableScope.block)
      const writes = writesOf.get(variable) ?? []
      const addWrite = write => {
        if (!visited.has(write) && write.value) kinds = union(kinds, expressionKinds(write.value, new Set(visited).add(write)))
      }
      const addDefinitions = () => { kinds = union(kinds, definitionKinds(variable, visited)) }
      // 안쪽 함수가 하는 대입은 언제 일어날지 모르니 늘 닿는다고 본다.
      for (const write of writes) if (write.path !== ownPath) addWrite(write)
      const position = positions.get(identifier)
      if (!ownPath || position?.path !== ownPath) {
        writes.forEach(addWrite)
        addDefinitions()
        return kinds
      }
      const stack = [...position.at]
      const entered = new Set()
      while (stack.length) {
        const [segment, count] = stack.pop()
        const last = segmentWrites.get(segment).slice(0, count).findLast(write => write.variable === variable)
        if (last) {
          addWrite(last)
          continue
        }
        if (entered.has(segment)) continue
        entered.add(segment)
        // catch·finally는 try 블록 어디서든 들어올 수 있다: try 안의 모든 대입과 try 직전 상태가 닿는다.
        const start = segmentStart.get(segment)
        const handled = start?.type === "CatchClause" ? start.parent
          : start?.parent?.type === "TryStatement" && start.parent.finalizer === start ? start.parent : null
        if (handled) {
          const regions = start.type === "CatchClause" ? [handled.block] : [handled.block, handled.handler].filter(Boolean)
          for (const write of writes) if (write.path === ownPath && regions.some(region => contains(region, write.node))) addWrite(write)
          stack.push(...positions.get(handled).at)
          continue
        }
        const previous = segment.reachable ? segment.prevSegments : segment.allPrevSegments
        if (!previous.length) addDefinitions()
        for (const segmentBefore of previous) stack.push([segmentBefore, Infinity])
      }
      return kinds
    }
    function expressionKinds(node, visited) {
      node = unwrap(node)
      switch (node.type) {
        case "Identifier": {
          const variable = findVariable(node)
          return variable ? readKinds(variable, node, visited) : NONE
        }
        case "MemberExpression":
          return expressionKinds(node.object, visited).has("namespace") && keyName(node.property, node.computed, visited) === "connectBridge"
            ? new Set(["connect"]) : NONE
        case "CallExpression":
          return expressionKinds(node.callee, visited).has("connect") ? new Set(["promise"]) : NONE
        case "AwaitExpression": {
          const kinds = expressionKinds(node.argument, visited)
          return kinds.has("promise") || kinds.has("bundle") ? new Set(["bundle"]) : NONE
        }
        case "AssignmentExpression":
          return node.operator === "=" ? expressionKinds(node.right, visited)
            : LOGICAL_ASSIGNMENTS.has(node.operator) ? union(expressionKinds(node.left, visited), expressionKinds(node.right, visited)) : NONE
        case "LogicalExpression":
          return union(expressionKinds(node.left, visited), expressionKinds(node.right, visited))
        case "ConditionalExpression":
          return union(expressionKinds(node.consequent, visited), expressionKinds(node.alternate, visited))
        case "SequenceExpression":
          return expressionKinds(node.expressions.at(-1), visited)
        default:
          return NONE
      }
    }
    // fn이 promise.then(fn)의 콜백이면 첫 매개변수가 묶음이다.
    function thenCallback(fn, visited) {
      const call = fn.parent
      if (call?.type !== "CallExpression" || call.arguments[0] !== fn) return false
      const callee = unwrap(call.callee)
      return callee.type === "MemberExpression" && keyName(callee.property, callee.computed) === "then"
        && expressionKinds(callee.object, visited).has("promise")
    }
    const isBundle = node => expressionKinds(node, new Set()).has("bundle")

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
      if (parent.type === "VariableDeclarator" && parent.id === target) return parent.init && isBundle(parent.init)
      if (parent.type === "AssignmentExpression" && parent.left === target) return isBundle(parent.right)
      return /Function/.test(parent.type) && parent.params[0] === target && thenCallback(parent, new Set())
    }

    const enterSegment = (segment, node) => {
      segmentStart.set(segment, node)
      segmentWrites.set(segment, [])
      paths.at(-1).segments.add(segment)
    }
    const leaveSegment = segment => paths.at(-1).segments.delete(segment)
    const mark = node => {
      const { codePath, segments } = paths.at(-1)
      positions.set(node, { path: codePath, at: [...segments].map(segment => [segment, segmentWrites.get(segment).length]) })
    }

    return {
      onCodePathStart(codePath, node) {
        pathOfFunction.set(node, codePath)
        paths.push({ codePath, segments: new Set() })
      },
      onCodePathEnd() { paths.pop() },
      onCodePathSegmentStart: enterSegment,
      onUnreachableCodePathSegmentStart: enterSegment,
      onCodePathSegmentEnd: leaveSegment,
      onUnreachableCodePathSegmentEnd: leaveSegment,
      Program() {
        for (const scope of sourceCode.scopeManager.scopes) {
          for (const variable of scope.variables) {
            for (const reference of variable.references) {
              if (!reference.isWrite()) continue
              const site = writeSite(reference.identifier)
              writeSites.set(site, [...writeSites.get(site) ?? [], { variable, identifier: reference.identifier, value: writeValue(reference.identifier, site) }])
            }
          }
        }
      },
      Identifier: mark,
      TryStatement: mark,
      "*:exit"(node) {
        const sites = writeSites.get(node)
        if (!sites) return
        const { codePath, segments } = paths.at(-1)
        for (const { variable, identifier, value } of sites) {
          const write = { variable, value, path: codePath, node: identifier }
          for (const segment of segments) segmentWrites.get(segment).push(write)
          writesOf.set(variable, [...writesOf.get(variable) ?? [], write])
        }
      },
      MemberExpression(node) { members.push(node) },
      ObjectPattern(node) { patterns.push(node) },
      "Program:exit"() {
        for (const node of members) {
          if (isBundle(node.object)) checkName(node.property, keyName(node.property, node.computed))
        }
        for (const node of patterns) {
          if (!patternReceivesBundle(node)) continue
          for (const property of node.properties) {
            if (property.type === "RestElement") report(property, "나머지 채널(...)")
            else checkName(property.key, keyName(property.key, property.computed))
          }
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
