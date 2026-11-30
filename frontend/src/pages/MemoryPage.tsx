import { RefreshCw } from "lucide-react";
import { useCallback, useMemo, useState } from "react";
import { FileTree } from "../components/FileTree";
import { Markdown } from "../components/Markdown";
import {
  BrowserLayout,
  EmptyState,
  IconButton,
  PageShell,
  PageToolbar,
  SearchField,
  SegmentedControl,
} from "../components/ui";
import { useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { getMemoryTree, readMemoryFile, searchMemory } from "../lib/api";
import { formatTimestamp } from "../lib/format";
import { useLazyFileTree } from "../lib/useLazyFileTree";
import type { FileNode, FileReadResult, SearchResult } from "../types";

const TIME_SCOPES = new Set(["daily", "weekly", "monthly", "yearly"]);
const NOTE_SCOPE = "notes";

export function MemoryPage() {
  const { t } = useLocale();
  const { navigate } = useNavigation();

  const fetchMemoryDirectory = useCallback(async (dirPath: string) => {
    const response = await getMemoryTree({ path: dirPath, depth: 1 });
    return response.tree || [];
  }, []);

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
  } = useLazyFileTree(fetchMemoryDirectory);

  const [selected, setSelected] = useState<FileReadResult | null>(null);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [searchActive, setSearchActive] = useState(false);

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

  const runSearch = async () => {
    const text = query.trim();
    if (!text) {
      clearSearch();
      return;
    }
    setError("");
    setSearchActive(true);
    try {
      const data = await searchMemory(text);
      setResults(data.results || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const clearSearch = () => {
    setQuery("");
    setResults([]);
    setSearchActive(false);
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

  const emptyDirLabel = t("暂无条目", "Empty");
  const loadingDirLabel = t("加载中…", "Loading…");

  return (
    <PageShell>
      <div className="mobile-space-switcher">
        <SegmentedControl<"memory" | "workspace">
          ariaLabel={t("切换空间视图", "Switch space view")}
          value="memory"
          onChange={(next) => {
            if (next === "workspace") navigate("/workspace");
          }}
          options={[
            { value: "memory", label: t("记忆", "Memory") },
            { value: "workspace", label: t("文件", "Files") },
          ]}
        />
      </div>

      <PageToolbar
        title={t("记忆", "Memory")}
        subtitle={t("随时间沉淀的日记、人物印象与长期笔记", "Journals, relationships, and notes remembered over time")}
        actions={
          <>
            <SearchField
              placeholder={t("搜索记忆内容…", "Search memory…")}
              value={query}
              onChange={(event) => {
                const next = event.target.value;
                setQuery(next);
                if (!next.trim() && searchActive) {
                  setResults([]);
                  setSearchActive(false);
                }
              }}
              onSubmit={() => void runSearch()}
              onClear={clearSearch}
            />
            <IconButton type="button" onClick={() => void reload()} title={t("刷新记忆", "Refresh")}>
              <RefreshCw size={15} />
            </IconButton>
          </>
        }
      />

      {error ? <div className="error-strip">{error}</div> : null}

      <BrowserLayout
        hasSelection={Boolean(selected)}
        onBack={() => setSelected(null)}
        backLabel={t("返回记忆目录", "Memory")}
        sidebar={
          searchActive ? (
            results.length ? (
              <div className="space-y-2">
                {results.map((item) => (
                  <button
                    key={item.path}
                    type="button"
                    className="search-result"
                    onClick={() => void selectFile(item, { revealInTree: true })}
                  >
                    <strong>{item.path}</strong>
                    {item.snippet ? <span>{item.snippet}</span> : null}
                  </button>
                ))}
              </div>
            ) : (
              <EmptyState title={t("没有找到匹配的记忆", "No matching memories")} />
            )
          ) : loading ? (
            <EmptyState title={t("正在读取记忆…", "Loading...")} />
          ) : !tree.length ? (
            <EmptyState title={t("还没有沉淀的记忆", "No memories yet")}>
              {t("多和智能体聊聊你的日常与偏好，它会自动整理并记住重要内容。", "Chat with your Agent and it will organize key memories automatically.")}
            </EmptyState>
          ) : (
            <div className="space-y-4">
              {timeNodes.length > 0 && (
                <div>
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--muted-foreground)] mb-1.5 px-2">
                    {t("时间线记录", "Timeline")}
                  </div>
                  <FileTree
                    nodes={timeNodes}
                    selectedPath={selected?.path}
                    expandedPaths={expandedPaths}
                    loadingPaths={loadingPaths}
                    emptyDirectoryLabel={emptyDirLabel}
                    loadingDirectoryLabel={loadingDirLabel}
                    onSelect={(node) => void selectFile(node)}
                    onToggleDirectory={(node) => void toggleDirectory(node)}
                  />
                </div>
              )}
              {relNodes.length > 0 && (
                <div>
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--muted-foreground)] mb-1.5 px-2">
                    {t("人物与关系", "Relationships")}
                  </div>
                  <FileTree
                    nodes={relNodes}
                    selectedPath={selected?.path}
                    expandedPaths={expandedPaths}
                    loadingPaths={loadingPaths}
                    emptyDirectoryLabel={emptyDirLabel}
                    loadingDirectoryLabel={loadingDirLabel}
                    onSelect={(node) => void selectFile(node)}
                    onToggleDirectory={(node) => void toggleDirectory(node)}
                  />
                </div>
              )}
              {noteNodes.length > 0 && (
                <div>
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--muted-foreground)] mb-1.5 px-2">
                    {t("长期笔记", "Notes")}
                  </div>
                  <FileTree
                    nodes={noteNodes}
                    selectedPath={selected?.path}
                    expandedPaths={expandedPaths}
                    loadingPaths={loadingPaths}
                    emptyDirectoryLabel={emptyDirLabel}
                    loadingDirectoryLabel={loadingDirLabel}
                    onSelect={(node) => void selectFile(node)}
                    onToggleDirectory={(node) => void toggleDirectory(node)}
                  />
                </div>
              )}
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
            <Markdown content={selected.content} />
          </div>
        ) : (
          <EmptyState title={t("选择左侧条目阅读记忆", "Select a memory to read")} className="h-full">
            {t("你可以在这里查阅智能体对每日对话、重要偏好和长期事项的记录。", "Browse daily reflections, relationship notes, and long-term context.")}
          </EmptyState>
        )}
      </BrowserLayout>
    </PageShell>
  );
}
