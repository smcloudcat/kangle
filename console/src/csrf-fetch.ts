/* Tokens live only in this closure, never in browser storage. */
export function createCsrfFetch(rawFetch: typeof fetch, locationHref: string): typeof fetch {
  const location = new URL(locationHref)
  let tokenPromise: Promise<string> | null = null

  function csrfToken(): Promise<string> {
    if (tokenPromise) return tokenPromise
    const pending = rawFetch(new URL('/csrf_token', location).href, { credentials: 'same-origin' })
      .then(async (response) => {
        if (!response.ok) throw new Error('csrf token unavailable: ' + response.status)
        const body = (await response.json()) as { token?: unknown }
        if (typeof body.token !== 'string' || body.token.length === 0) {
          throw new Error('csrf token response malformed')
        }
        return body.token
      })
      .catch((error: unknown) => {
        if (tokenPromise === pending) tokenPromise = null
        throw error
      })
    tokenPromise = pending
    return pending
  }

  return async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const target = new URL(
      typeof input === 'string' ? input : input instanceof URL ? input.href : input.url,
      location,
    )
    const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase()
    if (method !== 'POST' || target.origin !== location.origin || target.pathname !== '/core.whm') {
      return rawFetch(input, init)
    }

    // Keep an unsent template: fetch consumes a Request's body, including on 403.
    // Apply init once using native Request semantics (init.headers replaces headers).
    const template = new Request(input instanceof Request ? input.clone() : target.href, init)
    const send = async (token: string) => {
      const request = template.clone()
      request.headers.set('X-CSRF-Token', token)
      return rawFetch(request)
    }
    const usedToken = csrfToken()
    const response = await send(await usedToken)
    // A business permission denial can also be 403. Replay ONLY on a server
    // assertion that CSRF validation rejected this request before dispatch.
    if (response.status !== 403 || response.headers.get('X-Kangle-CSRF-Rejected') !== '1') {
      return response
    }
    // Invalidate only the generation we used. Concurrent stale responses share
    // the replacement promise instead of starting another refresh per response.
    if (tokenPromise === usedToken) tokenPromise = null
    return send(await csrfToken())
  }
}
