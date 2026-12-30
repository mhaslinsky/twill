#!/usr/bin/env node
import { pathToFileURL } from 'node:url'

type Job = { result?: string; outputs?: Record<string, string> }
const testJobs = ['actionlint', 'backend-lint', 'backend-test', 'frontend-lint',
  'frontend-test', 'frontend-build', 'script-test']

export function checkCiResult(needs: Record<string, Job | undefined>): string[] {
  const route = needs.route
  const docsOnly = route?.outputs?.['docs-only']
  const docker = route?.outputs?.docker
  const validRoute = route?.result === 'success' &&
    [docsOnly, docker].every(value => value === 'true' || value === 'false')
  const failures: string[] = []
  if (route?.result !== 'success') failures.push(`route: ${route?.result ?? 'missing'}`)
  else if (!validRoute) failures.push('route: missing or invalid outputs')

  const expectedJobs = new Set(['route', ...testJobs, 'docker-build'])
  for (const job of new Set([...expectedJobs, ...Object.keys(needs)])) {
    if (job === 'route') continue
    const result = needs[job]?.result
    const allowedSkip = validRoute && (job === 'docker-build'
      ? docker === 'false'
      : testJobs.includes(job) && docsOnly === 'true')
    if (result !== 'success' && !(result === 'skipped' && allowedSkip)) {
      failures.push(`${job}: ${result ?? 'missing'}`)
    }
  }
  return failures
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const needs = JSON.parse(process.env.CI_NEEDS ?? 'null')
    if (!needs || typeof needs !== 'object' || Array.isArray(needs)) {
      throw new Error('CI_NEEDS must contain the GitHub Actions job results')
    }
    const failures = checkCiResult(needs)
    if (failures.length) throw new Error(failures.join('\n'))
    console.log('All required CI jobs passed')
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error))
    process.exitCode = 1
  }
}
