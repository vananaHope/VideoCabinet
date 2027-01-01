"""웹 렌더러의 입력 도착과 브리지 왕복 완료를 조건으로 확인한다."""
import json

from qt_wait import wait_for


def _js(window, source):
    result = []
    window.web_host.engine_page.runJavaScript(source, result.append)
    wait_for(lambda: bool(result))
    return result[0]


def _install_bridge_ping(window):
    _js(window, """(() => {
      if (window.__mvmBridgePing) return true
      const transport = qt.webChannelTransport
      const original = transport.onmessage
      const waiters = new Map()
      let nextId = -1
      transport.onmessage = function (event) {
        const message = JSON.parse(event.data)
        if (message.type === 10 && waiters.has(message.id)) {
          const done = waiters.get(message.id)
          waiters.delete(message.id)
          done()
          return
        }
        return original.call(this, event)
      }
      window.__mvmBridgePing = () => {
        const id = nextId--
        window.__mvmBridgePingDone = false
        waiters.set(id, () => { window.__mvmBridgePingDone = true })
        transport.send(JSON.stringify({ type: 6, id, object: 'shell', method: 'shellSnapshot', args: [] }))
      }
      return true
    })()""")


def _match(events, expected):
    matched = []
    cursor = 0
    for spec in expected:
        while cursor < len(events):
            event = events[cursor]
            cursor += 1
            if all(event.get(key) == value for key, value in spec.items()):
                matched.append(event)
                break
        else:
            return None
    return matched


def wait_web_input(window, send, *, inside, expected):
    """입력이 inside가 열린 동안 그 안을 target으로 렌더러에 도착해 처리되고 브리지 왕복까지 끝날 때까지 기다린다."""
    types = list(dict.fromkeys(spec['type'] for spec in expected))
    _install_bridge_ping(window)
    _js(window, f"""(() => {{
      const log = window.__mvmInputLog = []
      const selector = {json.dumps(inside)}
      const types = {json.dumps(types)}
      const listener = event => {{
        const target = event.target instanceof Element ? event.target : null
        log.push({{
          type: event.type,
          key: event.key ?? null,
          altKey: !!event.altKey,
          ctrlKey: !!event.ctrlKey,
          metaKey: !!event.metaKey,
          shiftKey: !!event.shiftKey,
          button: typeof event.button === 'number' ? event.button : null,
          open: !!document.querySelector(selector),
          inTarget: !!target?.closest(selector),
        }})
      }}
      window.__mvmInputCleanup?.()
      window.__mvmInputCleanup = () => {{
        for (const type of types) window.removeEventListener(type, listener, true)
        delete window.__mvmInputCleanup
      }}
      for (const type of types) window.addEventListener(type, listener, true)
      return true
    }})()""")
    try:
        send()
        matched = []

        def arrived():
            events = json.loads(_js(window, 'JSON.stringify(window.__mvmInputLog)'))
            found = _match(events, expected)
            if found is None:
                return False
            matched[:] = found
            return True

        wait_for(arrived)
        assert all(event['open'] and event['inTarget'] for event in matched), (inside, matched)
        _js(window, """(() => {
          window.__mvmInputFlushed = false
          requestAnimationFrame(() => requestAnimationFrame(() => {
            window.__mvmBridgePing()
            window.__mvmInputFlushed = true
          }))
          return true
        })()""")
        wait_for(lambda: _js(window, 'window.__mvmInputFlushed === true && window.__mvmBridgePingDone === true'))
        return matched
    finally:
        _js(window, 'window.__mvmInputCleanup?.(); true')
