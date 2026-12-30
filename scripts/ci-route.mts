#!/usr/bin/env node
import { execFileSync } from 'node:child_process'
import { appendFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'

export function routeChanges(env: NodeJS.ProcessEnv, cwd = process.cwd()) {
  const { GITHUB_EVENT_NAME: event, GITHUB_REF_NAME: branch, BEFORE: before } = env
  if (event === 'push' && branch === 'deploy/home') return { 'docs-only': false, docker: true }

  let args: string[]
  if (event === 'pull_request') {
    args = ['diff', '--no-renames', '--name-only', '-z', 'HEAD^1', 'HEAD', '--']
  } else if (event === 'push' && before && /^[a-f0-9]{40}$/u.test(before)) {
    args = /^0+$/u.test(before)
      ? ['ls-tree', '-r', '--name-only', '-z', 'HEAD']
      : ['diff', '--no-renames', '--name-only', '-z', before, 'HEAD', '--']
  } else {
    throw new Error('No valid GitHub event or base revision for CI routing')
  }

  const paths = execFileSync('git', args, { cwd, encoding: 'utf8' }).split('\0').filter(Boolean)
  return {
    'docs-only': event === 'pull_request' && paths.length > 0 &&
      paths.every(path => path.endsWith('.md') || path.startsWith('docs/')),
    docker: paths.some(path => path.startsWith('frontend/patches/') ||
      /^(Dockerfile(?:\..+)?|\.dockerignore|docker-entrypoint\.sh|check_rembg_image\.sh|requirements.*\.txt|package(?:-lock)?\.json)$/u
        .test(path.split('/').at(-1) ?? '')),
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const outputs = routeChanges(process.env)
  if (!process.env.GITHUB_OUTPUT) throw new Error('GITHUB_OUTPUT is required')
  appendFileSync(process.env.GITHUB_OUTPUT, Object.entries(outputs)
    .map(([key, value]) => `${key}=${value}\n`).join(''))
}
