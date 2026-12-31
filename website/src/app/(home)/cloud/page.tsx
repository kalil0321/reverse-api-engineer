import type { Metadata } from 'next';
import { RaeLogo } from '@/components/rae-logo';
import { JsonLd } from '@/components/json-ld';
import { appName, contactEmail, siteUrl } from '@/lib/shared';
import { ContactForm } from './contact-form';

const title = 'Would you use a hosted version of rae?';
const description = 'Reverse API Engineer runs locally. Tell us which website you’d like to automate with a hosted version of rae and what you’d like it to do.';

export const metadata: Metadata = {
  title,
  description,
  alternates: { canonical: '/cloud/' },
  openGraph: { title, description, url: '/cloud/', images: ['/reverse-api-banner.png'] },
  twitter: { title, description, card: 'summary_large_image', images: ['/reverse-api-banner.png'] },
};

function TerminalToCloud() {
  return (
    <svg viewBox="0 0 236 84" fill="none" stroke="currentColor" strokeWidth="2.2"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" className="mb-5 hidden w-56 lg:block">
      <g transform="rotate(-7 30 51)" stroke="#201815">
        <rect x="5" y="33" width="49" height="36" rx="5" fill="#201815" />
        <rect x="2" y="30" width="49" height="36" rx="5" fill="#fff7f0" />
        <path d="m14 42 7 6-7 6m12 0h10" />
      </g>
      <path d="M61 47C88 22 117 47 100 62C83 77 65 43 139 37" strokeDasharray="4 6" />
      <path d="m134 31 7 6-6 7" />
      <g stroke="#201815">
        <path d="M168 64a16 16 0 0 1-1-32 24 24 0 0 1 47 2 15 15 0 0 1 0 30Z" fill="#ff81b5" />
        <path d="M165 60a16 16 0 0 1-1-32 24 24 0 0 1 47 2 15 15 0 0 1 0 30Z" fill="#d6efff" />
        <path d="M164 28q6 0 10 4m37-2q-5 0-8 3" />
      </g>
    </svg>
  );
}

export default function CloudPage() {
  return (
    <main className="mx-auto grid min-h-[calc(100svh-3.5rem)] w-full max-w-6xl content-center items-center gap-10 px-5 pt-8 pb-14 sm:max-lg:max-w-xl sm:px-8 lg:grid-cols-2 lg:gap-16 lg:py-20">
      <JsonLd data={{
        '@context': 'https://schema.org',
        '@type': 'ContactPage',
        name: title,
        description,
        url: new URL('/cloud/', siteUrl).href,
        inLanguage: 'en',
        isPartOf: { '@type': 'WebSite', name: appName, url: siteUrl },
      }} />
      <div>
        <TerminalToCloud />
        <h1 className="hero-display" style={{ fontSize: 'clamp(2.8rem, 6.2vw, 5.5rem)', wordSpacing: '0.055em' }}>
          <RaeLogo /> <span className="ml-[0.09em]">in the</span> <em className="text-fd-primary max-[370px]:block lg:block">cloud?</em>
        </h1>
        <p className="mt-5 max-w-md text-base leading-relaxed text-ink-soft lg:mt-7 lg:text-lg">
          What website would you like to automate, and what would you like to do with it?
        </p>
        <p className="mt-4 text-sm text-ink-soft lg:mt-7">
          Prefer email?{' '}
          <a href={`mailto:${contactEmail}`} className="font-medium text-ink underline decoration-fd-primary underline-offset-4">
            {contactEmail}
          </a>
        </p>
      </div>
      <div className="relative rounded-xl border-2 border-ink bg-fd-card px-5 pt-8 pb-6 shadow-[6px_6px_0_var(--color-fd-primary)] sm:p-10">
        <span aria-hidden="true" className="absolute -top-3 left-1/2 h-6 w-24 -translate-x-1/2 -rotate-3 border border-black/10 bg-[#f4e5bb]/80 shadow-sm" />
        <ContactForm />
      </div>
    </main>
  );
}
