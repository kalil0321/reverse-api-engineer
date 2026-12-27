'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useEffect, useRef, type ReactNode } from 'react';
import { CheckIcon, ChevronDownIcon, LanguagesIcon } from 'lucide-react';
import { docsRoot, inLanguage, languageCodes, languages, splitDocsPath } from '@/lib/languages';

export function DocumentationLabel() {
  return <span>{languages[splitDocsPath(usePathname()).language].documentation}</span>;
}

/** Leads to the start of the docs, in the language being read. */
export function DocsLink({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <Link href={docsRoot(splitDocsPath(usePathname()).language)} className={className} aria-label="Docs">
      {children}
    </Link>
  );
}

/** Shows the page being read in another language. */
export function LanguageSwitcher() {
  const pathname = usePathname();
  const { language } = splitDocsPath(pathname);
  const menu = useRef<HTMLDetailsElement>(null);

  useEffect(() => {
    const close = (event: Event) => {
      if (!menu.current?.open) return;
      if (event instanceof KeyboardEvent) {
        if (event.key !== 'Escape') return;
        menu.current.querySelector('summary')?.focus();
      } else if (menu.current.contains(event.target as Node)) return;
      menu.current.open = false;
    };
    document.addEventListener('pointerdown', close);
    document.addEventListener('keydown', close);
    return () => {
      document.removeEventListener('pointerdown', close);
      document.removeEventListener('keydown', close);
    };
  }, []);

  return (
    <details ref={menu} className="group relative">
      <summary
        aria-label={`${languages[language].language}: ${languages[language].name}`}
        className="inline-flex cursor-pointer list-none items-center gap-1.5 px-3 py-1.5 text-sm text-ink-soft hover:text-ink transition-colors [&::-webkit-details-marker]:hidden"
      >
        <LanguagesIcon className="size-4" />
        <span className="hidden sm:inline">{languages[language].name}</span>
        <ChevronDownIcon className="size-3 transition-transform group-open:rotate-180" />
      </summary>
      <ul className="absolute right-0 top-full mt-2 min-w-40 rounded-xl border border-ink/10 bg-cream p-1 shadow-lg">
        {languageCodes.map((code) => (
          <li key={code}>
            <Link
              href={inLanguage(pathname, code)}
              lang={code}
              hrefLang={code}
              aria-current={code === language ? 'true' : undefined}
              onClick={() => menu.current?.removeAttribute('open')}
              className={`flex items-center justify-between gap-4 rounded-lg px-3 py-1.5 text-sm transition-colors ${
                code === language ? 'text-fd-primary font-medium' : 'text-ink-soft hover:text-ink hover:bg-ink/[0.04]'
              }`}
            >
              {languages[code].name}
              {code === language ? <CheckIcon className="size-3.5" /> : null}
            </Link>
          </li>
        ))}
      </ul>
    </details>
  );
}
