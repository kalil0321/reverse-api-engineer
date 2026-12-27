import { NextResponse } from 'next/server';
import { getDocTree, flattenTree } from '@/lib/docs';
import { appName, appTagline, siteUrl, githubUrl, pypiUrl } from '@/lib/shared';

export const dynamic = 'force-static';

export function GET() {
  const pages = flattenTree(getDocTree());

  const docLines = pages
    .map((p) => `- [${p.title}](${new URL(p.url, siteUrl).toString()})`)
    .join('\n');

  const body = `# ${appName}

> ${appTagline}

${appName} is an open-source CLI that turns a website into an API client. You browse the site in manual mode, or an agent browses it in agent mode. The agent you choose then reads the captured requests, writes a client and tries it on the site. Output languages: Python, JavaScript, TypeScript, Go, Java, C#, PHP, Ruby, C, and PowerShell.

## Documentation

${docLines}

## Project

- Repository: ${githubUrl}
- PyPI: ${pypiUrl}
- License: MIT
`;

  return new NextResponse(body, {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}
