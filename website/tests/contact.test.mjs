import assert from 'node:assert/strict';
import { test } from 'node:test';
import { onRequestGet, onRequestPost } from '../functions/api/contact.js';

const origin = 'https://reverseapi.dev';
const form = { email: 'reader@example.test', message: '  Sync inventory  ', token: 'test' };

function setup(t, { verified = true, notification = true } = {}) {
  const writes = [];
  const pending = [];
  const env = {
    DB: {
      prepare: sql => ({
        bind: (...args) => ({
          async run() {
            writes.push({ sql, args });
            return { success: true, meta: { last_row_id: 7, changes: 1 } };
          },
        }),
      }),
    },
    TURNSTILE_SITE_KEY: 'public',
    TURNSTILE_SECRET: 'private',
    RESEND_API_KEY: 'private',
    CONTACT_FROM: 'contact@example.test',
  };
  const requests = t.mock.method(globalThis, 'fetch', async (url) => {
    if (url === 'https://challenges.cloudflare.com/turnstile/v0/siteverify') {
      return Response.json({ success: verified, hostname: 'reverseapi.dev', action: 'contact' });
    }
    return Response.json({}, { status: notification ? 200 : 500 });
  });
  const send = async (data, from = origin) => {
    const request = new Request(origin + '/api/contact', {
      method: 'POST',
      headers: { Origin: from, 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    });
    const response = await onRequestPost({ env, request, waitUntil: job => pending.push(job) });
    await Promise.all(pending);
    return response.status;
  };
  return { writes, env, send, requests };
}

test('public configuration only exposes the site key and requires server configuration', async t => {
  const { env, send } = setup(t);
  const request = new Request(origin + '/api/contact');
  assert.deepEqual(await onRequestGet({ env, request }).json(), { siteKey: 'public' });
  delete env.TURNSTILE_SECRET;
  env.LOCAL_CONTACT = '1';
  assert.equal(onRequestGet({ env, request }).status, 503);
  assert.equal(await send(form), 503);
});

test('invalid requests are rejected before external calls or writes', async t => {
  const { send, writes, requests } = setup(t);
  for (const data of [null, { email: 'x' }, { website: 'spam' }, { message: '  ' }, { message: 'a'.repeat(2001) }]) {
    assert.equal(await send(data && { ...form, ...data }), 400);
  }
  assert.equal(await send(form, 'https://example.test'), 403);
  assert.equal(requests.mock.callCount(), 0);
  assert.equal(writes.length, 0);
});

test('failed verification does not save or notify', async t => {
  const { send, writes, requests } = setup(t, { verified: false });
  assert.equal(await send(form), 403);
  assert.equal(requests.mock.callCount(), 1);
  assert.equal(writes.length, 0);
});

test('notification only contains a reference', async t => {
  const { send, writes, requests } = setup(t);
  assert.equal(await send(form), 201);
  assert.deepEqual(writes[0].args, [form.email, 'Sync inventory']);
  assert.deepEqual(writes[1].args, [7]);
  const [url, options] = requests.mock.calls[1].arguments;
  assert.equal(url, 'https://api.resend.com/emails');
  assert.match(options.body, /New message #7/);
  assert.doesNotMatch(options.body, /reader|inventory/);
});

test('a failed notification leaves a saved request with no notification timestamp', async t => {
  const { send, writes } = setup(t, { notification: false });
  t.mock.method(console, 'error', () => {});
  assert.equal(await send(form), 201);
  assert.equal(writes.length, 1);
  assert.deepEqual(writes[0].args, [form.email, 'Sync inventory']);
});

test('a database error never returns success or triggers an email', async t => {
  const { send, requests, env } = setup(t);
  env.DB.prepare = () => { throw new Error(); };
  assert.equal(await send(form), 503);
  assert.equal(requests.mock.callCount(), 1);
});

test('the inbox works independently of optional integrations', async t => {
  const { env, writes, requests, send } = setup(t);
  delete env.TURNSTILE_SITE_KEY;
  delete env.TURNSTILE_SECRET;
  delete env.RESEND_API_KEY;
  const request = new Request(origin + '/api/contact');
  assert.deepEqual(await onRequestGet({ env, request }).json(), { siteKey: '' });
  assert.equal(await send({ email: form.email, message: form.message }), 201);
  assert.equal(writes.length, 1);
  assert.equal(requests.mock.callCount(), 0);
});

test('an hourly limit never produces a receipt or notification', async t => {
  const { env, requests, send } = setup(t);
  env.DB.prepare = () => ({ bind: () => ({ run: async () => ({ success: true, meta: { changes: 0 } }) }) });
  assert.equal(await send(form), 429);
  assert.equal(requests.mock.callCount(), 1);
});
