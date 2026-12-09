import { RefreshCw } from "lucide-react";
import { useRef, useState, type ReactNode } from "react";
import { useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { searchMemory, searchWorkspace } from "../lib/api";
import type { SearchResult } from "../types";
import { FileSearchResults } from "./FileTree";
import { BrowserLayout, IconButton, PageToolbar, SearchField, SegmentedControl } from "./ui";

export function FileBrowser({ space, subtitle, actions, error, setError, onRefresh, hasSelection,
  onBack, onSelectResult, sidebar, children }: {
  space: "memory" | "workspace";
  subtitle: string;
  actions?: ReactNode;
  error: string;
  setError: (message: string) => void;
  onRefresh: () => void;
  hasSelection: boolean;
  onBack: () => void;
  onSelectResult: (item: SearchResult) => void;
  sidebar: ReactNode;
  children: ReactNode;
}) {
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult[] | null>(null);
  const request = useRef(0);
  const memory = space === "memory";
  const title = memory ? t("记忆", "Memory") : t("文件", "Files");

  function changeQuery(value: string) {
    setQuery(value);
    if (!value.trim()) {
      request.current++;
      setResults(null);
    }
  }

  async function search() {
    const text = query.trim();
    if (!text) return changeQuery("");
    const id = ++request.current;
    setError("");
    setResults(previous => previous ?? []);
    try {
      const data = await (memory ? searchMemory(text) : searchWorkspace(text));
      if (request.current === id) setResults(data.results || []);
    } catch (err) {
      if (request.current === id) setError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <>
      <div className="mobile-space-switcher">
        <SegmentedControl
          ariaLabel={t("切换空间视图", "Switch space view")}
          value={space}
          onChange={next => { if (next !== space) navigate(`/${next}`); }}
          options={[
            { value: "memory", label: t("记忆", "Memory") },
            { value: "workspace", label: t("文件", "Files") },
          ]}
        />
      </div>
      <PageToolbar title={title} subtitle={subtitle} actions={
        <>
          {actions}
          <SearchField
            placeholder={memory ? t("搜索记忆内容…", "Search memory…") : t("搜索文件…", "Search files…")}
            value={query} onChange={event => changeQuery(event.target.value)}
            onSubmit={() => void search()} onClear={() => changeQuery("")}
          />
          <IconButton type="button" onClick={onRefresh} title={memory ? t("刷新记忆", "Refresh") : t("刷新", "Refresh")}>
            <RefreshCw size={15} />
          </IconButton>
        </>
      } />
      {error ? <div className="error-strip">{error}</div> : null}
      <BrowserLayout
        hasSelection={hasSelection} onBack={onBack}
        backLabel={memory ? t("返回记忆目录", "Memory") : t("返回文件列表", "Files")}
        sidebar={results === null ? sidebar : (
          <FileSearchResults results={results} onSelect={onSelectResult}
            emptyTitle={memory ? t("没有找到匹配的记忆", "No matching memories") : t("没有找到匹配的文件", "No matching files")} />
        )}
      >
        {children}
      </BrowserLayout>
    </>
  );
}
