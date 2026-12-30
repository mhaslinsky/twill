import { spawnSync } from "node:child_process";
import { closeSync, openSync } from "node:fs";
import { resolve } from "node:path";

/** Where pull requests land. The dev site follows it. */
export const workBranch = "main";
/** The commit that the main site runs. A live deploy moves it. */
export const liveBranch = "prod";

/** The exit code when another deploy holds the lock, so that a caller can wait instead of reporting a failure. */
export const lockHeld = 75;

export type RunOptions = { input?: string; stdinFile?: string; stdoutFile?: string; showErrors?: boolean };
export type Runner = (program: string, args: string[], options?: RunOptions) => { status: number; stdout: string };

export const run: Runner = (program, args, options = {}) => {
  const stdin = options.stdinFile ? openSync(options.stdinFile, "r") : undefined;
  const stdout = options.stdoutFile ? openSync(options.stdoutFile, "w") : undefined;
  try {
    const result = spawnSync(program, args, {
      cwd: resolve(import.meta.dirname, ".."),
      input: options.input,
      // Remote errors can quote env values, so they are shown only where a step asks for them.
      stdio: [stdin ?? "pipe", stdout ?? "pipe", options.showErrors ? "inherit" : "pipe"],
      encoding: "utf8",
      maxBuffer: 16 * 1024 * 1024,
      env: { ...process.env, GIT_TERMINAL_PROMPT: "0" },
    });
    if (result.status === null) throw new Error(`${program} did not complete (${result.error?.message ?? result.signal}).`);
    return { status: result.status, stdout: (result.stdout ?? "").trimEnd() };
  } finally {
    if (stdin !== undefined) closeSync(stdin);
    if (stdout !== undefined) closeSync(stdout);
  }
};
