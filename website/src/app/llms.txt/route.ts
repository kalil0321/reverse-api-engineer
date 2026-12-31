import { NextResponse } from 'next/server';
import { getDocTree, flattenTree } from '@/lib/docs';
import { docsRoot, languageCodes, languages } from '@/lib/languages';
import { appName, appTagline, siteUrl, githubUrl, pypiUrl } from '@/lib/shared';

export const dynamic = 'force-static';

export function GET() {
  const pages = flattenTree(getDocTree());

  const editions = languageCodes
    .map((code) => `[${languages[code].name}](${new URL(docsRoot(code) + '/', siteUrl)})`)
    .join(' · ');

  const docLines = pages
    .map((p) => `- [${p.title}](${new URL(p.url + '/', siteUrl)})`)
    .join('\n');

  const body = `# ${appName}

> ${appTagline}

${appName} is an open-source CLI that turns a website into an API client. You browse the site in manual mode, or an agent browses it in agent mode. The agent you choose then reads the captured requests, writes a client and tries it on the site. Output languages: Python, JavaScript, TypeScript, Go, Java, C#, PHP, Ruby, C, and PowerShell.

## Documentation

${editions}

${docLines}

## Project

- Repository: ${githubUrl}
- PyPI: ${pypiUrl}
- License: MIT
- rae runs locally. [Share a use case for a hosted version](${new URL('/cloud/', siteUrl)}).
`;

  return new NextResponse(body, {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}
