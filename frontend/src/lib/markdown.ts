import MarkdownIt from "markdown-it";

const markdownOptions = {
  html: false,
  linkify: true,
  breaks: true,
  typographer: true,
};

export const markdown = new MarkdownIt(markdownOptions);

export const markdownWithoutImages = new MarkdownIt(markdownOptions);

markdownWithoutImages.renderer.rules.image = (tokens, index) => {
  const token = tokens[index];
  const src = token.attrGet("src") || "";
  const label = token.content || src || "Image";
  return markdownWithoutImages.utils.escapeHtml(label);
};

export interface SplitMarkdownDocument {
  frontmatter: string | null;
  body: string;
}

/** Split a complete leading metadata block without interpreting its YAML. */
export function splitMarkdownDocument(content: string): SplitMarkdownDocument {
  const opening = content.match(/^---\r?\n/);
  if (!opening) return { frontmatter: null, body: content };
  const closing = /^---(?:\r?\n|$)/gm;
  closing.lastIndex = opening[0].length;
  const match = closing.exec(content);
  if (!match) return { frontmatter: null, body: content };
  return {
    frontmatter: content.slice(opening[0].length, match.index).replace(/\r?\n$/, ""),
    body: content.slice(match.index + match[0].length),
  };
}
