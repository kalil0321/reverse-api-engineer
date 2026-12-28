function json(body, status = 200) {
  return Response.json(body, { status, headers: { 'Cache-Control': 'no-store' } });
}

function localPreview(request, env) {
  return env.LOCAL_CONTACT === '1' && ['localhost', '127.0.0.1'].includes(new URL(request.url).hostname);
}

function configured(env) {
  // Reject an incomplete widget configuration.
  return Boolean(env.TURNSTILE_SITE_KEY) === Boolean(env.TURNSTILE_SECRET);
}

export function onRequestGet({ request, env }) {
  const local = localPreview(request, env);
  if (!env.DB || (!local && !configured(env))) return json({}, 503);
  return json({ siteKey: local ? '' : (env.TURNSTILE_SITE_KEY || '') });
}

async function verify(token, hostname, secret) {
  if (typeof token !== 'string' || !token || token.length > 2048) return false;
  const response = await fetch('https://challenges.cloudflare.com/turnstile/v0/siteverify', {
    method: 'POST',
    body: new URLSearchParams({ secret, response: token }),
    signal: AbortSignal.timeout(8000),
  });
  if (!response.ok) return false;
  const result = await response.json();
  return result.success && result.hostname === hostname && result.action === 'contact';
}

// Only send a receipt number. The message and contact details stay in D1.
async function notify(env, id) {
  try {
    const response = await fetch('https://api.resend.com/emails', {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${env.RESEND_API_KEY}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        from: env.CONTACT_FROM,
        to: ['kalil@reverseapi.dev'],
        subject: `rae · New message #${id}`,
        text: `Open contact_requests in D1 to read message #${id}.`,
      }),
      signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) throw new Error();
    await env.DB.prepare('UPDATE contact_requests SET notified_at = CURRENT_TIMESTAMP WHERE id = ?').bind(id).run();
  } catch {
    console.error('Contact notification failed', id);
  }
}

export async function onRequestPost({ request, env, waitUntil }) {
  const url = new URL(request.url);
  const local = localPreview(request, env);
  if (request.headers.get('Origin') !== url.origin) return json({}, 403);
  if (!env.DB || (!local && !configured(env))) return json({}, 503);
  if (request.headers.get('Content-Type')?.split(';')[0] !== 'application/json') return json({}, 415);
  if (Number(request.headers.get('Content-Length')) > 20000) return json({}, 413);
  const data = await request.json().catch(() => null);
  const email = typeof data?.email === 'string' ? data.email.trim() : '';
  const message = typeof data?.message === 'string' ? data.message.trim() : '';
  if (data?.website || email.length > 254 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email) ||
      !message || message.length > 2000) {
    return json({}, 400);
  }
  try {
    if (!local && env.TURNSTILE_SECRET && !await verify(data.token, url.hostname, env.TURNSTILE_SECRET)) return json({}, 403);
    const result = await env.DB.prepare(
      `INSERT INTO contact_requests (email, message)
       SELECT ?, ?
       WHERE (SELECT count(*) FROM contact_requests
              WHERE created_at >= datetime('now', '-1 hour')) < 100`
    ).bind(email, message).run();
    if (!result.success) return json({}, 503);
    if (!result.meta.changes) return json({}, 429);
    if (!local && env.RESEND_API_KEY && env.CONTACT_FROM) {
      waitUntil(notify(env, result.meta.last_row_id));
    }
    return json({ saved: true }, 201);
  } catch {
    return json({}, 503);
  }
}
