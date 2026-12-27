import fs from 'node:fs';
import path from 'node:path';
import matter from 'gray-matter';
import { docsRoot, isTranslation, languageCodes, type Language } from './languages';

const DOCS_DIR = path.join(process.cwd(), 'content', 'docs');
const BASE_URL = '/docs';

// ─── Types ────────────────────────────────────────────────────────────────

export interface DocFrontmatter {
  title: string;
  pageTitle?: string;
  description?: string;
}

export interface DocPage {
  slug: string[];             // [], ['installation'], ['modes', 'agent'], without the language
  url: string;                // /docs, /docs/installation, /docs/fr/modes/agent
  language: Language;
  translated: boolean;        // false when it shows the English text for want of its own
  filePath: string;           // absolute fs path
  frontmatter: DocFrontmatter;
  content: string;            // raw MDX body (no frontmatter)
}

export type TreeNode =
  | { type: 'page'; url: string; title: string }
  | { type: 'folder'; title: string; children: TreeNode[] }
  | { type: 'separator'; title: string };

// ─── Helpers ──────────────────────────────────────────────────────────────

function readMeta(dir: string): { pages?: string[]; title?: string; labels?: Record<string, string> } | null {
  const p = path.join(dir, 'meta.json');
  if (!fs.existsSync(p)) return null;
  return JSON.parse(fs.readFileSync(p, 'utf8'));
}

function titleCase(s: string): string {
  return s.replace(/[-_]/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

function isSeparator(name: string): string | null {
  const m = name.match(/^-{3}(.+?)-{3}$/);
  return m ? m[1] : null;
}

/* Sanitise a docs URL to a relative path under /docs/. Filenames come from
   the local filesystem and are inherently safe, but this guard satisfies
   static analysers that taint-track every fs-derived string. */
function safeDocsUrl(url: string): string {
  return /^\/docs(\/[A-Za-z0-9\-_/]*)?$/.test(url) ? url : BASE_URL;
}

// ─── Page loader ──────────────────────────────────────────────────────────

function languageDir(language: Language): string {
  return language === 'en' ? DOCS_DIR : path.join(DOCS_DIR, language);
}

export function getDocPage(slug: string[] | undefined): DocPage | null {
  const segments = [...(slug ?? [])];
  const language: Language = isTranslation(segments[0]) ? (segments.shift() as Language) : 'en';
  const candidates: string[] = [];

  for (const dir of new Set([languageDir(language), DOCS_DIR])) {
    if (segments.length === 0) {
      candidates.push(path.join(dir, 'index.mdx'));
    } else {
      candidates.push(path.join(dir, ...segments) + '.mdx');
      candidates.push(path.join(dir, ...segments, 'index.mdx'));
    }
  }

  for (const filePath of candidates) {
    if (fs.existsSync(filePath)) {
      const raw = fs.readFileSync(filePath, 'utf8');
      const parsed = matter(raw);
      const url = [docsRoot(language), ...segments].join('/');
      return {
        slug: segments,
        url: safeDocsUrl(url),
        language,
        translated: filePath.startsWith(languageDir(language) + path.sep),
        filePath,
        frontmatter: parsed.data as DocFrontmatter,
        content: parsed.content,
      };
    }
  }
  return null;
}

// ─── All pages (for static params) ────────────────────────────────────────

export function getAllDocPages(): DocPage[] {
  const out: DocPage[] = [];
  walk(DOCS_DIR, []);
  return out;

  // Every English page is in every language, translated or not.
  function add(slug: string[]) {
    for (const language of languageCodes) {
      const page = getDocPage(language === 'en' ? slug : [language, ...slug]);
      if (page) out.push(page);
    }
  }

  function walk(dir: string, segments: string[]) {
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    for (const entry of entries) {
      if (entry.name === 'meta.json') continue;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (segments.length === 0 && isTranslation(entry.name)) continue;
        walk(full, [...segments, entry.name]);
      } else if (entry.name.endsWith('.mdx')) {
        const base = entry.name.replace(/\.mdx$/, '');
        add(base === 'index' ? segments : [...segments, base]);
      }
    }
  }
}

// ─── Sidebar tree ─────────────────────────────────────────────────────────

/* The order comes from the English meta.json files. A translation's own meta.json gives the words of its menu:
   the title of the folder, and in "labels" those of the separators. */
export function getDocTree(language: Language = 'en'): TreeNode[] {
  return buildTree(language, []);
}

export function getDocTrees(): Record<Language, TreeNode[]> {
  return Object.fromEntries(languageCodes.map((l) => [l, getDocTree(l)])) as Record<Language, TreeNode[]>;
}

function buildTree(language: Language, segments: string[]): TreeNode[] {
  const dir = path.join(DOCS_DIR, ...segments);
  const labels = readMeta(path.join(languageDir(language), ...segments))?.labels ?? {};
  const names = fs
    .readdirSync(dir, { withFileTypes: true })
    .filter((e) => e.isDirectory() || e.name.endsWith('.mdx'))
    .map((e) => e.name.replace(/\.mdx$/, ''))
    .filter((name) => name !== 'index' && !(segments.length === 0 && isTranslation(name)));

  const tree: TreeNode[] = [];
  for (const item of readMeta(dir)?.pages ?? names) {
    const separator = isSeparator(item)?.trim();
    if (separator) {
      tree.push({ type: 'separator', title: labels[separator] ?? separator });
      continue;
    }

    const folder = path.join(dir, item);
    if (fs.existsSync(folder) && fs.statSync(folder).isDirectory()) {
      const own = readMeta(path.join(languageDir(language), ...segments, item));
      tree.push({
        type: 'folder',
        title: own?.title ?? readMeta(folder)?.title ?? titleCase(item),
        children: buildTree(language, [...segments, item]),
      });
      continue;
    }

    const slug = item === 'index' ? segments : [...segments, item];
    const page = getDocPage(language === 'en' ? slug : [language, ...slug]);
    if (page) tree.push({ type: 'page', url: page.url, title: page.frontmatter.title ?? titleCase(item) });
  }
  return tree;
}

// ─── Flatten tree for prev/next nav ───────────────────────────────────────

export function flattenTree(nodes: TreeNode[]): Array<{ url: string; title: string }> {
  const out: Array<{ url: string; title: string }> = [];
  for (const n of nodes) {
    if (n.type === 'page') out.push({ url: safeDocsUrl(n.url), title: n.title });
    if (n.type === 'folder') out.push(...flattenTree(n.children));
  }
  return out;
}

