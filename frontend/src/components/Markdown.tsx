import { markdown, markdownWithoutImages, splitMarkdownDocument } from "../lib/markdown";
import { useLocale } from "../context/LocaleContext";

interface MarkdownProps {
  content: string;
  className?: string;
  renderImages?: boolean;
}

export function Markdown({ content, className = "", renderImages = true }: MarkdownProps) {
  const { t } = useLocale();
  const renderer = renderImages ? markdown : markdownWithoutImages;
  const document = splitMarkdownDocument(content || "");
  return (
    <div className={`markdown-content ${className}`.trim()}>
      {document.frontmatter !== null ? (
        <details className="markdown-frontmatter">
          <summary>{t("文档元数据", "Document metadata")}</summary>
          <pre>{document.frontmatter}</pre>
        </details>
      ) : null}
      {document.body.trim() ? <div dangerouslySetInnerHTML={{ __html: renderer.render(document.body) }} /> : null}
    </div>
  );
}
