#!/usr/bin/env node
import { execFileSync } from 'node:child_process'
import { appendFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'

export function routeChanges(env: NodeJS.ProcessEnv, cwd = process.cwd()) {
  const event = env.GITHUB_EVENT_NAME
  if (event === 'push') return { 'docs-only': false, docker: true }
  if (event !== 'pull_request') throw new Error('No valid GitHub event for CI routing')

  const args = ['diff', '--no-renames', '--name-only', '-z', 'HEAD^1', 'HEAD', '--']
  const paths = execFileSync('git', args, { cwd, encoding: 'utf8' }).split('\0').filter(Boolean)
  return {
    'docs-only': paths.length > 0 &&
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
