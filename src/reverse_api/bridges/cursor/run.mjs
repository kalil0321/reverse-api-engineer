/**
 * JSON-over-stdio bridge for the Cursor TypeScript SDK.
 * stdin: one JSON object on a line (see CursorEngineer._one_turn in engines/cursor/engineer.py). When it asks for the
 * credentials to be hidden, rae's answers to { "type": "ask" } follow, a line each.
 * stdout: newline-delimited JSON events, ending with { "type": "done", ... } or { "type": "error", ... }.
 */
import { createInterface } from "node:readline";
import { Agent } from "@cursor/sdk";
import { maskedDisk, maskedShell, stopCommands } from "./hidden.mjs";

function emit(obj) {
  process.stdout.write(`${JSON.stringify(obj)}\n`);
}

function summarizeEvent(ev) {
  try {
    const t = ev.type;
    if (t === "thinking") {
      return { type: t, text: ev.text };
    }
    if (t === "task" && ev.text) {
      return { type: "thinking", text: String(ev.text) };
    }
    if (t === "assistant") {
      const parts = [];
      for (const block of ev.message?.content || []) {
        if (block.type === "text" && block.text) {
          parts.push(block.text);
        }
      }
      return { type: t, text: parts.join("") };
    }
    if (t === "tool_call") {
      return {
        type: t,
        name: ev.name,
        status: ev.status,
        callId: ev.call_id ?? ev.callId,
        args: ev.args,
        result: ev.status !== "running" ? ev.result : undefined,
      };
    }
    return { type: t };
  } catch {
    return { type: "unknown" };
  }
}

const lines = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const raw = (await lines.next()).value ?? "";
let input;
try {
  input = JSON.parse(raw);
} catch (e) {
  emit({ type: "error", message: `invalid stdin json: ${e.message}` });
  process.exit(1);
}

const apiKey = input.apiKey || process.env.CURSOR_API_KEY;
if (!apiKey) {
  emit({ type: "error", message: "missing apiKey and CURSOR_API_KEY" });
  process.exit(1);
}

const cwd = input.cwd;
if (!cwd || typeof cwd !== "string") {
  emit({ type: "error", message: "missing cwd" });
  process.exit(1);
}

const modelId = input.modelId || "composer-2.5";
const mcpServers = input.mcpServers && typeof input.mcpServers === "object" ? input.mcpServers : undefined;
const resumeAgentId = input.resumeAgentId || null;
const prompt = input.prompt;
if (!prompt || typeof prompt !== "string") {
  emit({ type: "error", message: "missing prompt" });
  process.exit(1);
}

const settingSources =
  Array.isArray(input.settingSources)
    ? input.settingSources
    : input.cursorWebSearch === false
      ? ["project", "user"]
      : ["project", "user", "plugins", "team"];

const asked = new Map();
let lastAsked = 0;
let answering = false;

/** What rae makes of a text the model is about to see, or of one it writes. It fails when rae cannot answer. */
function ask(kind, payload) {
  return new Promise((resolve, reject) => {
    if (!answering) return reject(new Error("rae could not check this answer for credentials, so it is not shown"));
    const id = ++lastAsked;
    asked.set(id, { resolve, reject });
    emit({ type: "ask", id, kind, ...payload });
  });
}

async function takeAnswers() {
  answering = true;
  try {
    for (let line = await lines.next(); !line.done; line = await lines.next()) {
      const { id, answer, error } = JSON.parse(line.value);
      const { resolve, reject } = asked.get(id);
      asked.delete(id);
      if (error === undefined) resolve(answer);
      else reject(new Error(error));
    }
  } catch {
    // Nothing more can be checked.
  }
  answering = false;
  for (const { reject } of asked.values()) reject(new Error("rae is gone"));
  stopCommands();
}

process.on("SIGTERM", () => {
  stopCommands();
  process.exit(143);
});

const usageAgg = {
  input_tokens: 0,
  output_tokens: 0,
  cache_read_tokens: 0,
  cache_write_tokens: 0,
};

/** @type {import("@cursor/sdk").SDKAgent | null} */
let agent = null;
try {
  const agentOpts = {
    apiKey,
    model: { id: modelId },
    local: { cwd, settingSources },
    ...(mcpServers ? { mcpServers } : {}),
  };

  if (resumeAgentId) {
    agent = await Agent.resume(resumeAgentId, agentOpts);
  } else {
    agent = await Agent.create(agentOpts);
  }

  emit({ type: "agent", agentId: agent.agentId });

  const sendOptions = {
    onDelta: ({ update }) => {
      if (update?.type === "turn-ended" && update.usage) {
        const u = update.usage;
        usageAgg.input_tokens += Number(u.inputTokens ?? 0);
        usageAgg.output_tokens += Number(u.outputTokens ?? 0);
        usageAgg.cache_read_tokens += Number(u.cacheReadTokens ?? 0);
        usageAgg.cache_write_tokens += Number(u.cacheWriteTokens ?? 0);
      }
    },
  };
  if (resumeAgentId && mcpServers) {
    sendOptions.mcpServers = mcpServers;
  }
  if (input.hidden) {
    takeAnswers();
    // Given with the message, so that the agent can also be reopened by a run that hides nothing.
    sendOptions.local = {
      fs: maskedDisk(ask, input.hidden.masked),
      reportedWorkspacePath: cwd,
      customTools: { shell: maskedShell(ask, cwd) },
    };
  }

  const run = await agent.send(prompt, sendOptions);

  /** Coalesce rapid thinking deltas into one NDJSON line per segment (reduces UI spam). */
  let thinkingBuf = "";
  const flushThinking = () => {
    const t = thinkingBuf.trim();
    if (!t) return;
    emit({ type: "stream", event: { type: "thinking", text: thinkingBuf } });
    thinkingBuf = "";
  };

  for await (const ev of run.stream()) {
    if (ev.type === "thinking") {
      thinkingBuf += ev.text ?? "";
      continue;
    }
    flushThinking();
    if (ev.type === "task" && ev.text) {
      emit({
        type: "stream",
        event: { type: "thinking", text: String(ev.text) },
      });
      continue;
    }
    emit({ type: "stream", event: summarizeEvent(ev) });
  }
  flushThinking();

  const runResult = await run.wait();
  emit({
    type: "done",
    agentId: agent.agentId,
    runResult,
    usage: usageAgg,
  });
} catch (e) {
  emit({
    type: "error",
    message: String(e?.message || e),
    stack: typeof e?.stack === "string" ? e.stack : undefined,
  });
  stopCommands();
  process.exit(1);
} finally {
  stopCommands();
  if (agent) {
    try {
      const ad = agent[Symbol.asyncDispose];
      if (typeof ad === "function") {
        await ad.call(agent);
      } else {
        agent.close();
      }
    } catch {
      try {
        agent.close();
      } catch {
        // ignore
      }
    }
  }
}
// rae keeps stdin open for its answers.
process.stdin.destroy();
