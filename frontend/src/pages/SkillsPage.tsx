import {
  CheckCircle2,
  Edit3,
  Eye,
  FileCode2,
  FilePlus2,
  FolderPlus,
  FolderTree,
  LayoutList,
  Pencil,
  Plus,
  Power,
  PowerOff,
  RefreshCw,
  RotateCcw,
  Save,
  Trash2,
  X,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { FileTree } from "../components/FileTree";
import { Markdown } from "../components/Markdown";
import { ConflictEditor, TextEditor } from "../components/TextEditor";
import {
  BrowserLayout,
  Button,
  EmptyState,
  IconButton,
  PageShell,
  PageToolbar,
  SearchField,
  StatusBadge,
} from "../components/ui";
import { useLocale } from "../context/LocaleContext";
import { useNavigation } from "../context/NavigationContext";
import { useToast } from "../context/ToastContext";
import { useUnsavedChanges } from "../context/UnsavedChangesContext";
import {
  ApiError,
  createSkill,
  createSkillEntry,
  deleteSkillEntry,
  deleteSkillPath,
  getSkillsInfo,
  getSkillsTree,
  moveSkillEntry,
  readSkillFile,
  searchSkills,
  updateSkillState,
  writeSkillFile,
} from "../lib/api";
import { classNames, formatBytes, formatTimestamp } from "../lib/format";
import type {
  FileNode,
  FileReadResult,
  SearchResult,
  SkillMetadata,
  SkillValidationIssue,
  SkillsInfo,
} from "../types";

interface NewSkillForm {
  name: string;
  description: string;
  body: string;
}

interface EntryDialogState {
  mode: "file" | "directory" | "move";
  parentPath: string;
  name: string;
  node?: FileNode;
}

const emptyForm: NewSkillForm = { name: "", description: "", body: "" };
type SkillHistoryMode = "push" | "replace" | "none";

function urlSkillPath(): string {
  return new URL(window.location.href).searchParams.get("path") || "";
}

function updateSkillUrl(path: string, mode: SkillHistoryMode) {
  if (mode === "none") return;
  const url = new URL(window.location.href);
  if (path) url.searchParams.set("path", path);
  else url.searchParams.delete("path");
  const target = `${url.pathname}${url.search}${url.hash}`;
  const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  if (target === current) return;
  window.history[mode === "replace" ? "replaceState" : "pushState"](null, "", target);
  window.dispatchEvent(new Event("xagent:locationchange"));
}

function skillForPath(skills: SkillMetadata[], path?: string): SkillMetadata | undefined {
  if (!path) return undefined;
  const root = path.split("/")[0];
  return skills.find((skill) => skill.path === root || skill.name === root);
}

function isSkillMarkdown(path?: string): boolean {
  return path === "SKILL.md" || path?.endsWith("/SKILL.md") === true;
}

function isRootSkillMarkdown(node: FileNode): boolean {
  return node.type === "file" && node.name === "SKILL.md" && node.path.split("/").length === 2;
}

function parentPath(path: string): string {
  const parts = path.split("/");
  parts.pop();
  return parts.join("/");
}

function stripYamlQuotes(value: string): string {
  const text = value.trim();
  if ((text.startsWith('"') && text.startsWith('"')) || (text.startsWith("'") && text.endsWith("'"))) {
    return text.slice(1, -1);
  }
  return text;
}

function parseSkillDocument(content: string): { body: string; fields: Record<string, string> } {
  const match = content.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/);
  if (!match) return { body: content, fields: {} };
  const fields: Record<string, string> = {};
  for (const line of match[1].split(/\r?\n/)) {
    const field = line.match(/^([A-Za-z0-9_-]+):\s*(.*)$/);
    if (field) fields[field[1]] = stripYamlQuotes(field[2]);
  }
  return { body: content.slice(match[0].length), fields };
}

export function SkillsPage() {
  const { t } = useLocale();
  const { navigate } = useNavigation();
  const toast = useToast();
  const { setDirty, confirmDiscard } = useUnsavedChanges();

  const [info, setInfo] = useState<SkillsInfo | null>(null);
  const [tree, setTree] = useState<FileNode[]>([]);
  const [skills, setSkills] = useState<SkillMetadata[]>([]);
  const [selected, setSelected] = useState<FileReadResult | null>(null);
  const [explorerMode, setExplorerMode] = useState<boolean>(() => Boolean(urlSkillPath()));
  const [editorValue, setEditorValue] = useState("");
  const [viewMode, setViewMode] = useState<"preview" | "edit">("preview");
  const [conflict, setConflict] = useState<FileReadResult | null>(null);
  const [validationIssues, setValidationIssues] = useState<SkillValidationIssue[]>([]);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [searchActive, setSearchActive] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [creating, setCreating] = useState(false);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState<NewSkillForm>(emptyForm);
  const [entryDialog, setEntryDialog] = useState<EntryDialogState | null>(null);
  const [entrySaving, setEntrySaving] = useState(false);
  const [deleteEntry, setDeleteEntry] = useState<FileNode | null>(null);
  const [deletingSkill, setDeletingSkill] = useState<SkillMetadata | null>(null);

  const selectedSkill = useMemo(() => skillForPath(skills, selected?.path), [skills, selected]);
  const dirty = Boolean(selected?.text && editorValue !== selected.content);

  useEffect(() => {
    setDirty(dirty);
    return () => setDirty(false);
  }, [dirty, setDirty]);

  const refreshCatalog = async () => {
    const [skillsInfo, skillsTree] = await Promise.all([getSkillsInfo(), getSkillsTree()]);
    setInfo(skillsInfo);
    setTree(skillsTree.tree || []);
    setSkills(skillsTree.skills || skillsInfo.skills || []);
  };

  const guardLocalDiscard = async () => {
    if (!dirty) return true;
    if (!(await confirmDiscard())) return false;
    setDirty(false);
    setEditorValue(selected?.content || "");
    setConflict(null);
    setValidationIssues([]);
    setViewMode("preview");
    return true;
  };

  const clearSelectedFile = () => {
    setSelected(null);
    setEditorValue("");
    setConflict(null);
    setValidationIssues([]);
    setViewMode("preview");
    setCreating(false);
  };

  const openFile = async (
    path: string,
    mode: "preview" | "edit" = "preview",
    historyMode: SkillHistoryMode = "push",
  ) => {
    const file = await readSkillFile(path);
    setSelected(file);
    setExplorerMode(true);
    setEditorValue(file.content);
    setConflict(null);
    setValidationIssues([]);
    setViewMode(file.text ? mode : "preview");
    updateSkillUrl(file.path, historyMode);
    return file;
  };

  const showSkillsOverview = async (historyMode: SkillHistoryMode = "push", confirm = true) => {
    if (confirm && !(await guardLocalDiscard())) return;
    clearSelectedFile();
    setQuery("");
    setResults([]);
    setSearchActive(false);
    updateSkillUrl("", historyMode);
  };

  useEffect(() => {
    let active = true;
    const loadInitialState = async () => {
      setLoading(true);
      setError("");
      try {
        await refreshCatalog();
        const path = urlSkillPath();
        if (path && active) await openFile(path, "preview", "none");
      } catch (err) {
        if (!active) return;
        setError(err instanceof Error ? err.message : String(err));
        clearSelectedFile();
        updateSkillUrl("", "replace");
      } finally {
        if (active) setLoading(false);
      }
    };
    void loadInitialState();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    const handlePopState = () => {
      if (window.location.pathname !== "/skills") return;
      const path = urlSkillPath();
      if (path && path === selected?.path) return;
      setDirty(false);
      setError("");
      if (!path) {
        clearSelectedFile();
        setQuery("");
        setResults([]);
        setSearchActive(false);
        return;
      }
      void openFile(path, "preview", "none").catch((err) => {
        setError(err instanceof Error ? err.message : String(err));
        clearSelectedFile();
        updateSkillUrl("", "replace");
      });
    };
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, [selected?.path, setDirty]);

  const selectFile = async (node: FileNode) => {
    if (!(await guardLocalDiscard())) return;
    setCreating(false);
    setError("");
    try {
      await openFile(node.path);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const refreshPage = async () => {
    if (!(await guardLocalDiscard())) return;
    setError("");
    try {
      await refreshCatalog();
      if (selected) await openFile(selected.path, viewMode, "none");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const runSearch = async () => {
    const text = query.trim();
    if (!text) return;
    setError("");
    setSearchActive(true);
    setExplorerMode(true);
    try {
      const data = await searchSkills(text);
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

  const submitNewSkill = async () => {
    const name = form.name.trim();
    const description = form.description.trim();
    if (!name || !description) {
      setError(t("请填写技能名称与简短说明", "Name and description are required"));
      return;
    }
    setSaving(true);
    setError("");
    try {
      const created = await createSkill({ name, description, body: form.body });
      setForm(emptyForm);
      setCreating(false);
      await refreshCatalog();
      await openFile(created.skill.skill_file);
      toast.success(t(`已创建技能「${created.skill.name}」`, `Created ${created.skill.name}`));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const saveEditor = async () => {
    if (!selected?.text || !dirty || saving) return;
    setSaving(true);
    setError("");
    setValidationIssues([]);
    try {
      const updated = await writeSkillFile({
        path: selected.path,
        content: editorValue,
        expected_revision: conflict?.revision || selected.revision,
        create_parents: false,
      });
      setSelected(updated);
      setEditorValue(updated.content);
      setConflict(null);
      toast.success(t(`已保存 ${updated.path}`, `Saved ${updated.path}`));
      await refreshCatalog();
    } catch (err) {
      if (err instanceof ApiError && err.code === "skill_validation_failed") {
        setValidationIssues(err.detail?.issues || []);
      } else if (err instanceof ApiError && err.code === "revision_conflict" && err.detail?.current) {
        setConflict(err.detail.current);
        setViewMode("edit");
        toast.info(t("磁盘上的文件已变化，请对比两侧版本后保存合并结果。", "File changed on disk. Review both versions."));
      } else {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setSaving(false);
    }
  };

  const discardEditor = () => {
    const base = conflict || selected;
    setSelected(base);
    setEditorValue(base?.content || "");
    setConflict(null);
    setValidationIssues([]);
    setViewMode("preview");
  };

  const toggleSelectedSkill = async (skill: SkillMetadata) => {
    setError("");
    try {
      await updateSkillState(skill.name, !skill.enabled);
      await refreshCatalog();
      toast.success(
        !skill.enabled
          ? t(`已开启技能「${skill.name}」`, `Enabled ${skill.name}`)
          : t(`已停用技能「${skill.name}」`, `Disabled ${skill.name}`),
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const confirmDeleteSkill = async () => {
    if (!deletingSkill) return;
    const target = deletingSkill;
    setDeletingSkill(null);
    setError("");
    try {
      await deleteSkillPath(target.path, true);
      await showSkillsOverview("replace", false);
      await refreshCatalog();
      toast.success(t(`已删除技能「${target.name}」`, `Deleted ${target.name}`));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const beginCreateEntry = async (node: FileNode, mode: "file" | "directory") => {
    if (!(await guardLocalDiscard())) return;
    const target = node.type === "dir" ? node.path : parentPath(node.path);
    setEntryDialog({ mode, parentPath: target, name: "" });
  };

  const beginMoveEntry = async (node: FileNode) => {
    if (!(await guardLocalDiscard())) return;
    setEntryDialog({ mode: "move", node, parentPath: parentPath(node.path), name: node.name });
  };

  const submitEntryDialog = async () => {
    if (!entryDialog) return;
    const name = entryDialog.name.trim();
    const destinationParent = entryDialog.parentPath.trim().replace(/^\/+|\/+$/g, "");
    if (!name || !destinationParent) {
      setError(t("请填写名称与父目录路径", "Name and parent path are required"));
      return;
    }
    setEntrySaving(true);
    setError("");
    try {
      if (entryDialog.mode === "move" && entryDialog.node) {
        let revision = entryDialog.node.revision;
        if (entryDialog.node.type === "file" && !revision) {
          revision = (await readSkillFile(entryDialog.node.path)).revision;
        }
        const moved = await moveSkillEntry({
          path: entryDialog.node.path,
          new_parent_path: destinationParent,
          new_name: name,
          expected_revision: revision,
        });
        const previousPath = entryDialog.node.path;
        const nextPath = moved.entry.path;
        const selectedNextPath =
          selected?.path === previousPath || selected?.path.startsWith(`${previousPath}/`)
            ? `${nextPath}${selected.path.slice(previousPath.length)}`
            : null;
        await refreshCatalog();
        if (selectedNextPath) await openFile(selectedNextPath, "preview", "replace");
        toast.success(t(`已移动至 ${nextPath}`, `Moved to ${nextPath}`));
      } else {
        const created = await createSkillEntry({
          parent_path: destinationParent,
          name,
          kind: entryDialog.mode === "directory" ? "directory" : "file",
        });
        await refreshCatalog();
        if (entryDialog.mode === "file") await openFile(created.entry.path, "edit");
        toast.success(t(`已创建 ${created.entry.path}`, `Created ${created.entry.path}`));
      }
      setEntryDialog(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setEntrySaving(false);
    }
  };

  const beginDeleteEntry = async (node: FileNode) => {
    if (!(await guardLocalDiscard())) return;
    setDeleteEntry(node);
  };

  const submitDeleteEntry = async () => {
    if (!deleteEntry) return;
    setEntrySaving(true);
    setError("");
    try {
      let revision = deleteEntry.revision;
      if (deleteEntry.type === "file" && !revision) revision = (await readSkillFile(deleteEntry.path)).revision;
      await deleteSkillEntry(deleteEntry.path, deleteEntry.type === "dir", revision);
      if (selected?.path === deleteEntry.path || selected?.path.startsWith(`${deleteEntry.path}/`)) {
        clearSelectedFile();
        updateSkillUrl("", "replace");
      }
      toast.success(t(`已删除 ${deleteEntry.path}`, `Deleted ${deleteEntry.path}`));
      setDeleteEntry(null);
      await refreshCatalog();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setEntrySaving(false);
    }
  };

  const renderSkillStateAction = (skill: SkillMetadata) => (
    <Button
      type="button"
      variant={skill.enabled ? "secondary" : "primary"}
      className="skill-toggle-button"
      onClick={() => void toggleSelectedSkill(skill)}
    >
      {skill.enabled ? <PowerOff size={14} /> : <Power size={14} />}
      {skill.enabled ? t("停用", "Disable") : t("启用", "Enable")}
    </Button>
  );

  const renderSkillManagementActions = (skill: SkillMetadata) => (
    <div className="skill-actions">
      {renderSkillStateAction(skill)}
      <Button
        type="button"
        variant="ghost"
        onClick={() => void openFile(skill.skill_file)}
      >
        <FileCode2 size={14} />
        {t("查看详情", "Inspect")}
      </Button>
      <IconButton
        type="button"
        variant="danger"
        onClick={async () => {
          if (!(await guardLocalDiscard())) return;
          setDeletingSkill(skill);
        }}
        title={t(`删除 ${skill.name}`, `Delete ${skill.name}`)}
        aria-label={t(`删除 ${skill.name}`, `Delete ${skill.name}`)}
      >
        <Trash2 size={15} />
      </IconButton>
    </div>
  );

  const renderTreeActions = (node: FileNode) => {
    const skillRoot =
      node.type === "dir" && node.path.split("/").length === 1 && skills.some((skill) => skill.path === node.path);
    const protectedNode = skillRoot || isRootSkillMarkdown(node);
    return (
      <>
        {node.type === "dir" && (skillRoot || node.path.split("/").length > 1) ? (
          <>
            <IconButton
              type="button"
              title={`New file in ${node.path}`}
              aria-label={`New file in ${node.path}`}
              onClick={() => void beginCreateEntry(node, "file")}
            >
              <FilePlus2 size={13} />
            </IconButton>
            <IconButton
              type="button"
              title={`New folder in ${node.path}`}
              aria-label={`New folder in ${node.path}`}
              onClick={() => void beginCreateEntry(node, "directory")}
            >
              <FolderPlus size={13} />
            </IconButton>
          </>
        ) : null}
        {!protectedNode && node.path.split("/").length > 1 ? (
          <>
            <IconButton
              type="button"
              title={`Rename or move ${node.path}`}
              aria-label={`Rename or move ${node.path}`}
              onClick={() => void beginMoveEntry(node)}
            >
              <Pencil size={12} />
            </IconButton>
            <IconButton
              type="button"
              variant="danger"
              title={`Delete ${node.path}`}
              aria-label={`Delete ${node.path}`}
              onClick={() => void beginDeleteEntry(node)}
            >
              <Trash2 size={12} />
            </IconButton>
          </>
        ) : null}
      </>
    );
  };

  const openSkillDirectory = (node: FileNode) => {
    const skill = skills.find((item) => item.path === node.path);
    if (!skill) return false;
    void selectFile({ name: "SKILL.md", path: skill.skill_file, type: "file" });
    return true;
  };

  const renderCreateForm = () => (
    <section className="skill-form-panel max-w-[680px] mx-auto w-full py-6 px-4">
      <div className="content-heading">
        <h3>{t("新建自定义技能", "New Skill")}</h3>
        <IconButton type="button" onClick={() => setCreating(false)} title={t("关闭", "Close")}>
          <X size={16} />
        </IconButton>
      </div>
      <div className="skill-form">
        <label className="form-field">
          <span>{t("技能标识名称 (英文短横线)", "Skill name")}</span>
          <input
            value={form.name}
            placeholder="weather-helper"
            onChange={(event) => setForm((value) => ({ ...value, name: event.target.value }))}
          />
        </label>
        <label className="form-field">
          <span>{t("何时使用这项技能（一句话描述）", "When to use this skill")}</span>
          <input
            value={form.description}
            placeholder={t("例如：当用户询问行程规划或需要整理清单时使用", "Does one focused job. Use when...")}
            onChange={(event) => setForm((value) => ({ ...value, description: event.target.value }))}
          />
        </label>
        <label className="form-field">
          <span>{t("技能执行说明 (Markdown)", "Instructions (Markdown)")}</span>
          <textarea
            value={form.body}
            placeholder="# 技能说明\n\n在这里告诉智能体执行步骤…"
            onChange={(event) => setForm((value) => ({ ...value, body: event.target.value }))}
          />
        </label>
        <div className="toolbar-actions">
          <Button type="button" variant="primary" disabled={saving} onClick={() => void submitNewSkill()}>
            <CheckCircle2 size={15} />
            {saving ? t("创建中…", "Creating...") : t("创建技能", "Create Skill")}
          </Button>
          <Button type="button" variant="ghost" onClick={() => setCreating(false)}>
            {t("取消", "Cancel")}
          </Button>
        </div>
      </div>
    </section>
  );

  const renderOverview = () => (
    <>
      <div className="content-heading">
        <div>
          <h3>{t("已安装的技能包", "Installed Skills")}</h3>
          <span>
            {t(
              `共 ${skills.length} 项技能 · 已启用 ${info?.enabled_count || 0} 项`,
              `${info?.enabled_count || 0} of ${skills.length} enabled`,
            )}
          </span>
        </div>
        <div className="chip-list">
          <StatusBadge tone="good">{t(`${info?.enabled_count || 0} 已启用`, `${info?.enabled_count || 0} enabled`)}</StatusBadge>
          {info?.invalid_count ? (
            <StatusBadge tone="danger">{t(`${info.invalid_count} 需修复`, `${info.invalid_count} invalid`)}</StatusBadge>
          ) : null}
        </div>
      </div>
      {skills.length ? (
        <div className="skill-list">
          {skills.map((skill) => (
            <section key={skill.path} className="skill-summary">
              <div className="min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  <h4>{skill.name}</h4>
                  <StatusBadge tone={skill.enabled ? "good" : "muted"}>
                    {skill.enabled ? t("已启用", "Enabled") : t("已停用", "Disabled")}
                  </StatusBadge>
                  {!skill.valid ? <StatusBadge tone="danger">{t("格式有误", "Invalid")}</StatusBadge> : null}
                </div>
                <p>{skill.description || t("暂无描述", "No description")}</p>
              </div>
              {renderSkillManagementActions(skill)}
            </section>
          ))}
        </div>
      ) : (
        <EmptyState title={loading ? t("正在读取技能…", "Loading...") : t("尚未添加任何扩展技能", "No skills yet")}>
          <p>{t("技能可以让智能体学会特定的工作流程、写作规范或工具组合。", "Skills teach your Agent repeatable workflows and custom instructions.")}</p>
          {!loading ? (
            <div className="mt-3 flex justify-center">
              <Button type="button" variant="primary" onClick={() => setCreating(true)}>
                <Plus size={15} />
                {t("创建第一个技能", "New Skill")}
              </Button>
            </div>
          ) : null}
        </EmptyState>
      )}
    </>
  );

  const renderSkillDocument = (file: FileReadResult) => {
    const document = parseSkillDocument(file.content);
    const description = document.fields.description || selectedSkill?.description || "";
    const title = document.fields.name || selectedSkill?.name || file.name || file.path;
    const body = document.body.trim();
    const allowedTools = selectedSkill?.allowed_tools || document.fields["allowed-tools"];
    return (
      <article className="skill-document">
        <header className="skill-hero">
          <div className="skill-hero-main">
            <span className="skill-kicker">{t("技能说明", "Agent Skill")}</span>
            <h3>{title}</h3>
            {description ? <p>{description}</p> : null}
          </div>
          {selectedSkill ? (
            <div className="skill-hero-status">
              <span className={`status-dot-chip ${selectedSkill.enabled ? "is-enabled" : "is-disabled"}`}>
                {selectedSkill.enabled ? t("已启用", "Enabled") : t("已停用", "Disabled")}
              </span>
            </div>
          ) : null}
        </header>
        <dl className="skill-detail-grid">
          <div>
            <dt>{t("文件", "File")}</dt>
            <dd>{file.path}</dd>
          </div>
          <div>
            <dt>{t("大小", "Size")}</dt>
            <dd>{formatBytes(new Blob([file.content]).size)}</dd>
          </div>
          <div>
            <dt>{t("更新时间", "Updated")}</dt>
            <dd>{formatTimestamp(file.modified)}</dd>
          </div>
          {allowedTools ? (
            <div>
              <dt>{t("可用工具", "Allowed Tools")}</dt>
              <dd>{allowedTools}</dd>
            </div>
          ) : null}
        </dl>
        {selectedSkill?.errors?.length ? (
          <div className="skill-issues">
            {selectedSkill.errors.map((issue) => (
              <div key={`${issue.path}-${issue.code}-${issue.message}`}>
                <strong>{issue.code}</strong>
                <span>{issue.message}</span>
              </div>
            ))}
          </div>
        ) : null}
        {body ? (
          <section className="skill-body-panel">
            <Markdown content={body} className="skill-markdown" />
          </section>
        ) : (
          <EmptyState title={t("此技能暂无正文说明", "No instructions in this skill")} />
        )}
      </article>
    );
  };

  const renderPreview = (file: FileReadResult) =>
    file.text && isSkillMarkdown(file.path) ? (
      renderSkillDocument(file)
    ) : file.text && file.path.endsWith(".md") ? (
      <Markdown content={file.content} />
    ) : file.text ? (
      <pre className="file-pre">{file.content}</pre>
    ) : (
      <EmptyState title={t("二进制文件暂不支持预览", "Binary file preview is unavailable")} />
    );

  const renderSelected = () => {
    if (!selected) return renderOverview();
    const previewFile = { ...selected, content: editorValue };
    const isSkillHome = Boolean(selectedSkill && selected.path === selectedSkill.skill_file);
    const pathParts = selected.path.split("/");
    const openSkillHome = () => {
      if (!selectedSkill || isSkillHome) return;
      void selectFile({
        name: "SKILL.md",
        path: selectedSkill.skill_file,
        type: "file",
      });
    };
    return (
      <>
        <nav className="skill-breadcrumb" aria-label="Skill file location">
          <button type="button" onClick={() => void showSkillsOverview()}>
            {t("全部技能", "All skills")}
          </button>
          <span>
            <b>/</b>
          </span>
          <button type="button" disabled={isSkillHome || !selectedSkill} onClick={openSkillHome}>
            {selectedSkill?.name || pathParts[0]}
          </button>
          {pathParts.slice(1).map((part, index) => (
            <span key={`${part}-${index}`}>
              <b>/</b>
              {part}
            </span>
          ))}
        </nav>
        <div className="content-heading">
          <div>
            <h3>
              {selected.name || selected.path}
              {dirty ? " •" : ""}
            </h3>
            <span>
              {formatBytes(selected.size)} {formatTimestamp(selected.modified)}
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
                  {t("编辑源码", "Edit")}
                </Button>
                {dirty ? (
                  <>
                    <Button type="button" variant="primary" disabled={saving} onClick={() => void saveEditor()}>
                      <Save size={14} />
                      {conflict ? t("保存合并", "Save merged") : saving ? t("保存中…", "Saving...") : t("保存", "Save")}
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
            ) : null}
            {isSkillHome && selectedSkill ? renderSkillStateAction(selectedSkill) : null}
          </div>
        </div>
        {validationIssues.length ? (
          <div className="skill-issues">
            {validationIssues.map((issue, index) => (
              <div key={`${issue.code}-${index}`}>
                <strong>
                  {issue.code}
                  {issue.line ? ` (${issue.line}:${issue.column || 1})` : ""}
                </strong>
                <span>{issue.message}</span>
              </div>
            ))}
          </div>
        ) : null}
        {conflict ? (
          <>
            <div className="warning-strip">
              {t("左侧为磁盘当前版本，请在右侧合并后保存。", "Left is on disk. Edit the right draft and save.")}
            </div>
            <ConflictEditor
              current={conflict.content}
              value={editorValue}
              path={selected.path}
              onChange={setEditorValue}
              onSave={() => void saveEditor()}
            />
          </>
        ) : viewMode === "edit" && selected.text ? (
          <TextEditor value={editorValue} path={selected.path} onChange={setEditorValue} onSave={() => void saveEditor()} />
        ) : (
          renderPreview(previewFile)
        )}
      </>
    );
  };

  return (
    <PageShell>
      <PageToolbar
        title={t("技能扩展包", "Skills")}
        subtitle={t("为智能体开关自定义技能与工作流说明。", "Enable or customize reusable agent skills.")}
        backLabel={t("返回设置", "Settings")}
        onBack={() => navigate("/agent")}
        actions={
          <>
            <Button
              type="button"
              variant="primary"
              onClick={async () => {
                if (!(await guardLocalDiscard())) return;
                clearSelectedFile();
                updateSkillUrl("", "push");
                setCreating(true);
              }}
            >
              <Plus size={15} />
              {t("新建技能", "New Skill")}
            </Button>
            <SearchField
              placeholder={t("搜索技能内容…", "Search skills…")}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              onSubmit={() => void runSearch()}
              onClear={clearSearch}
            />
            <Button
              type="button"
              variant={explorerMode ? "secondary" : "ghost"}
              onClick={() => setExplorerMode((v) => !v)}
              title={t("切换文件树视图", "Toggle file explorer")}
            >
              <FolderTree size={14} />
              {t("文件树", "Files")}
            </Button>
            <IconButton type="button" onClick={() => void refreshPage()} title={t("刷新", "Refresh")}>
              <RefreshCw size={15} />
            </IconButton>
          </>
        }
      />
      {error ? <div className="error-strip">{error}</div> : null}

      {creating ? (
        <div className="flex-1 overflow-y-auto">{renderCreateForm()}</div>
      ) : !explorerMode && !selected && !searchActive ? (
        <div className="flex-1 overflow-y-auto">
          <div className="max-w-[820px] mx-auto w-full py-5 px-4 flex flex-col gap-4">{renderOverview()}</div>
        </div>
      ) : (
        <BrowserLayout
          hasSelection={Boolean(selected)}
          onBack={() => void showSkillsOverview()}
          backLabel={t("返回技能列表", "Skills")}
          sidebar={
            <>
              <button
                type="button"
                className={classNames("skills-overview-link", !selected && !creating && "selected")}
                onClick={() => void showSkillsOverview()}
              >
                <LayoutList size={15} />
                <span>{t("技能总览", "Skills Overview")}</span>
                <b>{skills.length}</b>
              </button>
              {searchActive ? (
                results.length ? (
                  <div className="space-y-2">
                    {results.map((item) => (
                      <button key={item.path} type="button" className="search-result" onClick={() => void selectFile(item)}>
                        <strong>{item.path}</strong>
                        {item.snippet ? <span>{item.snippet}</span> : null}
                      </button>
                    ))}
                  </div>
                ) : (
                  <EmptyState title={t("没有匹配的文件", "No matching files")} />
                )
              ) : loading ? (
                <EmptyState title={t("读取中…", "Loading...")} />
              ) : (
                <FileTree
                  nodes={tree}
                  selectedPath={selected?.path}
                  onSelect={selectFile}
                  onDirectoryOpen={openSkillDirectory}
                  renderActions={renderTreeActions}
                />
              )}
            </>
          }
        >
          {renderSelected()}
        </BrowserLayout>
      )}

      <ConfirmDialog
        open={Boolean(deletingSkill)}
        title={t(`确定删除技能「${deletingSkill?.name || ""}」？`, `Delete skill "${deletingSkill?.name || ""}"?`)}
        description={t("删除后将移除该技能文件夹及其全部指令说明文件。", "This permanently removes the skill package and its files.")}
        confirmLabel={t("确认删除", "Delete skill")}
        cancelLabel={t("取消", "Cancel")}
        onCancel={() => setDeletingSkill(null)}
        onConfirm={() => void confirmDeleteSkill()}
      />

      <ConfirmDialog
        open={Boolean(entryDialog)}
        title={
          entryDialog?.mode === "move"
            ? t("重命名或移动条目", "Rename or move entry")
            : t(entryDialog?.mode === "directory" ? "新建文件夹" : "新建文件", `New ${entryDialog?.mode || "entry"}`)
        }
        description={
          entryDialog?.mode === "move"
            ? t("目标路径需保持在同一个技能目录内。", "Destination must remain inside the same Skill package.")
            : t("在当前技能包内新增文件或子目录。", "Create the entry inside an existing Skill package.")
        }
        confirmLabel={
          entrySaving
            ? t("处理中…", "Saving...")
            : entryDialog?.mode === "move"
              ? t("确认移动", "Move")
              : t("确认创建", "Create")
        }
        cancelLabel={t("取消", "Cancel")}
        confirmVariant="primary"
        confirmDisabled={entrySaving || !entryDialog?.name.trim() || !entryDialog?.parentPath.trim()}
        onCancel={() => {
          if (!entrySaving) setEntryDialog(null);
        }}
        onConfirm={() => void submitEntryDialog()}
      >
        {entryDialog ? (
          <>
            <label className="form-field">
              <span>{t("名称", "Name")}</span>
              <input
                value={entryDialog.name}
                autoFocus
                onChange={(event) => setEntryDialog({ ...entryDialog, name: event.target.value })}
              />
            </label>
            <label className="form-field">
              <span>{t("所在目录", "Parent path")}</span>
              <input
                value={entryDialog.parentPath}
                onChange={(event) => setEntryDialog({ ...entryDialog, parentPath: event.target.value })}
              />
            </label>
          </>
        ) : null}
      </ConfirmDialog>

      <ConfirmDialog
        open={Boolean(deleteEntry)}
        title={t(`删除「${deleteEntry?.name || ""}」？`, `Delete ${deleteEntry?.name || "entry"}?`)}
        description={
          <>
            <p>
              {t(
                deleteEntry?.type === "dir" ? "将永久删除该文件夹及其包含的全部内容。" : "将永久删除选中的文件。",
                `This permanently deletes the selected ${deleteEntry?.type === "dir" ? "directory and all of its contents" : "file"}.`,
              )}
            </p>
            <code className="confirm-path">{deleteEntry?.path}</code>
          </>
        }
        confirmLabel={entrySaving ? t("删除中…", "Deleting...") : t("确认删除", "Delete")}
        cancelLabel={t("取消", "Cancel")}
        confirmDisabled={entrySaving}
        onCancel={() => {
          if (!entrySaving) setDeleteEntry(null);
        }}
        onConfirm={() => void submitDeleteEntry()}
      />
    </PageShell>
  );
}
