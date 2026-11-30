import { ChevronRight, FileText, Folder, FolderOpen, Image, Loader2 } from "lucide-react";
import { useState } from "react";
import type { ReactNode } from "react";
import { classNames, formatBytes } from "../lib/format";
import type { FileNode } from "../types";

interface FileTreeProps {
  nodes: FileNode[];
  selectedPath?: string;
  defaultOpen?: boolean;
  expandedPaths?: ReadonlySet<string>;
  loadingPaths?: ReadonlySet<string>;
  emptyDirectoryLabel?: string;
  loadingDirectoryLabel?: string;
  onSelect: (node: FileNode) => void;
  onToggleDirectory?: (node: FileNode) => void;
  onDirectoryOpen?: (node: FileNode) => boolean;
  renderActions?: (node: FileNode) => ReactNode;
}

function TreeNode({
  node,
  selectedPath,
  defaultOpen = true,
  expandedPaths,
  loadingPaths,
  emptyDirectoryLabel,
  loadingDirectoryLabel,
  onSelect,
  onToggleDirectory,
  onDirectoryOpen,
  renderActions,
}: {
  node: FileNode;
  selectedPath?: string;
  defaultOpen?: boolean;
  expandedPaths?: ReadonlySet<string>;
  loadingPaths?: ReadonlySet<string>;
  emptyDirectoryLabel?: string;
  loadingDirectoryLabel?: string;
  onSelect: (node: FileNode) => void;
  onToggleDirectory?: (node: FileNode) => void;
  onDirectoryOpen?: (node: FileNode) => boolean;
  renderActions?: (node: FileNode) => ReactNode;
}) {
  const [internalOpen, setInternalOpen] = useState(defaultOpen);
  const isDir = node.type === "dir";
  const controlled = expandedPaths !== undefined;
  const open = controlled ? expandedPaths.has(node.path) : internalOpen;
  const isLoading = Boolean(isDir && loadingPaths?.has(node.path));
  const isImage = !isDir && Boolean(node.mime_type?.startsWith("image/"));

  const toggle = () => {
    if (controlled) {
      onToggleDirectory?.(node);
    } else {
      setInternalOpen((value) => !value);
    }
  };

  return (
    <div>
      <div className={classNames("tree-item-row", selectedPath === node.path && "selected")}>
        {isDir ? (
          <button
            type="button"
            className="tree-toggle"
            onClick={toggle}
            title={open ? `Collapse ${node.name}` : `Expand ${node.name}`}
            aria-label={open ? `Collapse ${node.name}` : `Expand ${node.name}`}
            aria-expanded={open}
          >
            {isLoading ? (
              <Loader2 size={13} className="animate-spin text-zinc-400" />
            ) : (
              <ChevronRight
                size={14}
                className={classNames(
                  "transition",
                  open && "rotate-90",
                  node.has_children === false && "opacity-40",
                )}
              />
            )}
          </button>
        ) : (
          <span className="tree-toggle-spacer" />
        )}
        <button
          type="button"
          className="tree-item"
          onClick={() => {
            if (isDir) {
              if (!onDirectoryOpen?.(node)) toggle();
              return;
            }
            onSelect(node);
          }}
        >
          {isDir ? (
            open ? (
              <FolderOpen size={14} />
            ) : (
              <Folder size={14} />
            )
          ) : isImage ? (
            <Image size={14} />
          ) : (
            <FileText size={14} />
          )}
          <span className="min-w-0 flex-1 truncate text-left">{node.name}</span>
          {!isDir && node.size != null && <span className="text-[10px] text-zinc-400">{formatBytes(node.size)}</span>}
        </button>
        {renderActions ? <div className="tree-item-actions">{renderActions(node)}</div> : null}
      </div>

      {isDir && open ? (
        isLoading && node.children === undefined ? (
          <div className="tree-children">
            <div className="tree-status-note">{loadingDirectoryLabel || "Loading…"}</div>
          </div>
        ) : node.children && node.children.length > 0 ? (
          <div className="tree-children">
            {node.children.map((child) => (
              <TreeNode
                key={child.path}
                node={child}
                selectedPath={selectedPath}
                defaultOpen={defaultOpen}
                expandedPaths={expandedPaths}
                loadingPaths={loadingPaths}
                emptyDirectoryLabel={emptyDirectoryLabel}
                loadingDirectoryLabel={loadingDirectoryLabel}
                onSelect={onSelect}
                onToggleDirectory={onToggleDirectory}
                onDirectoryOpen={onDirectoryOpen}
                renderActions={renderActions}
              />
            ))}
          </div>
        ) : node.children && node.children.length === 0 && emptyDirectoryLabel ? (
          <div className="tree-children">
            <div className="tree-status-note">{emptyDirectoryLabel}</div>
          </div>
        ) : null
      ) : null}
    </div>
  );
}

export function FileTree({
  nodes,
  selectedPath,
  defaultOpen = true,
  expandedPaths,
  loadingPaths,
  emptyDirectoryLabel,
  loadingDirectoryLabel,
  onSelect,
  onToggleDirectory,
  onDirectoryOpen,
  renderActions,
}: FileTreeProps) {
  if (!nodes.length) {
    return <div className="empty-state">No files found</div>;
  }

  return (
    <div className="space-y-1">
      {nodes.map((node) => (
        <TreeNode
          key={node.path}
          node={node}
          selectedPath={selectedPath}
          defaultOpen={defaultOpen}
          expandedPaths={expandedPaths}
          loadingPaths={loadingPaths}
          emptyDirectoryLabel={emptyDirectoryLabel}
          loadingDirectoryLabel={loadingDirectoryLabel}
          onSelect={onSelect}
          onToggleDirectory={onToggleDirectory}
          onDirectoryOpen={onDirectoryOpen}
          renderActions={renderActions}
        />
      ))}
    </div>
  );
}
