import { Download, Edit3, Eye, RefreshCw, RotateCcw, Save, Trash2, Upload } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { FileTree } from "../components/FileTree";
import { Markdown } from "../components/Markdown";
import { TextEditor } from "../components/TextEditor";
import {
  BrowserLayout,
  Button,
  EmptyState,
  IconButton,
  ImageLightbox,
  PageShell,
  PageToolbar,
  SearchField,
  SegmentedControl,
} from "../components/ui";
import { useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { useToast } from "../context/ToastContext";
import { useUnsavedChanges } from "../context/UnsavedChangesContext";
import {
  deleteWorkspaceFile,
  getWorkspaceTree,
  readWorkspaceFile,
  searchWorkspace,
  uploadWorkspaceFile,
  workspaceBlobUrl,
  writeWorkspaceFile,
} from "../lib/api";
import { formatBytes, formatTimestamp } from "../lib/format";
import { ancestorDirectoryPaths } from "../lib/lazyTree";
import { useLazyFileTree } from "../lib/useLazyFileTree";
import type { FileNode, FileReadResult, SearchResult } from "../types";

export function WorkspacePage() {
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const toast = useToast();
  const { setDirty, confirmDiscard } = useUnsavedChanges();
  const uploadInputRef = useRef<HTMLInputElement>(null);

  const fetchWorkspaceDirectory = useCallback(async (dirPath: string) => {
    const response = await getWorkspaceTree({ path: dirPath, depth: 1 });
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
  } = useLazyFileTree(fetchWorkspaceDirectory);

  const [selected, setSelected] = useState<FileReadResult | null>(null);
  const [editorValue, setEditorValue] = useState("");
  const [viewMode, setViewMode] = useState<"preview" | "edit">("preview");
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [searchActive, setSearchActive] = useState(false);
  const [saving, setSaving] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<FileNode | null>(null);
  const [lightboxSrc, setLightboxSrc] = useState<string | null>(null);

  const dirty = Boolean(selected?.text && editorValue !== selected.content);

  useEffect(() => {
    setDirty(dirty);
    return () => setDirty(false);
  }, [dirty, setDirty]);

  const guardLocalDiscard = async () => {
    if (!dirty) return true;
    if (!(await confirmDiscard())) return false;
    setDirty(false);
    setEditorValue(selected?.content || "");
    setViewMode("preview");
    return true;
  };

  const selectFile = async (node: FileNode, options?: { revealInTree?: boolean }) => {
    if (node.type === "dir") return;
    if (!(await guardLocalDiscard())) return;
    setError("");
    try {
      const file = await readWorkspaceFile(node.path);
      setSelected(file);
      setEditorValue(file.content || "");
      setViewMode("preview");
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
      const data = await searchWorkspace(text);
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

  const saveEditor = async () => {
    if (!selected?.text || !dirty || saving) return;
    setSaving(true);
    setError("");
    try {
      await writeWorkspaceFile(selected.path, editorValue);
      const file = await readWorkspaceFile(selected.path);
      setSelected(file);
      setEditorValue(file.content || "");
      toast.success(t(`已保存 ${file.path}`, `Saved ${file.path}`));
      await reload({ silent: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const discardEditor = () => {
    if (!selected) return;
    setEditorValue(selected.content || "");
    setViewMode("preview");
  };

  const uploadTargetDir = useMemo(() => {
    if (!selected?.path) return "";
    if (selected.type === "dir") return `${selected.path}/`;
    const parts = selected.path.split("/");
    if (parts.length <= 1) return "";
    return `${parts.slice(0, -1).join("/")}/`;
  }, [selected]);

  const handleUpload = async (fileList: FileList | null) => {
    const file = fileList?.[0];
    if (!file) return;
    if (!(await guardLocalDiscard())) return;
    setUploading(true);
    setError("");
    try {
      const uploaded = await uploadWorkspaceFile(file, uploadTargetDir || undefined);
      toast.success(t(`已上传 ${uploaded.path}`, `Uploaded ${uploaded.path}`));
      await reload({
        ensureExpanded: ancestorDirectoryPaths(uploaded.path),
        silent: true,
      });
      if (uploaded.type === "file") {
        await selectFile(uploaded);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setUploading(false);
      if (uploadInputRef.current) uploadInputRef.current.value = "";
    }
  };

  const confirmDelete = async () => {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    setError("");
    try {
      const targetPath = deleteTarget.path;
      const recursive = deleteTarget.type === "dir";
      await deleteWorkspaceFile(targetPath, recursive);
      if (selected && (selected.path === targetPath || selected.path.startsWith(`${targetPath}/`))) {
        setSelected(null);
        setEditorValue("");
        setDirty(false);
      }
      toast.success(t(`已删除 ${targetPath}`, `Deleted ${targetPath}`));
      setDeleteTarget(null);
      await reload({ pruneDeleted: targetPath, silent: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setDeleting(false);
    }
  };

  const renderTreeActions = (node: FileNode) => (
    <IconButton
      type="button"
      variant="danger"
      title={t(`删除 ${node.path}`, `Delete ${node.path}`)}
      aria-label={t(`删除 ${node.path}`, `Delete ${node.path}`)}
      onClick={(event) => {
        event.stopPropagation();
        void guardLocalDiscard().then((ok) => {
          if (ok) setDeleteTarget(node);
        });
      }}
    >
      <Trash2 size={12} />
    </IconButton>
  );

  const isImage = selected?.mime_type?.startsWith("image/");

  return (
    <PageShell>
      <div className="mobile-space-switcher">
        <SegmentedControl<"memory" | "workspace">
          ariaLabel={t("切换空间视图", "Switch space view")}
          value="workspace"
          onChange={(next) => {
            if (next === "memory") navigate("/memory");
          }}
          options={[
            { value: "memory", label: t("记忆", "Memory") },
            { value: "workspace", label: t("文件", "Files") },
          ]}
        />
      </div>

      <PageToolbar
        title={t("文件", "Files")}
        subtitle={t("与智能体共享或生成的文档与图片", "Documents, code, and images shared with your Agent")}
        actions={
          <>
            <input
              ref={uploadInputRef}
              type="file"
              className="hidden"
              onChange={(event) => void handleUpload(event.target.files)}
            />
            <Button type="button" variant="primary" disabled={uploading} onClick={() => uploadInputRef.current?.click()}>
              <Upload size={15} />
              {uploading ? t("上传中…", "Uploading...") : t("上传文件", "Upload")}
            </Button>
            <SearchField
              placeholder={t("搜索文件…", "Search files…")}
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
            <IconButton type="button" onClick={() => void reload()} title={t("刷新", "Refresh")}>
              <RefreshCw size={15} />
            </IconButton>
          </>
        }
      />

      {error ? <div className="error-strip">{error}</div> : null}

      <BrowserLayout
        hasSelection={Boolean(selected)}
        onBack={() => {
          void guardLocalDiscard().then((ok) => {
            if (ok) setSelected(null);
          });
        }}
        backLabel={t("返回文件列表", "Files")}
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
              <EmptyState title={t("没有找到匹配的文件", "No matching files")} />
            )
          ) : loading ? (
            <EmptyState title={t("正在读取文件…", "Loading...")} />
          ) : !tree.length ? (
            <EmptyState title={t("工作区还没有文件", "No files yet")}>
              {t("你可以上传资料给智能体阅读，或让智能体在对话中为你生成文档与图片。", "Upload files here or ask your Agent to generate documents and images.")}
            </EmptyState>
          ) : (
            <FileTree
              nodes={tree}
              selectedPath={selected?.path}
              expandedPaths={expandedPaths}
              loadingPaths={loadingPaths}
              emptyDirectoryLabel={t("空文件夹", "Empty folder")}
              loadingDirectoryLabel={t("加载中…", "Loading…")}
              onSelect={(node) => void selectFile(node)}
              onToggleDirectory={(node) => void toggleDirectory(node)}
              renderActions={renderTreeActions}
            />
          )
        }
      >
        {selected ? (
          <>
            <div className="content-heading">
              <div>
                <h3>
                  {selected.name || selected.path}
                  {dirty ? " •" : ""}
                </h3>
                <span>
                  {formatBytes(selected.size)} · {formatTimestamp(selected.modified)}
                </span>
              </div>
              <div className="toolbar-actions">
                {selected.text ? (
                  <>
                    <Button
                      type="button"
                      variant={viewMode === "preview" ? "primary" : "ghost"}
                      onClick={() => setViewMode("preview")}
                    >
                      <Eye size={14} />
                      {t("预览", "Preview")}
                    </Button>
                    <Button
                      type="button"
                      variant={viewMode === "edit" ? "primary" : "ghost"}
                      onClick={() => setViewMode("edit")}
                    >
                      <Edit3 size={14} />
                      {t("编辑", "Edit")}
                    </Button>
                    {dirty ? (
                      <>
                        <Button type="button" variant="primary" disabled={saving} onClick={() => void saveEditor()}>
                          <Save size={14} />
                          {saving ? t("保存中…", "Saving...") : t("保存", "Save")}
                        </Button>
                        <IconButton
                          type="button"
                          disabled={saving}
                          onClick={discardEditor}
                          title={t("放弃修改", "Discard changes")}
                        >
                          <RotateCcw size={15} />
                        </IconButton>
                      </>
                    ) : null}
                  </>
                ) : (
                  <Button
                    type="button"
                    variant="secondary"
                    onClick={() => window.open(workspaceBlobUrl(selected.path), "_blank", "noopener,noreferrer")}
                  >
                    <Download size={14} />
                    {t("下载", "Download")}
                  </Button>
                )}
                <IconButton
                  type="button"
                  variant="danger"
                  title={t(`删除 ${selected.path}`, `Delete ${selected.path}`)}
                  onClick={() => {
                    void guardLocalDiscard().then((ok) => {
                      if (ok) setDeleteTarget(selected);
                    });
                  }}
                >
                  <Trash2 size={15} />
                </IconButton>
              </div>
            </div>

            {viewMode === "edit" && selected.text ? (
              <TextEditor
                value={editorValue}
                path={selected.path}
                onChange={setEditorValue}
                onSave={() => void saveEditor()}
              />
            ) : selected.text ? (
              selected.path.endsWith(".md") ? (
                <div className="max-w-[780px]">
                  <Markdown content={selected.content} />
                </div>
              ) : (
                <pre className="file-pre">{selected.content}</pre>
              )
            ) : isImage ? (
              <button
                type="button"
                className="cursor-zoom-in text-left"
                onClick={() => setLightboxSrc(workspaceBlobUrl(selected.path))}
              >
                <img
                  className="workspace-preview-image"
                  src={workspaceBlobUrl(selected.path)}
                  alt={selected.name}
                />
              </button>
            ) : (
              <EmptyState title={t("此文件格式暂不支持直接预览", "Preview unavailable")}>
                {t("点击右上角「下载」即可保存到本地查看。", "Click Download above to open locally.")}
              </EmptyState>
            )}
          </>
        ) : (
          <EmptyState title={t("选择左侧文件预览或编辑", "Select a file to preview")} className="h-full">
            {t("支持 Markdown 富文本阅读、代码在线编辑与图片点击放大。", "Read Markdown, edit text files, or inspect generated images.")}
          </EmptyState>
        )}
      </BrowserLayout>

      <ImageLightbox src={lightboxSrc} alt={selected?.name} onClose={() => setLightboxSrc(null)} />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={t(`确定删除「${deleteTarget?.name || ""}」？`, `Delete ${deleteTarget?.name || "entry"}?`)}
        description={
          <>
            <p>
              {t(
                deleteTarget?.type === "dir" ? "将永久删除该文件夹及其包含的全部内容。" : "将永久删除选中的文件。",
                `This permanently deletes the selected ${deleteTarget?.type === "dir" ? "directory and all of its contents" : "file"}.`,
              )}
            </p>
            <code className="confirm-path">{deleteTarget?.path}</code>
          </>
        }
        confirmLabel={deleting ? t("删除中…", "Deleting...") : t("确认删除", "Delete")}
        cancelLabel={t("取消", "Cancel")}
        confirmDisabled={deleting}
        onCancel={() => {
          if (!deleting) setDeleteTarget(null);
        }}
        onConfirm={() => void confirmDelete()}
      />
    </PageShell>
  );
}
