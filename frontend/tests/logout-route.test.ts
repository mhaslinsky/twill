// @vitest-environment node
import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { NextRequest } from 'next/server'
import { GET } from '@/app/auth/logout/route'

const SESSION = 'next-auth.session-token'
const EXPLICIT_LOGOUT_URL = 'https://auth.example.com/logout?rd=https%3A%2F%2Fwardrobe.example.com%2Flogin%3FloggedOut%3D1'

function logoutRequest(cookies: Record<string, string> = {}) {
  const headers = new Headers()
  const cookieHeader = Object.entries(cookies)
    .map(([k, v]) => `${k}=${v}`)
    .join('; ')
  if (cookieHeader) headers.set('cookie', cookieHeader)
  return new NextRequest('http://wardrobe.example.com/auth/logout', { headers })
}

function clearedCookies(response: Response) {
  return response.headers
    .getSetCookie()
    .filter((c) => /Max-Age=0/i.test(c))
    .map((c) => c.split('=')[0])
    .sort()
}

describe('/auth/logout', () => {
  const originalEnv = { ...process.env }

  beforeEach(() => {
    process.env.NEXTAUTH_URL = 'https://wardrobe.example.com'
    delete process.env.FORWARD_AUTH_LOGOUT_URL
    delete process.env.TINYAUTH_URL
    delete process.env.OIDC_END_SESSION_URL
  })

  afterEach(() => {
    process.env = { ...originalEnv }
  })

  it('clears every session cookie itself instead of bouncing through /api/auth/signout', async () => {
    const response = await GET(
      logoutRequest({ [`${SESSION}.0`]: 'a', [`${SESSION}.1`]: 'b', 'next-auth.csrf-token': 'keep' })
    )

    expect(clearedCookies(response)).toEqual([`${SESSION}.0`, `${SESSION}.1`])
    expect(response.headers.get('location')).not.toContain('/api/auth/signout')
  })

  it('goes straight to the logged-out login page when no proxy logout URL is set', async () => {
    const response = await GET(logoutRequest())

    expect(response.status).toBe(302)
    expect(response.headers.get('location')).toBe('https://wardrobe.example.com/login?loggedOut=1')
  })

  it.each([
    ['TinyAuth', { TINYAUTH_URL: 'https://auth.example.com/' }, 'https://auth.example.com/logout', 'redirect_uri'],
    ['OIDC', { OIDC_END_SESSION_URL: 'https://idp.example.com/end-session' }, 'https://idp.example.com/end-session', 'post_logout_redirect_uri'],
    ['explicit proxy', { FORWARD_AUTH_LOGOUT_URL: EXPLICIT_LOGOUT_URL, TINYAUTH_URL: 'https://tinyauth.example.com' }, EXPLICIT_LOGOUT_URL, null],
  ] as const)('routes logout through %s', async (_case, environment, endpoint, redirectParameter) => {
    Object.assign(process.env, environment)
    const response = await GET(logoutRequest())
    if (redirectParameter === null) {
      expect(response.status).toBe(302)
      expect(response.headers.get('location')).toBe(endpoint)
      return
    }
    const location = new URL(response.headers.get('location')!)
    expect(`${location.origin}${location.pathname}`).toBe(endpoint)
    expect(location.searchParams.get(redirectParameter)).toBe(
      'https://wardrobe.example.com/login?loggedOut=1'
    )
  })
})
