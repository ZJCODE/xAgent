import { FileIcon } from "lucide-react";
import type { AttachmentAsset } from "../types";
import { workspaceBlobUrl } from "../lib/api";
import { classNames, formatBytes } from "../lib/format";

export function attachmentUrl(attachment: AttachmentAsset): string {
  return attachment.blob_url || (attachment.path ? workspaceBlobUrl(attachment.path) : "");
}

export function attachmentLabel(attachment: AttachmentAsset): string {
  return (
    attachment.caption ||
    attachment.original_name ||
    attachment.file_name ||
    attachment.path?.split("/").pop() ||
    "Attachment"
  );
}

export function isImageAttachment(attachment: AttachmentAsset): boolean {
  return attachment.kind === "image" || Boolean(attachment.mime_type?.startsWith("image/"));
}

export function messageImageUrls(images: string[], attachments: AttachmentAsset[] = []): string[] {
  const urls = [...images, ...attachments.filter(isImageAttachment).map(attachmentUrl)];
  return [...new Set(urls.filter(Boolean))];
}

export function fileAttachments(attachments?: AttachmentAsset[]): AttachmentAsset[] {
  return (attachments || []).filter((attachment) => !isImageAttachment(attachment));
}

export function FilePreviewBubble({ attachment, archive = false }: { attachment: AttachmentAsset; archive?: boolean }) {
  const url = attachmentUrl(attachment);
  const label = attachmentLabel(attachment);
  const size = formatBytes(attachment.size_bytes);
  return (
    <a className={classNames("file-preview-bubble", archive && "archive-file-preview")} href={url} target="_blank" rel="noreferrer" download={label}>
      <span className="file-preview-icon" aria-hidden="true">
        <FileIcon size={archive ? 26 : 22} />
      </span>
      <span className="file-preview-meta">
        <span className="file-preview-name">{label}</span>
        {size ? <span className="file-preview-size">{size}</span> : null}
      </span>
    </a>
  );
}
