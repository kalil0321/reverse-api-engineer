/**
 * The file tools and the shell of an agent that must not see the site's credentials. Cursor's own shell gives the model
 * its output with no way to change it, so the run gets `local.fs`, under which the SDK registers no shell of its own,
 * and a `shell` tool from here. Whatever a file or a command shows goes through rae (`ask`) first: no answer, no text.
 */
import { spawn } from "node:child_process";
import { constants as os } from "node:os";
import * as fs from "node:fs/promises";
import path from "node:path";
import { FileNotFoundError, PathError, tempFs } from "@cursor/sdk";

const SKIPPED = new Set(["node_modules", ".git", ".venv", "venv", "__pycache__"]);
const MOST_FILES = 5_000;
const LARGEST_SHOWN = 1_000_000;
const LARGEST_MASKED = 5_000_000;
const LARGEST_SEARCHED = 100_000_000;
const LONGEST_LINE = 2_000;
const LONGEST_OUTPUT = 30_000;
const PICTURES = [[0xff, 0xd8, 0xff], [0x89, 0x50, 0x4e, 0x47], [0x47, 0x49, 0x46], [0x52, 0x49, 0x46, 0x46], [0x25, 0x50, 0x44, 0x46]];

const refused = (file, reason) => new PathError(`${file}: ${reason}`, file);

/** The files below `top`, by path. A folder too deep to open is named by the file `…` in it. */
async function filesBelow(top, depth = Infinity) {
  const found = [];
  const visit = async (dir, left) => {
    if (found.length >= MOST_FILES) return;
    const entries = await fs.readdir(dir, { withFileTypes: true }).catch(() => []);
    for (const entry of entries.sort((a, b) => (a.name < b.name ? -1 : 1))) {
      const file = path.posix.join(dir, entry.name);
      if (!entry.isDirectory()) found.push(file);
      else if (left <= 1 || SKIPPED.has(entry.name)) found.push(path.posix.join(file, "…"));
      else await visit(file, left - 1);
    }
  };
  await visit(top, depth);
  return found;
}

const treeOf = (files) => tempFs(Object.fromEntries(files.map((file) => [file, ""])));

/** A line as long as a page is cut around what was searched for. */
function shortened(line, pattern, flags) {
  if (line.length <= LONGEST_LINE) return line;
  const at = Math.max(0, line.search(new RegExp(pattern, flags)) - LONGEST_LINE / 4);
  return `${at ? "…" : ""}${line.slice(at, at + LONGEST_LINE)}…`;
}

/** The disk, as a FileSystem of the SDK whose texts rae has masked. */
export function maskedDisk(ask, masked = []) {
  const isMasked = (file) => masked.some((folder) => file.startsWith(`${folder}/`));
  const shown = async (file, text) => (isMasked(file) ? text : (await ask("mask", { tool: "read", given: { path: file }, answer: { text } })).text);

  async function text(file, largest) {
    let info;
    try {
      info = await fs.stat(file);
    } catch {
      throw new FileNotFoundError(file);
    }
    if (info.size > largest) throw refused(file, `${info.size} bytes are too many to show. Search it with Grep, or read a part of it with a script`);
    const bytes = await fs.readFile(file);
    if (PICTURES.some((start) => start.every((byte, n) => bytes[n] === byte))) return bytes;
    try {
      const read = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
      if (!read.includes("\0")) return read;
    } catch {
      // Not a text in UTF-8.
    }
    throw refused(file, "not a text in UTF-8, read it with a script");
  }

  return {
    async *list(prefix = "/", options = {}) {
      yield* treeOf(await filesBelow(prefix || "/", options.maxDepth === undefined ? Infinity : options.maxDepth + 1)).list(prefix, options);
    },
    async stat(file) {
      const info = await fs.stat(file).catch(() => undefined);
      return { kind: info === undefined ? "missing" : info.isDirectory() ? "directory" : "file" };
    },
    async *glob(pattern, dir = "/", options = {}) {
      yield* treeOf(await filesBelow(dir || "/")).glob(pattern, dir, options);
    },
    async read(file) {
      const read = await text(file, LARGEST_SHOWN);
      return typeof read === "string" ? shown(file, read) : read;
    },
    async *grep(query) {
      const top = query.path || "/";
      const flags = query.caseInsensitive ? "im" : "m";
      const one = (await fs.stat(top).catch(() => undefined))?.isFile();
      // The SDK's own tree refuses a pattern that is not one, and says which files the query is about.
      const names = Object.fromEntries((one ? [top] : await filesBelow(top)).map((file) => [file, " "]));
      for await (const _ of tempFs(names).grep(query)) break;
      const wanted = [];
      for await (const hit of tempFs(names).grep({ ...query, pattern: " ", maxResults: undefined })) wanted.push(hit.path);
      const pattern = new RegExp(query.pattern, flags);
      let left = query.maxResults ?? Infinity;
      for (const file of wanted) {
        let read;
        try {
          read = await text(file, isMasked(file) ? LARGEST_SEARCHED : LARGEST_MASKED);
        } catch {
          continue;
        }
        // A stand-in is not in the file itself: only the masked text has it.
        if (typeof read !== "string" || !(pattern.test(read) || /hidden/i.test(query.pattern))) continue;
        for await (const hit of tempFs({ [file]: await shown(file, read) }).grep({ ...query, path: file, glob: undefined, maxResults: left })) {
          yield { ...hit, line: shortened(hit.line, query.pattern, flags) };
          if (--left <= 0) return;
        }
      }
    },
    async write(file, contents) {
      const whole = typeof contents === "string" ? (await ask("put_back", { path: file, text: contents })).text : contents;
      await fs.mkdir(path.dirname(file), { recursive: true });
      await fs.writeFile(file, whole);
    },
    async delete(file) {
      const info = await fs.lstat(file).catch(() => undefined);
      if (info === undefined) throw new FileNotFoundError(file);
      if (info.isDirectory()) throw refused(file, "a folder, not a file");
      await fs.unlink(file);
    },
  };
}

const running = new Set();

const signal = (group, name) => {
  try {
    return process.kill(-group, name);
  } catch {
    return false; // the group is gone
  }
};

/** Ends what the agent's commands left running, once the run is over. */
export function stopCommands() {
  for (const group of running) signal(group, "SIGKILL");
  running.clear();
}

/** A command's whole output, then how it ended. What stays in the background no longer reaches the output. */
function ran(command, cwd, seconds, cancelled) {
  return new Promise((resolve) => {
    const { CURSOR_API_KEY: _key, ...env } = process.env;
    const child = spawn("bash", ["-c", command], { cwd, env, detached: true, stdio: ["ignore", "pipe", "pipe"] });
    const parts = [];
    let size = 0;
    let why = "";
    for (const stream of [child.stdout, child.stderr]) {
      stream.on("data", (part) => {
        if (size < LARGEST_SHOWN) parts.push(part);
        size += part.length;
      });
    }
    const stop = (reason) => {
      why = reason;
      signal(child.pid, "SIGTERM");
      setTimeout(() => signal(child.pid, "SIGKILL"), 2_000).unref();
    };
    const late = setTimeout(() => stop(`Stopped after ${seconds} seconds`), seconds * 1000);
    const cancel = () => stop("Cancelled");
    cancelled?.addEventListener("abort", cancel, { once: true });
    const end = (code, how) => {
      clearTimeout(late);
      cancelled?.removeEventListener("abort", cancel);
      child.stdout.destroy();
      child.stderr.destroy();
      if (child.pid && !signal(child.pid, 0)) running.delete(child.pid);
      resolve({ output: Buffer.concat(parts), cut: size > LARGEST_SHOWN, code: how ? 128 + (os.signals[how] ?? 0) : code, why });
    };
    child.on("spawn", () => running.add(child.pid));
    child.on("error", (error) => {
      why = `The shell did not start: ${error.code}`;
      end(127);
    });
    child.on("close", end);
    child.on("exit", (code, how) => setTimeout(() => end(code, how), 300));
  });
}

/** Without the line that was cut: half a credential is not one rae can recognize. */
function wholeLines(output, cut) {
  const text = output.toString("utf-8").replaceAll("\0", "");
  return cut ? text.slice(0, text.lastIndexOf("\n") + 1) : text;
}

function middleCut(text) {
  if (text.length <= LONGEST_OUTPUT) return text;
  const half = LONGEST_OUTPUT / 2;
  return `${text.slice(0, half)}\n[${text.length - LONGEST_OUTPUT} characters left out]\n${text.slice(-half)}`;
}

/** The agent's shell, whose output rae has masked, a failed command's too. */
export function maskedShell(ask, workspace) {
  return {
    description:
      "Runs a bash command on the user's machine and returns what it printed and its exit code. This is the shell of this session: use it wherever " +
      "you would run a command. Each call starts in the workspace. To leave a program running, send its output to a file and end the command with &.",
    inputSchema: {
      type: "object",
      properties: {
        command: { type: "string", description: "The bash command" },
        working_directory: { type: "string", description: "Where to run it, when not in the workspace" },
        timeout_seconds: { type: "number", description: "When to stop it: 120 if not given, at most 600" },
      },
      required: ["command"],
    },
    async execute({ command, working_directory: folder, timeout_seconds: seconds }, context) {
      const cwd = path.resolve(workspace, typeof folder === "string" ? folder : ".");
      const done = await ran(String(command), cwd, Math.min(Math.max(Number(seconds) || 120, 1), 600), context?.signal);
      const output = wholeLines(done.output, done.cut);
      const masked = output && middleCut((await ask("mask", { tool: "shell", given: { command }, answer: { output } })).output);
      const notes = [masked.trimEnd(), done.cut && "[the rest of the output is left out]", done.why, done.code && `Exit code ${done.code}`];
      return { content: [{ type: "text", text: notes.filter(Boolean).join("\n") || "(no output)" }], isError: done.code !== 0 };
    },
  };
}
