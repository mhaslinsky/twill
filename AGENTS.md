# Agent rules

- Any PR that changes user-facing behavior must update `docs/user-guide.md` in the same PR. Keep the guide's steps and English interface names consistent with the changed behavior.
- Do not use the em dash character in added or changed text, including code comments, documentation, commit messages, and PR bodies.
- Default to fewer comments. Explain why rather than restating code. Comments on non-exported functions should be at most about three lines. Do not narrate provenance such as reviewer names, review rounds, or PR numbers; a ticket key is fine.
- Use descriptive names, never single-letter variable names.

## Merging

- Merge with the comment `@mergifyio queue` on a pull request that is ready, reviewed and green. Mergify tests the queued pull requests together once, then merges them. Only mhaslinsky can queue.
- A push takes the pull request out of the queue. Push first, then queue.
- Changes to `.github/` or `scripts/ci-*` cannot be queued. Read them, then merge them by hand.

## Tests

Fewer tests that catch real breakage beat many small ones. Before you add a test, look for one that already runs the same code and extend it.

- Add a test only when you can name what a person would notice if it broke: sign-in, another person's data, lost or changed data, money spent, or a main screen or action.
- A main action through the server and worker goes in a journey in `backend/nightly`, which runs every night. Extend an existing journey first. The normal run keeps what must stop a pull request: sign-in, access between accounts, lost data, spending, and two changes at once.
- See every new test fail once with the app code broken, then restore the code. Do not add a test that cannot fail.
- When several inputs share the same check, write one table test instead of one test per input.
- Do not test wording, styling, class names, internal calls, or cases that cannot happen in use.
- Do not add browser tests.
- When you remove or replace behavior, remove its tests in the same pull request.
