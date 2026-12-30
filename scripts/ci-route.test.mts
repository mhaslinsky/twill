import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { routeChanges } from './ci-route.mts'

test('classifies the actual Git diff, including deleted image inputs and empty changes', context => {
  const cwd = mkdtempSync(join(tmpdir(), 'wardrowbe-ci-route-'))
  context.after(() => rmSync(cwd, { recursive: true }))
  const git = (...args: string[]) => execFileSync('git', [
    '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid', '-c', 'commit.gpgsign=false', ...args,
  ], { cwd, encoding: 'utf8', stdio: 'pipe' }).trim()
  const commit = (message: string) => {
    git('add', '--all')
    git('commit', '--allow-empty', '-qm', message)
    return git('rev-parse', 'HEAD')
  }

  git('init', '-q')
  writeFileSync(join(cwd, 'Dockerfile'), 'FROM scratch\n')
  const base = commit('base')
  const pr = { GITHUB_EVENT_NAME: 'pull_request' }
  const push = { GITHUB_EVENT_NAME: 'push', GITHUB_REF_NAME: 'main' }
  assert.deepEqual(routeChanges({ ...push, BEFORE: '0'.repeat(40) }, cwd), { 'docs-only': false, docker: true })
  mkdirSync(join(cwd, 'docs'))
  writeFileSync(join(cwd, 'docs', 'guide.json'), '{}')
  writeFileSync(join(cwd, 'README.md'), 'docs')
  const docs = commit('docs')
  assert.deepEqual(routeChanges(pr, cwd), { 'docs-only': true, docker: false })
  assert.deepEqual(routeChanges({ ...push, BEFORE: base }, cwd), { 'docs-only': false, docker: false })
  rmSync(join(cwd, 'Dockerfile'))
  commit('delete Dockerfile')
  assert.deepEqual(routeChanges(pr, cwd), { 'docs-only': false, docker: true })
  assert.deepEqual(routeChanges({ ...push, BEFORE: docs }, cwd), { 'docs-only': false, docker: true })
  mkdirSync(join(cwd, 'backend'))
  writeFileSync(join(cwd, 'backend', 'docker-entrypoint.sh'), '#!/bin/sh\n')
  commit('entrypoint')
  assert.deepEqual(routeChanges(pr, cwd), { 'docs-only': false, docker: true })
  commit('empty')
  assert.deepEqual(routeChanges(pr, cwd), { 'docs-only': false, docker: false })
})

test('deploy pushes always build, and missing or unreadable diffs fail', () => {
  assert.deepEqual(routeChanges({ GITHUB_EVENT_NAME: 'push', GITHUB_REF_NAME: 'deploy/home' }),
    { 'docs-only': false, docker: true })
  assert.throws(() => routeChanges({ GITHUB_EVENT_NAME: 'push' }), /base revision/u)
  assert.throws(() => routeChanges({ GITHUB_EVENT_NAME: 'push', BEFORE: 'f'.repeat(40) }), /git diff/u)
})
