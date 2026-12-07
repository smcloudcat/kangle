import { createApp } from 'vue'
import App from './App.vue'
import router from './router'

/*
 * Browser JSON/WHM writes must carry a CSRF token; the server refuses POSTs to
 * /core.whm that arrive with browser metadata but no signed token. Tokens are
 * stateless and validated by any worker process, so a single cached value is
 * enough. One retry after a 403 refreshes a token that expired mid-session.
 */
let tokenPromise: Promise<string> | null = null

async function csrfToken(force = false): Promise<string> {
  if (!force && tokenPromise) return tokenPromise
  tokenPromise = fetch('/csrf_token', { credentials: 'same-origin' })
    .then(async (response) => {
      if (!response.ok) throw new Error('csrf token unavailable: ' + response.status)
      const body = (await response.json()) as { token?: unknown }
      if (typeof body.token !== 'string' || body.token.length === 0) {
        throw new Error('csrf token response malformed')
      }
      return body.token
    })
    .catch((error) => {
      tokenPromise = null
      throw error
    })
  return tokenPromise
}

const rawFetch = window.fetch.bind(window)

async function csrfFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const target = new URL(
    typeof input === 'string' ? input : input instanceof URL ? input.href : input.url,
    window.location.href,
  )
  const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase()
  const needsToken = method === 'POST' && target.origin === window.location.origin &&
    target.pathname === '/core.whm'
  if (!needsToken) return rawFetch(input, init)

  const send = async (force: boolean) => {
    const token = await csrfToken(force)
    const headers = new Headers(
      init?.headers ?? (input instanceof Request ? input.headers : undefined),
    )
    headers.set('X-CSRF-Token', token)
    return rawFetch(input, { ...init, headers })
  }

  const response = await send(false)
  if (response.status !== 403) return response
  return send(true)
}

window.fetch = csrfFetch

const app = createApp(App)

app.use(router)
app.mount('#app')
