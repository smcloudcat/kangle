import { describe, expect, it, vi } from 'vitest'
import { createCsrfFetch } from './csrf-fetch'

const origin = 'https://console.test'
const tokenResponse = (token = 'signed-token') => Response.json({ token })
const rejected = () => new Response('csrf rejected before dispatch', {
  status: 403, headers: { 'X-Kangle-CSRF-Rejected': '1' },
})
const post = { method: 'POST', body: 'name=a+b', headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-Custom': 'kept' } }

function harness(respond: (request: Request) => Response | Promise<Response> = () => new Response('ok')) {
  const requests: Request[] = []
  const bodies: string[] = []
  const raw = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init)
    if (request.url === `${origin}/csrf_token`) return tokenResponse()
    requests.push(request)
    bodies.push(await request.text()) // Consume bodies just like native fetch.
    return respond(request)
  })
  return { raw, requests, bodies, fetch: createCsrfFetch(raw, `${origin}/console/`) }
}

describe('WHM CSRF fetch', () => {
  it.each(['string', 'URL', 'Request'])('decorates %s POSTs and preserves body/headers', async (kind) => {
    const h = harness()
    const input = kind === 'string' ? '/core.whm?call=edit' : kind === 'URL'
      ? new URL(`${origin}/core.whm?call=edit`)
      : new Request(`${origin}/core.whm?call=edit`, post)
    await h.fetch(input, kind === 'Request' ? undefined : post)
    expect(h.raw).toHaveBeenCalledTimes(2)
    expect(h.bodies).toEqual(['name=a+b'])
    expect(h.requests[0]!.headers.get('X-CSRF-Token')).toBe('signed-token')
    expect(h.requests[0]!.headers.get('X-Custom')).toBe('kept')
    expect(h.requests[0]!.headers.get('Content-Type')).toBe('application/x-www-form-urlencoded')
    if (input instanceof Request) expect(input.bodyUsed).toBe(false)
  })

  it.each([
    [`${origin}/core.whm`, undefined],
    [`${origin}/core.whm`, { method: 'GET' }],
    ['https://other.test/core.whm', post],
    [`${origin}/other.whm`, post],
    [`${origin}/core.whm/extra`, post],
    [`${origin}/core.whm`, { method: 'PUT' }],
  ])('passes through unprotected request %s %j without token lookup', async (input, init) => {
    const raw = vi.fn(async () => new Response('ok'))
    await createCsrfFetch(raw, origin)(input, init)
    expect(raw).toHaveBeenCalledExactlyOnceWith(input, init)
  })

  it('retains native RequestInit override semantics and request options', async () => {
    const h = harness()
    const input = new Request(`${origin}/core.whm`, { ...post, credentials: 'include' })
    await h.fetch(input, { headers: { 'X-Override': 'new' }, body: 'replacement' })
    expect(h.bodies).toEqual(['replacement'])
    expect(h.requests[0]!.headers.get('X-Custom')).toBeNull()
    expect(h.requests[0]!.headers.get('X-Override')).toBe('new')
    expect(h.requests[0]!.credentials).toBe('include')
  })

  it('safely replays a consumed Request body exactly once on explicit CSRF rejection', async () => {
    const h = harness(rejected)
    const input = new Request(`${origin}/core.whm`, post)
    expect((await h.fetch(input)).status).toBe(403)
    expect(h.bodies).toEqual(['name=a+b', 'name=a+b'])
    expect(h.raw).toHaveBeenCalledTimes(4)
    expect(input.bodyUsed).toBe(false)
  })

  it.each([undefined, '0', 'true'])('does not replay a business 403 with marker %s', async (marker) => {
    const response = new Response('permission denied', { status: 403, headers: marker ? { 'X-Kangle-CSRF-Rejected': marker } : {} })
    const h = harness(() => response)
    expect(await h.fetch('/core.whm', post)).toBe(response)
    expect(h.bodies).toHaveLength(1)
    expect(h.raw).toHaveBeenCalledTimes(2)
  })

  it('shares initial token and refresh across concurrent stale 403 responses', async () => {
    let tokens = 0
    const sent: string[] = []
    let release!: () => void
    const gate = new Promise<void>((resolve) => { release = resolve })
    const raw = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init)
      if (request.url.endsWith('/csrf_token')) return tokenResponse(`token-${++tokens}`)
      await request.text()
      const token = request.headers.get('X-CSRF-Token')!
      sent.push(token)
      if (token === 'token-1') {
        if (sent.length === 2) release()
        await gate
        return rejected()
      }
      return new Response('ok')
    })
    const fetch = createCsrfFetch(raw, origin)
    const responses = await Promise.all([fetch('/core.whm', post), fetch('/core.whm', post)])
    expect(responses.map((r) => r.status)).toEqual([200, 200])
    expect(tokens).toBe(2)
    expect(sent).toEqual(['token-1', 'token-1', 'token-2', 'token-2'])
  })

  it.each(['http', 'json', 'empty', 'network'])('recovers after %s token failure', async (failure) => {
    let tokens = 0
    const raw = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init)
      if (!request.url.endsWith('/csrf_token')) return new Response('ok')
      if (++tokens > 1) return tokenResponse('recovered')
      if (failure === 'http') return new Response('', { status: 503 })
      if (failure === 'json') return new Response('not json')
      if (failure === 'empty') return tokenResponse('')
      throw new Error('offline')
    })
    const fetch = createCsrfFetch(raw, origin)
    await expect(fetch('/core.whm', post)).rejects.toThrow()
    expect((await fetch('/core.whm', post)).status).toBe(200)
    expect(tokens).toBe(2)
  })

  it('caches a successful token across independent writes without touching browser storage', async () => {
    const h = harness()
    await h.fetch('/core.whm', post)
    await h.fetch('/core.whm', post)
    expect(h.raw).toHaveBeenCalledTimes(3)
    expect(h.bodies).toEqual(['name=a+b', 'name=a+b'])
  })

  it('does not retry a write after a network error with unknown execution status', async () => {
    const h = harness(() => { throw new Error('connection lost after dispatch') })
    await expect(h.fetch('/core.whm', post)).rejects.toThrow('connection lost after dispatch')
    expect(h.bodies).toHaveLength(1)
    expect(h.raw).toHaveBeenCalledTimes(2)
  })

  it('honors method overrides on Request inputs', async () => {
    const h = harness()
    await h.fetch(new Request(`${origin}/core.whm`), post)
    expect(h.bodies).toEqual(['name=a+b'])
    expect(h.requests[0]!.headers.get('X-CSRF-Token')).toBe('signed-token')
  })

  it('recovers from a failed refresh on a later independent request', async () => {
    let tokens = 0
    const raw = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init)
      if (request.url.endsWith('/csrf_token')) {
        if (++tokens === 2) throw new Error('refresh failed')
        return tokenResponse(`token-${tokens}`)
      }
      return request.headers.get('X-CSRF-Token') === 'token-1' ? rejected() : new Response('ok')
    })
    const fetch = createCsrfFetch(raw, origin)
    await expect(fetch('/core.whm', post)).rejects.toThrow('refresh failed')
    expect((await fetch('/core.whm', post)).status).toBe(200)
    expect(tokens).toBe(3)
  })
})
