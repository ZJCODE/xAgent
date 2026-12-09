import {
  CalendarClock,
  Copy,
  Eye,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { TaskEditorModal, type TaskEditorSave } from "../components/TaskEditorModal";
import { Button, EmptyState, IconButton, PageShell, PageToolbar, SearchField, StatusBadge } from "../components/ui";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import {
  createTask,
  deleteTask,
  duplicateTask,
  getTaskRun,
  getTaskRuns,
  getTasks,
  pauseTask,
  resumeTask,
  taskRunAction,
  updateTask,
} from "../lib/api";
import type { ScheduledTaskItem, TaskRun, TaskScope, TasksResponse } from "../types";

const PAGE_SIZE = 50;
type PageScope = Exclude<TaskScope, "current">;
type EditorMode = "create" | "edit" | "duplicate" | null;

function formatRunAt(value?: string | null): string {
  if (!value) return "";
  const date = new Date(value.replace(" ", "T"));
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

function taskTarget(task: ScheduledTaskItem): string {
  const target = task.target || {};
  const userId = String(task.user_id || target.user_id || "");
  const chatId = String(target.chat_id || "");
  return [...new Set([String(task.channel || ""), chatId, userId].filter(Boolean))].join(" · ") || "web";
}

function taskContent(task: ScheduledTaskItem): string {
  return String(task.content || "").trim();
}

function taskDisplayTitle(task: ScheduledTaskItem, fallback = "Scheduled task"): string {
  const title = String(task.title || "").trim();
  if (title) return title;
  const content = taskContent(task);
  return content ? (content.length > 48 ? `${content.slice(0, 48)}…` : content) : fallback;
}

function taskStatusTone(status: string): "good" | "muted" | "danger" | "info" {
  if (status === "running") return "info";
  if (status === "paused" || status === "completed") return "muted";
  if (status === "failed" || status === "needs_review") return "danger";
  return "good";
}

function formatSeconds(value: unknown): string {
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds <= 0) return "";
  if (seconds % 3600 === 0) return `${seconds / 3600}h`;
  if (seconds % 60 === 0) return `${seconds / 60}m`;
  return `${seconds}s`;
}

function formatMonthlyOrdinal(nth: number): string {
  if (nth === -1) return "last";
  if (nth === 1) return "1st";
  if (nth === 2) return "2nd";
  if (nth === 3) return "3rd";
  return `${nth}th`;
}

function taskRecurrenceChips(task: ScheduledTaskItem): string[] {
  const chips: string[] = [];
  for (const rule of Array.isArray(task.recurrence) ? task.recurrence : []) {
    const kind = String(rule?.kind || "").trim();
    if (!kind) continue;
    chips.push(kind);
    if (kind === "interval") {
      const every = formatSeconds(rule?.every_seconds);
      if (every) chips.push(`every ${every}`);
      const endAt = formatRunAt(String(rule?.end_at || ""));
      if (endAt) chips.push(`until ${endAt}`);
    } else if (kind === "monthly") {
      if (rule?.day != null) {
        chips.push(Number(rule.day) === -1 ? "last day" : `day ${rule.day}`);
      } else if (rule?.weekday && rule?.nth != null) {
        chips.push(`${formatMonthlyOrdinal(Number(rule.nth))} ${rule.weekday}`);
      }
      if (rule?.time) chips.push(String(rule.time));
    } else {
      const weekdays = Array.isArray(rule?.weekdays) ? rule.weekdays.join(", ") : "";
      if (weekdays) chips.push(weekdays);
      if (rule?.time) chips.push(String(rule.time));
    }
  }
  return chips;
}

export function TasksPage() {
  const { t } = useLocale();
  const toast = useToast();
  const [scope, setScope] = useState<PageScope>("scheduled");
  const [data, setData] = useState<TasksResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [editorMode, setEditorMode] = useState<EditorMode>(null);
  const [editingTask, setEditingTask] = useState<ScheduledTaskItem | null>(null);
  const [selectedTask, setSelectedTask] = useState<ScheduledTaskItem | null>(null);
  const [deletingTask, setDeletingTask] = useState<ScheduledTaskItem | null>(null);
  const [saving, setSaving] = useState(false);

  const tasks = useMemo(() => data?.tasks || [], [data]);

  const load = useCallback(
    async (append = false) => {
      if (!append) setLoading(true);
      setError("");
      try {
        const offset = append ? tasks.length : 0;
        const response = await getTasks(scope, appliedQuery, PAGE_SIZE, offset);
        setData((current) =>
          append && current
            ? { ...response, tasks: [...current.tasks, ...response.tasks], offset: 0 }
            : response,
        );
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (!append) setLoading(false);
      }
    },
    [appliedQuery, scope, tasks.length],
  );

  useEffect(() => {
    void load(false);
  }, [scope, appliedQuery]);

  useEffect(() => {
    if (scope === "archive") return;
    const timer = window.setInterval(() => {
      void getTasks(scope, appliedQuery, PAGE_SIZE, 0)
        .then((response) => {
          setData(response);
          setError("");
        })
        .catch(() => {});
    }, 20000);
    return () => window.clearInterval(timer);
  }, [appliedQuery, scope]);

  const openEditor = (mode: Exclude<EditorMode, null>, task: ScheduledTaskItem | null = null) => {
    setError("");
    setEditorMode(mode);
    setEditingTask(task);
  };

  const closeEditor = () => {
    setEditorMode(null);
    setEditingTask(null);
  };

  const saveEditor = async (payload: TaskEditorSave) => {
    setSaving(true);
    setError("");
    try {
      if (payload.mode === "create") await createTask(payload.input);
      else if (payload.mode === "duplicate") await duplicateTask(payload.taskId, payload.input);
      else await updateTask(payload.taskId, payload.patch);
      closeEditor();
      toast.success(
        payload.mode === "edit"
          ? t("提醒任务已更新", "Task updated")
          : t("提醒任务已创建", "Task created"),
      );
      setScope("scheduled");
      setAppliedQuery("");
      setQuery("");
      if (scope === "scheduled") await load(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const togglePause = async (task: ScheduledTaskItem) => {
    setError("");
    try {
      if (task.status === "paused") {
        await resumeTask(task.task_id);
        toast.success(t("已恢复提醒", "Task resumed"));
      } else {
        await pauseTask(task.task_id);
        toast.info(t("已暂停提醒", "Task paused"));
      }
      await load(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const confirmRemoveTask = async () => {
    if (!deletingTask) return;
    const target = deletingTask;
    setDeletingTask(null);
    setError("");
    try {
      await deleteTask(target.task_id);
      setSelectedTask(null);
      toast.success(t("已删除提醒任务", "Task deleted"));
      await load(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const statusLabel = (task: ScheduledTaskItem) => {
    if (task.state === "running") return t("执行中", "Running");
    if (task.status === "needs_review") return t("需确认", "Needs checking");
    if (task.status === "paused") return t("已暂停", "Paused");
    if (task.status === "completed") return t("已完成", "Completed");
    if (task.status === "failed") return t("失败", "Failed");
    return t("计划中", "Scheduled");
  };

  const lifecycleTime = (task: ScheduledTaskItem): string => {
    if (task.state === "running") return t("正在执行", "Running now");
    if (task.blocked_on_review) return t("等待人工确认后再执行下一次", "Waiting for review");
    if (task.next_retry_at) return `${t("重试于", "Retry")} ${formatRunAt(task.next_retry_at)}`;
    if (task.status === "completed") return formatRunAt(task.completed_at || task.last_run_at);
    if (task.status === "failed" || task.status === "needs_review") {
      return formatRunAt(task.failed_at || task.last_run_at || task.updated_at);
    }
    return formatRunAt(task.next_run_at);
  };

  const renderActions = (task: ScheduledTaskItem) => {
    if (task.state === "running") {
      return (
        <div className="task-row-actions">
          <Button className="task-action-button" onClick={() => setSelectedTask(task)}>
            <Eye size={15} />
            {t("查看", "View")}
          </Button>
        </div>
      );
    }
    if (task.status === "completed") {
      return (
        <div className="task-row-actions">
          <Button className="task-action-button" onClick={() => setSelectedTask(task)}>
            <Eye size={15} />
            {t("详情", "View")}
          </Button>
          <Button className="task-action-button" onClick={() => openEditor("duplicate", task)}>
            <Copy size={15} />
            {t("再建一次", "Duplicate")}
          </Button>
          <IconButton variant="danger" onClick={() => setDeletingTask(task)} title={t("永久删除", "Delete")}>
            <Trash2 size={15} />
          </IconButton>
        </div>
      );
    }
    if (task.status === "failed" || task.status === "needs_review") {
      return (
        <div className="task-row-actions">
          <Button className="task-action-button" onClick={() => setSelectedTask(task)}>
            <Eye size={15} />
            {t("查看原因", "Inspect")}
          </Button>
          <IconButton variant="danger" onClick={() => setDeletingTask(task)} title={t("删除任务", "Delete")}>
            <Trash2 size={15} />
          </IconButton>
        </div>
      );
    }
    return (
      <div className="task-row-actions">
        <Button className="task-action-button" onClick={() => void togglePause(task)}>
          {task.status === "paused" ? <Play size={14} /> : <Pause size={14} />}
          {task.status === "paused" ? t("恢复", "Resume") : t("暂停", "Pause")}
        </Button>
        <Button className="task-action-button" onClick={() => openEditor("edit", task)}>
          <Pencil size={14} />
          {t("编辑", "Edit")}
        </Button>
        <IconButton variant="danger" onClick={() => setDeletingTask(task)} title={t("删除提醒", "Delete")}>
          <Trash2 size={15} />
        </IconButton>
      </div>
    );
  };

  return (
    <PageShell className="tasks-page">
      <PageToolbar
        title={t("提醒", "Tasks")}
        subtitle={t("准时发送提醒，或让智能体定时完成任务。", "Executed automatically while your Agent is awake.")}
        actions={
          <>
            <Button type="button" variant="primary" onClick={() => openEditor("create")}>
              <Plus size={15} />
              {t("新建提醒", "New Reminder")}
            </Button>
            <SearchField
              placeholder={t("搜索提醒…", "Search tasks…")}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              onSubmit={() => setAppliedQuery(query.trim())}
              onClear={() => {
                setQuery("");
                setAppliedQuery("");
              }}
            />
            <IconButton type="button" onClick={() => void load(false)} title={t("刷新", "Refresh")}>
              <RefreshCw size={15} />
            </IconButton>
          </>
        }
      />

      <div className="tasks-scroll-viewport">
        <div className="tasks-layout">
          <div className="task-tab-bar" role="tablist" aria-label="Task lifecycle">
          {(
            [
              ["scheduled", t("计划中", "Scheduled"), data?.counts.scheduled],
              ["attention", t("需关注", "Needs attention"), data?.counts.attention],
              ["archive", t("已完成归档", "Archive"), data?.counts.archive],
            ] as Array<[PageScope, string, number | undefined]>
          ).map(([value, label, count]) => (
            <button
              key={value}
              type="button"
              role="tab"
              aria-selected={scope === value}
              className={`task-tab ${scope === value ? "active" : ""}`}
              onClick={() => setScope(value)}
            >
              {label}
              <span>{count ?? 0}</span>
            </button>
          ))}
        </div>

        <section className="task-list-panel">
          {error ? <div className="error-banner">{error}</div> : null}
          {loading ? (
            <EmptyState title={t("正在读取提醒列表…", "Loading tasks...")} />
          ) : tasks.length ? (
            <div className="task-list">
              {tasks.map((task) => (
                <article key={task.task_id} className="task-row">
                  <div className="task-row-icon">
                    <CalendarClock size={18} />
                  </div>
                  <div className="task-row-main">
                    <div className="task-row-title">
                      <h3>{taskDisplayTitle(task, t("定时提醒", "Scheduled task"))}</h3>
                      <div className="task-row-badges">
                        {task.task_type === "agent" ? (
                          <StatusBadge className="task-type-agent">{t("智能体执行", "Agent task")}</StatusBadge>
                        ) : (
                          <StatusBadge tone="info">{t("直接提醒", "Reminder")}</StatusBadge>
                        )}
                        <StatusBadge tone={taskStatusTone(task.state === "running" ? "running" : task.status)}>
                          {statusLabel(task)}
                        </StatusBadge>
                      </div>
                    </div>
                    <p>{taskContent(task) || task.task_id}</p>
                    {task.last_error ? <p className="task-error-copy">{task.last_error}</p> : null}
                    {task.unresolved_runs?.length ? (
                      <p className="task-error-copy">
                        {t(
                          "上一次执行结果不确定，系统不会自动重发以避免重复操作。",
                          "A previous run had an uncertain outcome and will not be retried automatically.",
                        )}{" "}
                        {task.last_review_error}
                      </p>
                    ) : null}
                    <div className="chip-list">
                      <span className="data-chip data-chip-wrap">{lifecycleTime(task) || t("时间待定", "Unknown time")}</span>
                      <span className="data-chip data-chip-wrap">{taskTarget(task)}</span>
                      {taskRecurrenceChips(task).map((label) => (
                        <span key={`${task.task_id}-${label}`} className="data-chip data-chip-wrap">
                          {label}
                        </span>
                      ))}
                    </div>
                  </div>
                  {renderActions(task)}
                </article>
              ))}
              {data?.has_more ? (
                <Button type="button" variant="secondary" className="mx-auto" onClick={() => void load(true)}>
                  {t("加载更多", "Load more")}
                </Button>
              ) : null}
            </div>
          ) : (
            <EmptyState
              title={
                appliedQuery
                  ? t(`没有匹配「${appliedQuery}」的任务`, `No tasks match “${appliedQuery}”`)
                  : scope === "scheduled"
                    ? t("还没有计划中的提醒", "No scheduled reminders")
                    : scope === "attention"
                      ? t("所有提醒运行正常，无需处理", "No tasks need attention")
                      : t("还没有已归档的历史提醒", "No archived tasks")
              }
            >
              {scope === "scheduled" && !appliedQuery ? (
                <div className="mt-3 flex flex-col items-center gap-2">
                  <span>
                    {t(
                      "你可以直接在对话里说「每天早上 8 点提醒我看天气」，或点击下方按钮手动创建。",
                      "Ask in chat (“Remind me at 8am every day”) or create one manually.",
                    )}
                  </span>
                  <Button type="button" variant="primary" onClick={() => openEditor("create")}>
                    <Plus size={15} />
                    {t("新建第一条提醒", "New Reminder")}
                  </Button>
                </div>
              ) : null}
            </EmptyState>
          )}
        </section>
        </div>
      </div>

      <TaskEditorModal
        open={Boolean(editorMode)}
        mode={editorMode || "create"}
        task={editingTask}
        saving={saving}
        error={editorMode ? error : ""}
        onClose={closeEditor}
        onSave={(payload) => void saveEditor(payload)}
      />

      <TaskDetailsModal
        task={selectedTask}
        onClose={() => setSelectedTask(null)}
        onDuplicate={(task) => {
          setSelectedTask(null);
          openEditor("duplicate", task);
        }}
        onDelete={(task) => setDeletingTask(task)}
        onUpdated={() => {
          setSelectedTask(null);
          void load(false);
        }}
      />

      <ConfirmDialog
        open={Boolean(deletingTask)}
        title={t(
          `确定删除「${deletingTask ? taskDisplayTitle(deletingTask, t("定时提醒", "Task")) : ""}」？`,
          `Delete "${deletingTask ? taskDisplayTitle(deletingTask) : ""}"?`,
        )}
        description={t(
          deletingTask?.status === "completed"
            ? "删除后该归档记录将无法恢复。"
            : "删除后将取消所有后续定时执行，且无法撤销。",
          "This permanently deletes the task and cancels any future runs.",
        )}
        confirmLabel={t("确认删除", "Delete")}
        cancelLabel={t("取消", "Cancel")}
        onCancel={() => setDeletingTask(null)}
        onConfirm={() => void confirmRemoveTask()}
      />
    </PageShell>
  );
}

function TaskDetailsModal({
  task,
  onClose,
  onDuplicate,
  onDelete,
  onUpdated,
}: {
  task: ScheduledTaskItem | null;
  onClose: () => void;
  onDuplicate: (task: ScheduledTaskItem) => void;
  onDelete: (task: ScheduledTaskItem) => void;
  onUpdated: () => void;
}) {
  const { t } = useLocale();
  if (!task) return null;
  const rows = [
    [t("状态", "Status"), task.status],
    [t("类型", "Type"), task.task_type === "agent" ? t("智能体任务", "Agent task") : t("直接提醒", "Reminder")],
    [t("时区", "Timezone"), task.timezone || ""],
    [t("下次执行", "Next run"), formatRunAt(task.next_run_at)],
    [t("投递目标", "Delivery"), taskTarget(task)],
    [t("创建时间", "Created"), formatRunAt(task.created_at)],
    [t("上次执行", "Last run"), formatRunAt(task.last_run_at)],
    [t("原因说明", "Reason"), task.completion_reason || task.last_error || task.reason || ""],
  ].filter(([, value]) => value);

  return (
    <div className="modal-overlay" role="presentation" onClick={onClose}>
      <div className="modal-card task-details-modal" role="dialog" aria-modal="true" onClick={(event) => event.stopPropagation()}>
        <div className="modal-header">
          <h3>{taskDisplayTitle(task, t("定时提醒", "Task"))}</h3>
          <IconButton onClick={onClose} aria-label={t("关闭详情", "Close details")}>
            <X size={16} />
          </IconButton>
        </div>
        <div className="modal-body">
          <p className="task-details-content">{taskContent(task)}</p>
          <TaskRunHistory taskId={task.task_id} onUpdated={onUpdated} />
          <dl className="task-details-grid">
            {rows.map(([label, value]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
          {taskRecurrenceChips(task).length ? (
            <div className="chip-list">
              {taskRecurrenceChips(task).map((label) => (
                <span key={label} className="data-chip">
                  {label}
                </span>
              ))}
            </div>
          ) : null}
        </div>
        <div className="modal-footer">
          <Button variant="danger" onClick={() => onDelete(task)}>
            <Trash2 size={15} />
            {t("永久删除", "Delete")}
          </Button>
          <div className="modal-footer-actions">
            {task.status === "completed" ? (
              <Button variant="secondary" onClick={() => onDuplicate(task)}>
                <Copy size={15} />
                {t("以此再建一条", "Duplicate")}
              </Button>
            ) : null}
            <Button variant="primary" onClick={onClose}>
              {t("完成", "Done")}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}

function TaskRunHistory({ taskId, onUpdated }: { taskId: string; onUpdated: () => void }) {
  const { t } = useLocale();
  const [runs, setRuns] = useState<TaskRun[]>([]);
  const [detail, setDetail] = useState<TaskRun | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setRuns([]);
    setDetail(null);
    setError("");
    void getTaskRuns(taskId)
      .then((data) => {
        if (!cancelled) {
          setRuns(data.runs);
          setHasMore(data.has_more);
        }
      })
      .catch((err) => {
        if (!cancelled) setError(String(err.message || err));
      });
    return () => {
      cancelled = true;
    };
  }, [taskId]);

  const inspect = async (run: TaskRun) => {
    setError("");
    try {
      setDetail((await getTaskRun(taskId, run.id)).run);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const act = async (action: "prepare" | "deliver" | "resolve") => {
    if (!detail || busy) return;
    setBusy(true);
    setError("");
    try {
      await taskRunAction(taskId, detail.id, action);
      onUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-label="Execution history" className="grid gap-2">
      <h4 className="text-sm font-semibold m-0">{t("历史执行记录", "Execution history")}</h4>
      {error ? <p className="error-banner">{error}</p> : null}
      {!runs.length ? <p className="wizard-hint">{t("暂未执行过。", "No executions yet.")}</p> : null}
      {runs.map((run) => (
        <div key={run.id} className="task-editor-notice">
          <Button type="button" variant="ghost" onClick={() => void inspect(run)}>
            {formatRunAt(run.due_at)} · {run.result?.output === "silent" ? t("已完成，无需通知", "Completed without notification") : run.status}
          </Button>
          {run.error ? (
            <p className="m-0 mt-1">
              {run.error}
              {run.skip_count ? ` (${run.skip_count})` : ""}
            </p>
          ) : null}
        </div>
      ))}
      {hasMore ? (
        <Button
          type="button"
          variant="secondary"
          onClick={() => {
            void getTaskRuns(taskId, runs.length)
              .then((data) => {
                setRuns((old) => [...old, ...data.runs]);
                setHasMore(data.has_more);
              })
              .catch((err) => setError(String(err.message || err)));
          }}
        >
          {t("加载更多记录", "Load more")}
        </Button>
      ) : null}
      {detail ? (
        <div className="task-editor-section">
          <p className="m-0 font-medium">
            {formatRunAt(detail.due_at)} · {detail.status} · {detail.failure_stage || detail.phase}
          </p>
          {detail.error ? (
            <p className="m-0 text-xs text-[var(--danger)]">
              {detail.error_type}: {detail.error}
            </p>
          ) : null}
          <div className="toolbar-actions">
            {detail.can_retry_prepare ? (
              <Button disabled={busy} onClick={() => void act("prepare")}>
                {t("重新执行准备", "Retry preparation")}
              </Button>
            ) : null}
            {detail.can_retry_deliver ? (
              <Button disabled={busy} onClick={() => void act("deliver")}>
                {t("重发未送达消息", "Retry unsent parts")}
              </Button>
            ) : null}
            {detail.can_resolve ? (
              <Button variant="primary" disabled={busy} onClick={() => void act("resolve")}>
                {t("标记已确认（不重发）", "Mark reviewed")}
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}
    </section>
  );
}
