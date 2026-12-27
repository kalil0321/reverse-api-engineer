// Stands for @cursor/sdk in the bridge: an agent that does the steps of FAKE_CURSOR and keeps, in FAKE_CURSOR_STORE, what
// it was given and all that its model saw.
import { spawn } from "node:child_process";
import { appendFileSync } from "node:fs";
import { createInterface } from "node:readline";

export class PathError extends Error {
  constructor(message, path) {
    super(message);
    this.path = path;
  }
}
export class FileNotFoundError extends PathError {
  constructor(path) {
    super(`not found: ${path}`, path);
  }
}

const matches = (glob, path) =>
  !glob || new RegExp(`(^|/)${glob.replace(/[.+^${}()|]/g, "\\$&").replaceAll("**/", "§").replaceAll("*", "[^/]*").replaceAll("§", "(.*/)?")}$`).test(path);

export function tempFs(files = {}) {
  const below = (dir) => Object.keys(files).sort().filter((path) => dir === "/" || path === dir || path.startsWith(`${dir}/`));
  return {
    async *list(dir = "/", { maxDepth = Infinity } = {}) {
      const seen = new Set();
      for (const path of below(dir)) {
        const parts = path.slice(dir.length).split("/").filter(Boolean);
        const at = parts.length > maxDepth ? `${dir}/${parts.slice(0, maxDepth).join("/")}` : path;
        if (!seen.has(at)) yield at === path ? { path } : { path: at, kind: "directory" };
        seen.add(at);
      }
    },
    async *glob(pattern, dir = "/") {
      for (const path of below(dir)) if (matches(pattern, path)) yield { path };
    },
    async *grep({ pattern, path = "/", glob, caseInsensitive, maxResults = Infinity }) {
      const wanted = new RegExp(pattern, caseInsensitive ? "i" : "");
      let left = maxResults;
      for (const file of below(path)) {
        if (!matches(glob, file)) continue;
        for (const [n, line] of files[file].split("\n").entries()) if (wanted.test(line) && left-- > 0) yield { path: file, lineNumber: n + 1, line };
      }
    },
  };
}

const keep = (what) => appendFileSync(process.env.FAKE_CURSOR_STORE, `${JSON.stringify(what)}\n`);

async function callMcp(servers, name, args) {
  const [server] = Object.values(servers);
  const child = spawn(server.command, server.args ?? [], { stdio: ["pipe", "pipe", "inherit"], env: { ...process.env, ...server.env } });
  child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: args } })}\n`);
  for await (const line of createInterface({ input: child.stdout })) {
    child.kill();
    const { result, error } = JSON.parse(line);
    return result ?? { content: [{ type: "text", text: error.message }], isError: true };
  }
}

async function* collected(source) {
  for await (const one of source) yield one;
}

async function step(todo, local, servers) {
  const { fs, customTools } = local;
  if (todo.shell !== undefined) {
    const args = { providerIdentifier: "custom-user-tools", toolName: "shell", args: { command: todo.shell, ...todo.args } };
    return ["mcp", args, await customTools.shell.execute(args.args, {})];
  }
  if (todo.mcp) return ["mcp", { providerIdentifier: "playwright", toolName: todo.mcp, args: {} }, await callMcp(servers, todo.mcp, {})];
  if (todo.read) return ["read", { path: todo.read }, String(await fs.read(todo.read))];
  if (todo.write) return ["edit", { path: todo.write }, (await fs.write(todo.write, todo.text), "written")];
  const found = todo.grep !== undefined ? fs.grep({ pattern: todo.grep, path: todo.path }) : todo.glob ? fs.glob(todo.glob, todo.path) : fs.list(todo.path, { maxDepth: 1 });
  const all = [];
  for await (const one of collected(found)) all.push(one);
  return ["grep", { path: todo.path }, all];
}

function agent(agentId, options) {
  return {
    agentId,
    async send(prompt, sent) {
      const local = sent.local ?? {};
      keep({ cwd: options.local.cwd, settings: options.local.settingSources, prompt, workspace: local.reportedWorkspacePath });
      return {
        async *stream() {
          for (const [n, todo] of JSON.parse(process.env.FAKE_CURSOR).entries()) {
            const call = { type: "tool_call", call_id: `c${n}` };
            let [name, args, value, status] = ["tool", {}, "", "completed"];
            try {
              [name, args, value] = await step(todo, local, sent.mcpServers ?? options.mcpServers);
            } catch (error) {
              [value, status] = [error.message, "error"];
            }
            keep({ saw: value });
            yield { ...call, name, args, status: "running" };
            yield { ...call, name, args, status, result: { status, value } };
          }
          yield { type: "assistant", message: { content: [{ type: "text", text: "done" }] } };
        },
        wait: async () => ({ status: "finished", result: "done" }),
      };
    },
    close() {},
  };
}

export const Agent = {
  create: async (options) => (keep({ made: "agent-1" }), agent("agent-1", options)),
  resume: async (id, options) => (keep({ reopened: id }), agent(id, options)),
};
