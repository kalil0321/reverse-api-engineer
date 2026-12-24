// The shell OpenCode runs a sandboxed run's commands with, as `bash -c <command>`: each one is held by Anthropic's
// Sandbox Runtime. Whatever goes wrong here ends the command before it starts.
import { spawn } from 'node:child_process'
import { lookup } from 'node:dns/promises'
import { readFileSync } from 'node:fs'
import { BlockList, isIP } from 'node:net'
import { pathToFileURL } from 'node:url'

const [settingsFile, flag, command, ...rest] = process.argv.slice(2)

function refuse(reason) {
  console.error(`sandbox: ${reason}`)
  process.exit(126)
}

if (flag !== '-c' || command === undefined || rest.length) refuse('this shell only takes -c and a command')

const settings = JSON.parse(readFileSync(settingsFile, 'utf8'))
for (const name of Object.keys(process.env)) {
  if (settings.hidden.includes(name) || name.startsWith('OPENCODE_')) delete process.env[name]
}
Object.assign(process.env, settings.env)

const near = new BlockList()
for (const range of settings.sandbox.network.deniedResolvedAddresses) {
  const [address, bits] = range.split('/')
  near.addSubnet(address, Number(bits), isIP(address) === 6 ? 'ipv6' : 'ipv4')
}

const isNear = (address) => near.check(address, isIP(address) === 6 ? 'ipv6' : 'ipv4')

// Every public site is open. The library also refuses a name that leads to a near address as it dials it, but takes
// an address given as such, and any name when the way out is a proxy of the user's.
async function isPublic({ host }) {
  try {
    const found = await lookup(host.replace(/^\[|\]$/g, ''), { all: true })
    return found.length > 0 && !found.some(({ address }) => isNear(address))
  } catch {
    return false
  }
}

let held
try {
  const { SandboxManager } = await import(pathToFileURL(settings.library).href)
  await SandboxManager.initialize(settings.sandbox, isPublic)
  held = await SandboxManager.wrapWithSandbox(command, '/bin/bash')
} catch (error) {
  refuse(error.message)
}
if (!held || held === command) refuse('the command could not be held')

const child = spawn('/bin/bash', ['-c', held], { stdio: 'inherit' })
for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(signal, () => child.kill(signal))
child.on('error', (error) => refuse(error.message))
child.on('exit', (code, signal) => process.exit(signal ? 143 : code))
