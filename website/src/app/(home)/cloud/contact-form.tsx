'use client';

import { useEffect, useRef, useState, type FormEvent } from 'react';
import Script from 'next/script';
import { CheckIcon } from 'lucide-react';
import { contactEmail } from '@/lib/shared';

type Turnstile = {
  render: (node: HTMLElement, options: Record<string, unknown>) => string;
  remove: (id: string) => void;
};

declare global {
  interface Window {
    turnstile: Turnstile;
  }
}

const fields = 'mt-2 block w-full rounded-lg border border-ink/30 bg-cream-soft px-3.5 py-3 text-base font-normal placeholder:text-ink/55 focus:outline-2 focus:outline-fd-primary';
const unavailable = 'The form is unavailable. Please email us directly.';

export function ContactForm() {
  const [siteKey, setSiteKey] = useState<string>();
  const [loaded, setLoaded] = useState(false);
  const [token, setToken] = useState('');
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState('');
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState(false);
  const widget = useRef<HTMLDivElement>(null);
  const receipt = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (sent) receipt.current?.scrollIntoView({ block: 'center' });
  }, [sent]);

  useEffect(() => {
    const controller = new AbortController();
    fetch('/api/contact', { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]) })
      .then(async (response) => {
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (typeof data.siteKey !== 'string') throw new Error();
        setSiteKey(data.siteKey);
      })
      .catch(() => { if (!controller.signal.aborted) setError(unavailable); });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!siteKey || !loaded || !widget.current || sent) return;
    const turnstile = window.turnstile;
    const id = turnstile.render(widget.current, {
      sitekey: siteKey,
      size: widget.current.clientWidth < 300 ? 'compact' : 'flexible',
      appearance: 'interaction-only',
      action: 'contact',
      callback: (value: string) => { setToken(value); setError((previous) => previous === unavailable ? '' : previous); },
      'expired-callback': () => setToken(''),
      'error-callback': () => { setToken(''); setError(unavailable); },
    });
    return () => turnstile.remove(id);
  }, [loaded, siteKey, attempt, sent]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const message = String(data.get('message')).trim();
    if (!message) return setError('Please name the website and describe the task.');
    setSending(true);
    setError('');
    try {
      const response = await fetch('/api/contact', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: data.get('email'), message, token, website: data.get('website') }),
      });
      if (response.status === 400) setError('Please check your email address and message.');
      else if (response.status === 429) setError('Too many messages. Try later or email us directly.');
      else if (response.status === 403) setError('Verification failed. Please try again.');
      else if (!response.ok || !(await response.json()).saved) throw new Error();
      else return setSent(true);
    } catch {
      setError('We couldn’t confirm delivery. Please try again or email us directly.');
    } finally {
      setSending(false);
      setToken('');
      setAttempt((value) => value + 1);
    }
  }

  if (sent) {
    return (
      <div ref={receipt} role="status" className="py-10">
        <CheckIcon aria-hidden="true" className="mb-5 size-10 rounded-full bg-mint p-2" />
        <h2 className="font-display text-3xl italic">Thanks for the note!</h2>
        <p className="mt-3 text-ink-soft">We’ve received your message.</p>
      </div>
    );
  }

  return (
    <form action="/api/contact" method="post" onSubmit={submit} className="space-y-5 text-sm">
      <label className="block font-medium">
        Your email
        <input name="email" type="email" required autoComplete="email" maxLength={254} placeholder="you@company.com" className={fields} />
      </label>
      <label className="block font-medium">
        Your use case
        <textarea name="message" required maxLength={2000} rows={4} aria-describedby="privacy"
          placeholder="I’d like to sync stock levels from supplier.example to our store every morning."
          className={`${fields} min-h-24 resize-y`} />
      </label>
      <p id="privacy" className="-mt-3 text-xs leading-relaxed text-ink-soft">
        Leave out passwords, tokens and private data.
      </p>
      <input hidden name="website" autoComplete="off" tabIndex={-1} />
      {siteKey && (
        <>
          <Script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"
            onReady={() => setLoaded(true)} onError={() => setError(unavailable)} />
          <div ref={widget} className="empty:hidden" />
        </>
      )}
      {error && <p role="alert" className="text-sm">{error} <a className="underline" href={`mailto:${contactEmail}`}>{contactEmail}</a></p>}
      <button type="submit" disabled={sending || siteKey === undefined || (!!siteKey && !token)}
        className="btn-primary w-full min-w-28 cursor-pointer justify-center disabled:cursor-wait disabled:opacity-60 sm:w-auto">
        {sending ? 'Sending…' : 'Send'}
      </button>
    </form>
  );
}
