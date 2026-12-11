import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
import { componentHarness } from './componentHarness.mjs';
const require = createRequire(import.meta.url);
const exports = {};
new Function('require', 'exports', ts.transpileModule(readFileSync(new URL('../src/lib/markdown.ts', import.meta.url), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
}).outputText)(require, exports);
const { splitMarkdownDocument: split, markdown, markdownWithoutImages } = exports;

test('splitter preserves metadata verbatim without interpreting YAML', () => {
  const raw = 'name: 中文\nsource:\n  nested: [a, b]\nunknown: !tag value';
  assert.deepEqual(split(`---\n${raw}\n---\n# Body`), { frontmatter: raw, body: '# Body' });
  assert.deepEqual(split('---\n---\nbody'), { frontmatter: '', body: 'body' });
  assert.deepEqual(split('---\r\nkey: 值\r\n---\r\nbody'), { frontmatter: 'key: 值', body: 'body' });
  assert.deepEqual(split('---\nkey: value\n---'), { frontmatter: 'key: value', body: '' });
});
test('incomplete or nonleading fences retain the entire document', () => {
  for (const source of ['# Normal', '---\ninvalid: [\nbody', '# Intro\n---\nkey: value\n---\nbody', '---\nkey: inline---\nbody']) {
    assert.deepEqual(split(source), { frontmatter: null, body: source });
  }
});
test('metadata is collapsed plain text while body HTML and image restrictions remain safe', () => {
  const source = '---\nunsafe: <script>alert(1)</script>\n---\n# Body';
  const h = componentHarness('components/Markdown.tsx', 'Markdown', {
    '../lib/markdown': exports, '../context/LocaleContext': { useLocale: () => ({ t: (_, en) => en }) },
  });
  const tree = h.render({ content: source });
  const metadata = tree.props.children[0];
  assert.equal(metadata.type, 'details'); assert.equal(metadata.props.open, undefined);
  const pre = metadata.props.children[1]; assert.equal(pre.type, 'pre');
  assert.equal(pre.props.children[0], 'unsafe: <script>alert(1)</script>');
  assert.equal(pre.props.dangerouslySetInnerHTML, undefined);
  assert.equal(markdown.render('<script>alert(1)</script>').includes('<script>'), false);
  assert.equal(markdownWithoutImages.render('![caption](https://example.com/a.png)').includes('<img'), false);
  assert.equal(markdown.render('[bad](javascript:alert(1))').includes('href="javascript:'), false);
  h.dispose();
});

test('structured relationship prose is visible while claim metadata stays collapsed', () => {
  const h = componentHarness('components/Markdown.tsx', 'Markdown', {
    '../lib/markdown': exports, '../context/LocaleContext': { useLocale: () => ({ t: (_, en) => en }) },
  });
  const tree = h.render({ content: '---\nclaims: []\n---\n', displayBody: 'Prefers green tea.' });
  const [metadata, prose] = tree.props.children;
  assert.equal(metadata.props.open, undefined);
  assert.match(prose.props.dangerouslySetInnerHTML.__html, /Prefers green tea/);
  h.dispose();
});
