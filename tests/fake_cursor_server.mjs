// Stands for Cursor's server, for its real SDK: asks the agent's machine for each call of FAKE_CURSOR_CALLS in turn, and
// prints a JSON line for each with all that came back, as text. Messages are in protobuf, written by hand.
import { createServer } from "node:http";

const varint = (n) => {
  const bytes = [];
  for (; n > 127; n = Math.floor(n / 128)) bytes.push((n % 128) | 128);
  return Buffer.from([...bytes, n]);
};
const field = (n, value) =>
  typeof value === "number"
    ? Buffer.concat([varint(n * 8), varint(value)])
    : Buffer.concat([varint(n * 8 + 2), varint(Buffer.byteLength(value)), Buffer.from(value)]);
const message = (...fields) => Buffer.concat(fields);

function* read(bytes) {
  for (let at = 0; at < bytes.length; ) {
    const number = () => {
      let value = 0;
      for (let scale = 1; ; scale *= 128) {
        const byte = bytes[at++];
        value += (byte & 127) * scale;
        if (byte < 128) return value;
      }
    };
    const key = number();
    const [n, kind] = [Math.floor(key / 8), key % 8];
    if (kind === 0) yield [n, number()];
    else {
      const length = kind === 1 ? 8 : kind === 5 ? 4 : number();
      yield [n, bytes.subarray(at, at + length)];
      at += length;
    }
  }
}

const args = (given) => Object.entries(given).map(([key, value]) => field(2, message(field(1, key), field(2, field(3, value)))));
// The field of ExecServerMessage, then its value, for a call's id.
const CALLS = {
  shell: (command, id) => [11, message(field(1, "custom-user-tools-shell"), ...args({ command }), field(3, id), field(4, "custom-user-tools"), field(5, "shell"))],
  cursor_shell: (command, id) => [14, message(field(1, command), field(4, id), field(12, 1))],
  cursor_old_shell: (command, id) => [2, message(field(1, command), field(4, id), field(12, 1))],
  cursor_background: (command, id) => [16, message(field(1, command), field(3, id), field(12, 1))],
  cursor_bash: (command, id) => [52, message(field(1, command), field(4, id), field(12, 1))],
  browser: ([tool, given = {}], id) => [11, message(field(1, `playwright-${tool}`), ...args(given), field(3, id), field(4, "playwright"), field(5, tool))],
  read: (path, id) => [7, message(field(1, path), field(2, id))],
};

const calls = JSON.parse(process.env.FAKE_CURSOR_CALLS);
let stream;
let at = -1;
let came = [];
let taken = 0;
const waiting = new Map();

const send = (bytes, end = 0) => {
  const head = Buffer.alloc(5);
  head[0] = end;
  head.writeUInt32BE(bytes.length, 1);
  stream.write(Buffer.concat([head, bytes]));
};

function next() {
  if (at >= 0) console.log(JSON.stringify({ call: calls[at], came: Buffer.concat(came).toString("latin1") }));
  came = [];
  at += 1;
  if (at < calls.length) {
    const [[kind, given]] = Object.entries(calls[at]);
    const id = `call-${at}`;
    // The SDK holds a call until the conversation it keeps has it.
    const pending = { role: "assistant", content: [{ type: "tool-call", toolCallId: id, toolName: kind, args: {} }] };
    send(field(3, field(4, JSON.stringify(pending))));
    return send(field(2, message(field(1, at + 1), field(15, `e${at}`), field(...CALLS[kind](given, id)))));
  }
  send(field(1, field(1, field(1, "done"))));
  send(field(1, field(14, message(field(1, 3), field(2, 4)))));
  send(field(3, message()));
  send(Buffer.from("{}"), 2);
  stream.end();
}

function took(bytes) {
  for (const [kind, value] of read(bytes)) {
    if (kind === 1) next();
    if (kind === 2) came.push(value);
    if (kind === 5) {
      came.push(value);
      if ([...read(value)].some(([n]) => n === 1 || n === 2)) next(); // the end of the answer, or an error
    }
  }
}

function takeInOrder() {
  for (; stream && waiting.has(taken); taken += 1) took(waiting.get(taken));
}

const server = createServer((request, response) => {
  const parts = [];
  request.on("data", (part) => parts.push(part));
  request.on("end", () => {
    const body = Buffer.concat(parts);
    if (request.url.endsWith("exchange_user_api_key")) {
      response.setHeader("Content-Type", "application/json");
      return response.end('{"accessToken": "none"}');
    }
    if (request.url.endsWith("/RunSSE")) {
      response.setHeader("Content-Type", request.headers["content-type"]);
      response.flushHeaders();
      stream = response;
      takeInOrder();
      return undefined;
    }
    response.setHeader("Content-Type", "application/proto");
    response.end();
    if (request.url.endsWith("/BidiAppend")) {
      const sent = Object.fromEntries(read(body));
      waiting.set(sent[3] ?? 0, sent[4] ?? Buffer.from(String(sent[1]), "hex")); // requests may overtake each other
      takeInOrder();
    }
    return undefined;
  });
});
server.listen(0, "127.0.0.1", () => console.log(JSON.stringify({ port: server.address().port })));
