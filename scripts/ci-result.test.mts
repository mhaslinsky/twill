import assert from 'node:assert/strict'
import { test } from 'node:test'
import { checkCiResult } from './ci-result.mts'

const jobs = ['actionlint', 'backend-lint', 'backend-test', 'frontend-lint',
  'frontend-test', 'frontend-build', 'script-test']

function needs(docsOnly = false, docker = false) {
  return {
    ...Object.fromEntries(jobs.map(job => [job, { result: docsOnly ? 'skipped' : 'success' }])),
    route: { result: 'success', outputs: { 'docs-only': String(docsOnly), docker: String(docker) } },
    'docker-build': { result: docker ? 'success' : 'skipped' },
  }
}

test('accepts complete runs and skips authorized by a successful route', () => {
  assert.deepEqual(checkCiResult(needs()), [])
  assert.deepEqual(checkCiResult(needs(true)), [])
  assert.deepEqual(checkCiResult(needs(false, true)), [])
})

test('names failed, cancelled, missing and unexpectedly skipped jobs', () => {
  const results = needs(false, true)
  results['backend-test'] = { result: 'failure' }
  results['frontend-test'] = { result: 'cancelled' }
  delete results['script-test']
  results['docker-build'] = { result: 'skipped' }
  assert.deepEqual(checkCiResult(results), [
    'backend-test: failure', 'frontend-test: cancelled', 'script-test: missing', 'docker-build: skipped',
  ])
})

test('rejects empty results and refuses skips from a failed or malformed route', () => {
  assert.ok(checkCiResult({}).includes('route: missing'))
  const results = needs(true)
  results.route.outputs.docker = ''
  assert.ok(checkCiResult(results).includes('route: missing or invalid outputs'))
  results.route.result = 'failure'
  assert.ok(checkCiResult(results).includes('backend-test: skipped'))
  assert.ok(checkCiResult(results).includes('docker-build: skipped'))
})
