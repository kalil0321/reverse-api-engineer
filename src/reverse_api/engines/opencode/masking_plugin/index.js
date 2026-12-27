// Loaded by the OpenCode server rae starts: what a tool answers goes through rae, which hides the site's credentials,
// before OpenCode keeps it or shows it to the model. An answer rae could not check is withheld.
import { lstatSync } from 'node:fs'
import { connect } from 'node:net'

const WITHHELD = 'rae could not check this answer for credentials, so it is not shown. Try again, or write less at once.'
const LONGEST_WAIT = 60_000

/** One line of JSON each way. Not fetch: that would go through the user's HTTP proxy. */
function ask({ port, key }, question) {
  return new Promise((resolve, reject) => {
    const socket = connect(port, '127.0.0.1')
    const chunks = []
    socket.setTimeout(LONGEST_WAIT, () => socket.destroy(new Error('no answer')))
    socket.on('connect', () => socket.write(JSON.stringify({ key, ...question }) + '\n'))
    socket.on('data', (chunk) => chunks.push(chunk))
    socket.on('error', reject)
    socket.on('close', () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')).answer)
      } catch (error) {
        reject(error)
      }
    })
  })
}

const isText = (part) => part?.type === 'text'

async function maskResult(rae, event) {
  const { content, output, metadata } = event.result
  const parts = Array.isArray(content) ? content : []
  try {
    const { parts: texts, ...rest } = await ask(rae, {
      input: event.input,
      answer: {
        parts: Array.isArray(content) ? parts.filter(isText) : content,
        output: parts.every(isText) ? output : undefined, // a picture is sent as it is, once
        metadata,
      },
    })
    event.result = rest
    if (Array.isArray(content)) event.result.content = parts.map((part) => (isText(part) ? texts.shift() : part))
    else if (content !== undefined) event.result.content = texts
  } catch {
    event.result = { output: WITHHELD, content: [{ type: 'text', text: WITHHELD }] }
  }
}

async function maskError(rae, event) {
  const { message, metadata } = event.error
  const question = { input: event.input, answer: { message, metadata } }
  const shown = await ask(rae, question).catch(() => ({ message: WITHHELD }))
  event.error = Object.assign(Object.create(Object.getPrototypeOf(event.error)), { _tag: event.error._tag, metadata: undefined, ...shown })
}

const isBackground = (part) => part?.type === 'text' && part.text.startsWith('<background-result')

/** What a command left in the background printed comes as a message, not as a tool's answer. */
function backgroundResults(rae) {
  const seen = new Map()
  const masked = async (text) => {
    if (!seen.has(text)) seen.set(text, await ask(rae, { answer: text }))
    return seen.get(text)
  }
  const show = async (part) => (isBackground(part) ? { ...part, text: await masked(part.text).catch(() => WITHHELD) } : part)
  return async (event) => {
    event.messages = await Promise.all(
      event.messages.map(async (message) =>
        message.role === 'user' && message.content?.some?.(isBackground)
          ? { ...message, content: await Promise.all(message.content.map(show)) }
          : message,
      ),
    )
  }
}

/** OpenCode keeps what each command printed in a file: rae masks these when the run ends. */
async function tellOfFiles(rae, context) {
  for await (const event of context.event.subscribe({ types: ['shell.created'] })) {
    const kept = event.data?.info?.file
    if (!kept) continue
    let identity
    try {
      const file = lstatSync(kept, { bigint: true })
      if (file.isFile()) identity = [String(file.dev), String(file.ino)]
    } catch {
      // Report a file we cannot identify too.
    }
    await ask(rae, { kept, identity }).catch(() => console.warn('rae could not register the command output for masking:', kept))
  }
}

export default {
  id: 'rae.masking',
  async setup(context) {
    const rae = context.options
    await context.tool.hook('execute.after', (event) => (event.status === 'error' ? maskError(rae, event) : maskResult(rae, event)))
    await context.session.hook('context', backgroundResults(rae))
    await context.session.hook('compaction', backgroundResults(rae))
    await context.shell.hook('create.before', (event) => {
      for (const name of Object.keys(event.env)) if (name.startsWith('OPENCODE_CONFIG')) delete event.env[name]
    })
    tellOfFiles(rae, context).catch(() => console.warn('rae could not track command output files'))
  },
}
