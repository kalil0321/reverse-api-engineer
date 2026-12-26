/* The languages of the docs. English is at /docs, any other at /docs/<code>, with the same file names in
   content/docs/<code>. A page that has no translation shows the English one under its own address. */

export const languages = {
  en: {
    name: 'English',
    documentation: 'Documentation',
    language: 'Language',
    previous: 'Previous',
    next: 'Next',
    untranslated: '',
  },
  fr: {
    name: 'Français',
    documentation: 'Documentation',
    language: 'Langue',
    previous: 'Précédent',
    next: 'Suivant',
    untranslated: "Cette page n'est pas encore traduite. La voici en anglais.",
  },
  zh: {
    name: '简体中文',
    documentation: '文档',
    language: '语言',
    previous: '上一页',
    next: '下一页',
    untranslated: '本页尚未翻译，以下为英文内容。',
  },
} as const;

export type Language = keyof typeof languages;

export const languageCodes = Object.keys(languages) as Language[];

export function isTranslation(segment: string | undefined): segment is Language {
  return segment !== undefined && segment !== 'en' && Object.hasOwn(languages, segment);
}

export function docsRoot(language: Language): string {
  return language === 'en' ? '/docs' : `/docs/${language}`;
}

/** The language of an address and the rest of it: `/docs/fr/modes/agent/` gives `fr` and `/modes/agent`. */
export function splitDocsPath(pathname: string): { language: Language; rest: string } {
  const segments = pathname.replace(/^\/docs/, '').split('/').filter(Boolean);
  const language: Language = isTranslation(segments[0]) ? (segments.shift() as Language) : 'en';
  return { language, rest: segments.map((s) => `/${s}`).join('') };
}

/** The same docs page in another language; any other address is left as it is. */
export function inLanguage(href: string, language: Language): string {
  if (!/^\/docs(?=$|[/#?])/.test(href)) return href;
  const [, path, tail] = href.match(/^([^#?]*)(.*)$/) as RegExpMatchArray;
  return docsRoot(language) + splitDocsPath(path).rest + tail;
}
