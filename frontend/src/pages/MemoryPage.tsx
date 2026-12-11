import { useMemo, useState } from "react";
import { FileTree } from "../components/FileTree";
import { Markdown } from "../components/Markdown";
import {
  EmptyState,
  PageShell,
} from "../components/ui";
import { useLocale } from "../context/LocaleContext";
import { FileBrowser } from "../components/FileBrowser";
import { getMemoryTree, readMemoryFile } from "../lib/api";
import { formatTimestamp } from "../lib/format";
import { useLazyFileTree } from "../lib/useLazyFileTree";
import type { FileNode, FileReadResult } from "../types";

const TIME_SCOPES = new Set(["daily", "weekly", "monthly", "yearly"]);
const NOTE_SCOPE = "notes";

export function MemoryPage() {
  const { t } = useLocale();

  const {
    tree,
    loading,
    error,
    setError,
    expandedPaths,
    loadingPaths,
    reload,
    toggleDirectory,
    revealPath,
  } = useLazyFileTree(getMemoryTree);

  const [selected, setSelected] = useState<FileReadResult | null>(null);

  const selectFile = async (node: FileNode, options?: { revealInTree?: boolean }) => {
    if (node.type === "dir") return;
    setError("");
    try {
      setSelected(await readMemoryFile(node.path));
      if (options?.revealInTree) {
        void revealPath(node.path);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const { timeNodes, relNodes, noteNodes } = useMemo(() => {
    const time: FileNode[] = [];
    const rel: FileNode[] = [];
    const notes: FileNode[] = [];
    for (const node of tree) {
      if (TIME_SCOPES.has(node.name)) {
        time.push(node);
      } else if (node.name === NOTE_SCOPE) {
        notes.push(node);
      } else {
        rel.push(node);
      }
    }
    return { timeNodes: time, relNodes: rel, noteNodes: notes };
  }, [tree]);

  const groups = [
    { label: t("时间线记录", "Timeline"), nodes: timeNodes },
    { label: t("人物与关系", "Relationships"), nodes: relNodes },
    { label: t("长期笔记", "Notes"), nodes: noteNodes },
  ];
  const emptyDirLabel = t("暂无条目", "Empty");
  const loadingDirLabel = t("加载中…", "Loading…");

  return (
    <PageShell>
      <FileBrowser
        space="memory"
        subtitle={t("随时间沉淀的日记、人物印象与长期笔记", "Journals, relationships, and notes remembered over time")}
        error={error} setError={setError} onRefresh={() => void reload()}
        onSelectResult={item => void selectFile(item, { revealInTree: true })}
        hasSelection={Boolean(selected)}
        onBack={() => setSelected(null)}
        sidebar={
          loading ? (
            <EmptyState title={t("正在读取记忆…", "Loading...")} />
          ) : !tree.length ? (
            <EmptyState title={t("还没有沉淀的记忆", "No memories yet")}>
              {t("多和智能体聊聊你的日常与偏好，它会自动整理并记住重要内容。", "Chat with your Agent and it will organize key memories automatically.")}
            </EmptyState>
          ) : (
            <div className="space-y-4">
              {groups.map(({ label, nodes }) => nodes.length > 0 && (
                <div key={label}>
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--muted-foreground)] mb-1.5 px-2">
                    {label}
                  </div>
                  <FileTree
                    nodes={nodes}
                    selectedPath={selected?.path}
                    expandedPaths={expandedPaths}
                    loadingPaths={loadingPaths}
                    emptyDirectoryLabel={emptyDirLabel}
                    loadingDirectoryLabel={loadingDirLabel}
                    onSelect={(node) => void selectFile(node)}
                    onToggleDirectory={(node) => void toggleDirectory(node)}
                  />
                </div>
              ))}
            </div>
          )
        }
      >
        {selected ? (
          <div className="max-w-[760px] mx-auto w-full">
            <div className="content-heading">
              <h3>{selected.name || selected.path}</h3>
              <span>{formatTimestamp(selected.modified)}</span>
            </div>
            <Markdown content={selected.content} displayBody={selected.display_body} />
          </div>
        ) : (
          <EmptyState title={t("选择左侧条目阅读记忆", "Select a memory to read")} className="h-full">
            {t("你可以在这里查阅智能体对每日对话、重要偏好和长期事项的记录。", "Browse daily reflections, relationship notes, and long-term context.")}
          </EmptyState>
        )}
      </FileBrowser>
    </PageShell>
  );
}
