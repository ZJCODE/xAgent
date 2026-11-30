import { X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useLocale } from "../context/LocaleContext";
import { classNames } from "../lib/format";
import {
  convertIntervalUnit,
  createDefaultTaskFormState,
  formStateToCreateInput,
  formStateToDuplicateInput,
  formStateToUpdateInput,
  MIN_INTERVAL_SECONDS,
  taskToDuplicateFormState,
  taskToFormState,
  validateTaskForm,
  WEEKDAY_OPTIONS,
  type IntervalEndMode,
  type IntervalFirstRunMode,
  type IntervalStartMode,
  type IntervalUnit,
  type MonthlyOnType,
  type OneShotMode,
  type TaskFormState,
  type TaskScheduleKind,
  type WeekdayOption,
} from "../lib/taskFormUtils";
import type { ScheduledTaskItem, TaskCreateInput, TaskDuplicateInput, TaskUpdateInput } from "../types";
import { Button, IconButton } from "./ui";
import { WizardField } from "./WizardField";

export type TaskEditorSave =
  | { mode: "create"; input: TaskCreateInput }
  | { mode: "duplicate"; taskId: string; input: TaskDuplicateInput }
  | { mode: "edit"; taskId: string; patch: TaskUpdateInput };

interface TaskEditorModalProps {
  open: boolean;
  mode: "create" | "edit" | "duplicate";
  task: ScheduledTaskItem | null;
  saving?: boolean;
  error?: string;
  onClose: () => void;
  onSave: (payload: TaskEditorSave) => void;
}

export function TaskEditorModal({
  open,
  mode,
  task,
  saving = false,
  error = "",
  onClose,
  onSave,
}: TaskEditorModalProps) {
  const { locale, t } = useLocale();
  const [form, setForm] = useState<TaskFormState>(() => createDefaultTaskFormState());
  const [localError, setLocalError] = useState("");
  const [zone, setZone] = useState("");
  const [latenessMinutes, setLatenessMinutes] = useState(1440);
  const [blockOnUncertain, setBlockOnUncertain] = useState(false);
  const validationError = useMemo(() => validateTaskForm(form, zone), [form, zone]);

  const localizedHint = useMemo(() => {
    if (!validationError) return t("准备就绪，可随时保存", "Ready to save");
    if (locale !== "zh") return validationError;
    const map: Record<string, string> = {
      "Content is required.": "填写提醒内容后即可保存",
      "Delay must be zero or positive.": "倒计时需大于或等于 0 分钟",
      "Run at is required.": "请选择提醒日期与时间",
      "Run at must be in the future.": "提醒时间需要晚于当前时间",
      "Daily time is required.": "请选择每天提醒时间",
      "Weekly time is required.": "请选择每周提醒时间",
      "Select at least one weekday.": "请至少勾选一个星期几",
      "Monthly time is required.": "请选择每月提醒时间",
      "Select a weekday.": "请选择星期几",
      "Interval must use whole seconds.": "秒数间隔需为整数",
      "Interval duration must be positive.": "持续时长需大于 0 分钟",
      "Interval duration cannot exceed 30 days.": "持续时长最长不超过 30 天",
      "Stop time must be after start time.": "结束时间需晚于开始时间",
      "First run delay must be zero or positive.": "首次延迟需大于或等于 0 分钟",
      "Start at is required.": "请选择开始时间",
      "Start at must be in the future.": "开始时间需要晚于当前时间",
      "Stop at is required.": "请选择结束时间",
      "Stop at must be in the future.": "结束时间需要晚于当前时间",
    };
    return map[validationError] || validationError;
  }, [locale, t, validationError]);
  const isEdit = mode === "edit";
  const isDuplicate = mode === "duplicate";
  const isNonApiTask = isEdit && task && String(task.channel || "api").toLowerCase() !== "api";

  useEffect(() => {
    if (!open) return;
    setLocalError("");
    setZone(task?.timezone || "");
    setLatenessMinutes((task?.execution?.max_lateness_seconds || 86400) / 60);
    setBlockOnUncertain(task?.execution?.block_on_uncertain || false);
    setForm(task ? (isDuplicate ? taskToDuplicateFormState(task) : taskToFormState(task)) : createDefaultTaskFormState());
  }, [isDuplicate, open, task]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !saving) onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose, open, saving]);

  if (!open) return null;

  const updateForm = (patch: Partial<TaskFormState>) => {
    setLocalError("");
    setForm((current) => ({ ...current, ...patch }));
  };

  const save = () => {
    const message = validateTaskForm(form, zone);
    if (message) {
      setLocalError(message);
      return;
    }
    if (!Number.isFinite(latenessMinutes) || latenessMinutes <= 0 || !Number.isInteger(latenessMinutes * 60)) {
      setLocalError(t("补发有效期必须为正整数分钟。", "Recovery window must be positive."));
      return;
    }
    const settings = {
      ...(zone.trim() ? { timezone: zone.trim() } : {}),
      execution: {
        ...task?.execution,
        max_lateness_seconds: Math.round(latenessMinutes * 60),
        block_on_uncertain: blockOnUncertain,
      },
    };
    if (isEdit) {
      if (!task) return;
      onSave({ mode: "edit", taskId: task.task_id, patch: { ...formStateToUpdateInput(form, task), ...settings } });
      return;
    }
    if (isDuplicate) {
      if (!task) return;
      onSave({ mode: "duplicate", taskId: task.task_id, input: { ...formStateToDuplicateInput(form), ...settings } });
      return;
    }
    onSave({ mode: "create", input: { ...formStateToCreateInput(form), ...settings } });
  };

  const toggleWeekday = (weekday: WeekdayOption) => {
    const exists = form.weekdays.includes(weekday);
    updateForm({
      weekdays: exists ? form.weekdays.filter((item) => item !== weekday) : [...form.weekdays, weekday],
    });
  };

  return (
    <div className="modal-overlay" role="presentation" onClick={() => !saving && onClose()}>
      <div
        className="modal-card task-editor-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="task-editor-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <h3 id="task-editor-title">
              {isEdit
                ? t("编辑提醒任务", "Edit task")
                : isDuplicate
                  ? t("以此再建一条提醒", "Duplicate task")
                  : t("新建提醒或定时任务", "New Reminder")}
            </h3>
            <p className="task-editor-subtitle">
              {isDuplicate
                ? t("沿用原任务的投递渠道，重新指定未来的执行时间。", "Preserve delivery target with a new schedule.")
                : t("选择在指定时间直接给你发提醒，或让智能体主动帮你查资料完成任务。", "Send a direct reminder or ask your Agent to act on schedule.")}
            </p>
          </div>
          <IconButton type="button" onClick={onClose} disabled={saving} aria-label={t("关闭", "Close")}>
            <X size={16} />
          </IconButton>
        </div>

        <div className="modal-body">
          {(localError || error) ? <div className="error-banner">{localError || error}</div> : null}
          {isNonApiTask ? (
            <div className="task-editor-notice">
              {t("此提醒来自渠道", "Delivery channel:")} <span className="data-chip">{task?.channel}</span>
              {t("，保存后将继续投递至原渠道。", ". Target stays unchanged.")}
            </div>
          ) : null}

          <form
            className="task-editor-form"
            onSubmit={(event) => {
              event.preventDefault();
              save();
            }}
          >
            <div className="task-editor-grid">
              <WizardField label={t("标题（选填）", "Title (optional)")} hint={t("留空将自动使用内容摘要。", "Defaults to Reminder if blank.")}>
                <input
                  value={form.title}
                  placeholder={t("例如：早间天气播报", "e.g. Morning briefing")}
                  onChange={(event) => updateForm({ title: event.target.value })}
                />
              </WizardField>

              <WizardField label={t("执行方式", "Action type")}>
                <select
                  value={form.taskType}
                  onChange={(event) => updateForm({ taskType: event.target.value as "message" | "agent" })}
                >
                  <option value="message">{t("直接发送提醒文字", "Direct reminder message")}</option>
                  <option value="agent">{t("让智能体自主思考并执行", "Ask Agent to reason & act")}</option>
                </select>
              </WizardField>
            </div>

            <WizardField
              label={form.taskType === "agent" ? t("交给智能体的任务说明", "Instructions for Agent") : t("提醒内容", "Reminder text")}
            >
              <textarea
                value={form.content}
                placeholder={
                  form.taskType === "agent"
                    ? t("例如：帮我搜一下今天的重要科技新闻，整理成三句话发给我", "e.g. Summarize today's top tech news in 3 bullets")
                    : t("例如：记得起来喝杯水、活动一下肩膀", "e.g. Time to drink some water and stretch")
                }
                onChange={(event) => updateForm({ content: event.target.value })}
                rows={3}
              />
            </WizardField>

            <WizardField label={t("重复频率", "Schedule")}>
              <select
                value={form.scheduleKind}
                onChange={(event) => updateForm({ scheduleKind: event.target.value as TaskScheduleKind })}
              >
                <option value="oneshot">{t("仅提醒一次", "One-time")}</option>
                <option value="daily">{t("每天重复", "Every day")}</option>
                <option value="weekly">{t("每周指定星期", "Every week")}</option>
                <option value="monthly">{t("每月重复", "Every month")}</option>
                <option value="interval">{t("按固定间隔循环", "Fixed interval")}</option>
              </select>
            </WizardField>

            {form.scheduleKind === "oneshot" && <OneShotFields form={form} updateForm={updateForm} />}
            {form.scheduleKind === "daily" && (
              <WizardField label={t("每天几点", "Daily time")}>
                <input type="time" value={form.dailyTime} onChange={(event) => updateForm({ dailyTime: event.target.value })} />
              </WizardField>
            )}
            {form.scheduleKind === "weekly" && (
              <WeeklyFields form={form} updateForm={updateForm} toggleWeekday={toggleWeekday} />
            )}
            {form.scheduleKind === "monthly" && <MonthlyFields form={form} updateForm={updateForm} />}
            {form.scheduleKind === "interval" && <IntervalFields form={form} updateForm={updateForm} />}

            <details className="task-advanced-details">
              <summary>{t("高级：时区与错过补发策略", "Advanced: Timezone & recovery settings")}</summary>
              <div className="grid gap-3 mt-2">
                <WizardField
                  label={t("时区", "Timezone")}
                  hint={t("例如 Asia/Shanghai；留空默认跟随智能体时区。", "IANA name such as Asia/Shanghai. Blank uses Agent default.")}
                >
                  <input value={zone} placeholder="Asia/Shanghai" onChange={(event) => setZone(event.target.value)} />
                </WizardField>
                <WizardField
                  label={t("错过后的补发窗口（分钟）", "Recovery window (minutes)")}
                  hint={t("若电脑休眠错过时间，唤醒后在此窗口内补发最新一次。", "Recovers the latest missed run within this window.")}
                >
                  <input
                    type="number"
                    min="1"
                    value={latenessMinutes}
                    onChange={(event) => setLatenessMinutes(Number(event.target.value))}
                  />
                </WizardField>
                <label className="wizard-checkbox">
                  <input
                    type="checkbox"
                    checked={blockOnUncertain}
                    onChange={(event) => setBlockOnUncertain(event.target.checked)}
                  />
                  <span>{t("当外部操作结果不确定时，暂停后续执行等待确认", "Wait for review when an external operation is uncertain")}</span>
                </label>
              </div>
            </details>
          </form>
        </div>

        <div className="modal-footer">
          <span className="task-editor-save-hint">{localizedHint}</span>
          <div className="modal-footer-actions">
            <Button type="button" variant="ghost" onClick={onClose} disabled={saving}>
              {t("取消", "Cancel")}
            </Button>
            <Button type="button" variant="primary" onClick={save} disabled={saving || Boolean(validationError)}>
              {saving ? t("保存中…", "Saving...") : t("保存提醒", "Save")}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}

function OneShotFields({
  form,
  updateForm,
}: {
  form: TaskFormState;
  updateForm: (patch: Partial<TaskFormState>) => void;
}) {
  const { t } = useLocale();
  return (
    <div className="task-editor-section">
      <RadioGroup
        name="oneshot-mode"
        value={form.oneShotMode}
        options={[
          { value: "delay", label: t("多少分钟后提醒", "After a delay") },
          { value: "absolute", label: t("指定日期与时间", "At a specific date & time") },
        ]}
        onChange={(value) => updateForm({ oneShotMode: value as OneShotMode })}
      />
      {form.oneShotMode === "delay" ? (
        <WizardField label={t("倒计时（分钟）", "Delay (minutes)")}>
          <input
            type="number"
            min="0"
            step="1"
            value={form.delayMinutes}
            onChange={(event) => updateForm({ delayMinutes: event.target.value })}
          />
        </WizardField>
      ) : (
        <WizardField label={t("提醒时间", "Run at")}>
          <input
            type="datetime-local"
            step="1"
            value={form.runAt}
            onChange={(event) => updateForm({ runAt: event.target.value })}
          />
        </WizardField>
      )}
    </div>
  );
}

const WEEKDAY_ZH: Record<WeekdayOption, string> = {
  mon: "周一",
  tue: "周二",
  wed: "周三",
  thu: "周四",
  fri: "周五",
  sat: "周六",
  sun: "周日",
};

function WeeklyFields({
  form,
  updateForm,
  toggleWeekday,
}: {
  form: TaskFormState;
  updateForm: (patch: Partial<TaskFormState>) => void;
  toggleWeekday: (weekday: WeekdayOption) => void;
}) {
  const { locale, t } = useLocale();
  return (
    <div className="task-editor-section">
      <WizardField label={t("时间", "Time")}>
        <input type="time" value={form.weeklyTime} onChange={(event) => updateForm({ weeklyTime: event.target.value })} />
      </WizardField>
      <div className="task-editor-field-block">
        <span>{t("星期几", "Weekdays")}</span>
        <div className="weekday-chip-list">
          {WEEKDAY_OPTIONS.map((weekday) => (
            <button
              key={weekday}
              type="button"
              className={classNames("weekday-chip", form.weekdays.includes(weekday) && "selected")}
              onClick={() => toggleWeekday(weekday)}
            >
              {locale === "zh" ? WEEKDAY_ZH[weekday] : weekday}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

function MonthlyFields({
  form,
  updateForm,
}: {
  form: TaskFormState;
  updateForm: (patch: Partial<TaskFormState>) => void;
}) {
  const { locale, t } = useLocale();
  return (
    <div className="task-editor-section">
      <WizardField label={t("时间", "Monthly time")}>
        <input type="time" value={form.monthlyTime} onChange={(event) => updateForm({ monthlyTime: event.target.value })} />
      </WizardField>
      <RadioGroup
        name="monthly-on-type"
        value={form.monthlyOnType}
        options={[
          { value: "day", label: t("按每月几号", "Day of month") },
          { value: "nth_weekday", label: t("按第几个星期几", "Nth weekday") },
        ]}
        onChange={(value) => updateForm({ monthlyOnType: value as MonthlyOnType })}
      />
      {form.monthlyOnType === "day" ? (
        <WizardField label={t("日期", "Day")}>
          <select value={form.monthlyDay} onChange={(event) => updateForm({ monthlyDay: event.target.value })}>
            {Array.from({ length: 31 }, (_, index) => {
              const day = String(index + 1);
              return (
                <option key={day} value={day}>
                  {locale === "zh" ? `每月 ${day} 号` : day}
                </option>
              );
            })}
            <option value="-1">{t("每月最后一天", "Last day")}</option>
          </select>
        </WizardField>
      ) : (
        <>
          <WizardField label={t("第几个", "Which")}>
            <select value={form.monthlyNth} onChange={(event) => updateForm({ monthlyNth: event.target.value })}>
              <option value="1">{t("第一个", "1st")}</option>
              <option value="2">{t("第二个", "2nd")}</option>
              <option value="3">{t("第三个", "3rd")}</option>
              <option value="4">{t("第四个", "4th")}</option>
              <option value="-1">{t("最后一个", "Last")}</option>
            </select>
          </WizardField>
          <div className="task-editor-field-block">
            <span>{t("星期几", "Weekday")}</span>
            <div className="weekday-chip-list">
              {WEEKDAY_OPTIONS.map((weekday) => (
                <button
                  key={weekday}
                  type="button"
                  className={classNames("weekday-chip", form.monthlyWeekday === weekday && "selected")}
                  onClick={() => updateForm({ monthlyWeekday: weekday })}
                >
                  {locale === "zh" ? WEEKDAY_ZH[weekday] : weekday}
                </button>
              ))}
            </div>
          </div>
        </>
      )}
    </div>
  );
}

function IntervalFields({
  form,
  updateForm,
}: {
  form: TaskFormState;
  updateForm: (patch: Partial<TaskFormState>) => void;
}) {
  const { t } = useLocale();
  return (
    <div className="task-editor-section">
      <RadioGroup
        name="interval-start-mode"
        value={form.intervalStartMode}
        options={[
          { value: "now", label: t("从现在开始", "Start from now") },
          { value: "at", label: t("从指定时间开始", "Start at a specific time") },
        ]}
        onChange={(value) => updateForm({ intervalStartMode: value as IntervalStartMode })}
      />
      {form.intervalStartMode === "at" ? (
        <WizardField label={t("开始时间", "Start at")}>
          <input
            type="datetime-local"
            step="1"
            value={form.intervalStartAt}
            onChange={(event) => updateForm({ intervalStartAt: event.target.value })}
          />
        </WizardField>
      ) : null}

      <div className="task-editor-grid">
        <WizardField label={t("每隔", "Every")} hint={t(`最短间隔 ${MIN_INTERVAL_SECONDS} 秒`, `Minimum ${MIN_INTERVAL_SECONDS}s`)}>
          <input
            type="number"
            min={form.intervalUnit === "seconds" ? MIN_INTERVAL_SECONDS : MIN_INTERVAL_SECONDS / 60}
            step={form.intervalUnit === "seconds" ? 1 : "any"}
            value={form.intervalValue}
            onChange={(event) => updateForm({ intervalValue: event.target.value })}
          />
        </WizardField>
        <WizardField label={t("单位", "Unit")}>
          <select
            value={form.intervalUnit}
            onChange={(event) => {
              const intervalUnit = event.target.value as IntervalUnit;
              updateForm({
                intervalUnit,
                intervalValue: convertIntervalUnit(form.intervalValue, form.intervalUnit, intervalUnit),
              });
            }}
          >
            <option value="seconds">{t("秒", "Seconds")}</option>
            <option value="minutes">{t("分钟", "Minutes")}</option>
          </select>
        </WizardField>
      </div>

      <RadioGroup
        name="interval-end-mode"
        value={form.intervalEndMode}
        options={[
          { value: "duration", label: t("持续一段时间后结束", "Run for a duration") },
          { value: "end_at", label: t("到指定时间结束", "Stop at a specific time") },
        ]}
        onChange={(value) => updateForm({ intervalEndMode: value as IntervalEndMode })}
      />
      {form.intervalEndMode === "duration" ? (
        <WizardField label={t("持续时长（分钟）", "Duration (minutes)")} hint={t("最长 30 天", "Max 30 days")}>
          <input
            type="number"
            min="1"
            step="1"
            value={form.intervalDurationMinutes}
            onChange={(event) => updateForm({ intervalDurationMinutes: event.target.value })}
          />
        </WizardField>
      ) : (
        <WizardField label={t("结束时间", "Stop at")}>
          <input
            type="datetime-local"
            step="1"
            value={form.intervalEndAt}
            onChange={(event) => updateForm({ intervalEndAt: event.target.value })}
          />
        </WizardField>
      )}

      {form.intervalStartMode === "now" ? (
        <>
          <RadioGroup
            name="interval-first-run-mode"
            value={form.intervalFirstRunMode}
            options={[
              { value: "default", label: t("等待一个间隔后首次执行", "After one interval") },
              { value: "immediate", label: t("立即先执行一次", "Immediately") },
              { value: "delay", label: t("自定义首次延迟", "Custom delay") },
            ]}
            onChange={(value) => updateForm({ intervalFirstRunMode: value as IntervalFirstRunMode })}
          />
          {form.intervalFirstRunMode === "delay" ? (
            <WizardField label={t("首次延迟（分钟）", "First run delay (minutes)")}>
              <input
                type="number"
                min="0"
                step="1"
                value={form.intervalDelayMinutes}
                onChange={(event) => updateForm({ intervalDelayMinutes: event.target.value })}
              />
            </WizardField>
          ) : null}
        </>
      ) : null}
    </div>
  );
}

function RadioGroup({
  name,
  value,
  options,
  onChange,
}: {
  name: string;
  value: string;
  options: Array<{ value: string; label: string }>;
  onChange: (value: string) => void;
}) {
  return (
    <div className="task-editor-radio-group">
      {options.map((option) => (
        <label key={option.value}>
          <input
            type="radio"
            name={name}
            checked={value === option.value}
            onChange={() => onChange(option.value)}
          />
          <span>{option.label}</span>
        </label>
      ))}
    </div>
  );
}
