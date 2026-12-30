import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

test('the contributing guide still names the old example', () => {
  assert.match(readFileSync('CONTRIBUTING.md', 'utf8'), /test_list_items_empty/)
})
