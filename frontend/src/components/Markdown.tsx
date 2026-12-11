import { markdown, markdownWithoutImages, splitMarkdownDocument } from "../lib/markdown";
import { useLocale } from "../context/LocaleContext";

interface MarkdownProps {
  content: string;
  displayBody?: string;
  className?: string;
  renderImages?: boolean;
}

export function Markdown({ content, displayBody, className = "", renderImages = true }: MarkdownProps) {
  const { t } = useLocale();
  const renderer = renderImages ? markdown : markdownWithoutImages;
  const document = splitMarkdownDocument(content || "");
  const body = displayBody ?? document.body;
  return (
    <div className={`markdown-content ${className}`.trim()}>
      {document.frontmatter !== null ? (
        <details className="markdown-frontmatter">
          <summary>{t("文档元数据", "Document metadata")}</summary>
          <pre>{document.frontmatter}</pre>
        </details>
      ) : null}
      {body.trim() ? <div dangerouslySetInnerHTML={{ __html: renderer.render(body) }} /> : null}
    </div>
  );
}
