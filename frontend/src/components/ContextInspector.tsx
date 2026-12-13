import { ChevronDown, Layers } from "lucide-react";
import { useState } from "react";
import { useLocale } from "../context/LocaleContext";
import type { ContextReport } from "../types";

const number = (value?: number) => value == null ? "—" : value.toLocaleString();

export function ContextInspector({ reports }: { reports: ContextReport[] }) {
  const { t } = useLocale();
  const [selected, setSelected] = useState(0);
  const report = reports.find(row => row.at === selected) ?? reports[0];
  if (!report) return null;
  const labels: Record<string, string> = {
    memory_context: t("近期日记", "Recent diary"),
    notebook_context: t("笔记", "Notebook"),
    relationship_context: t("人物关系", "Relationships"),
    working_summary: t("前情摘要", "Prior context summary"),
    recalled: t("历史召回", "Historical recall"),
    history: t("近期消息", "Recent messages"),
  };
  const dropped = new Set(report.dropped);
  function layerStatus(key: string, value: number) {
    if (dropped.has(key)) return t("预算已裁剪", "Removed for budget");
    if (value) return number(value) + (report?.bounded?.includes(key) ? t(" · 已缩短", " · shortened") : "");
    if (report?.room && key === "relationship_context")
      return t("暂无群内可用信息", "No room-visible details");
    if (report?.room) return t("群聊不加载", "Excluded in rooms");
    if (key === "recalled" && report?.unavailable) return t("检索不可用", "Unavailable");
    if (key === "recalled" && report?.eligible === false) return t("本轮跳过", "Skipped");
    const reason: Record<string, string> = {
      memory_context: t("近期无可用日记", "No recent diary available"),
      relationship_context: t("无可用人物卡", "No eligible card"),
      working_summary: t("暂无可用摘要", "No summary available"),
      notebook_context: t("无可用匹配", "No eligible match"),
      recalled: t("无额外证据", "No additional evidence"),
    };
    return reason[key] ?? "0";
  }
  const usage = report.available && report.available > 0 && report.estimated_tokens != null
    ? Math.round(100 * report.estimated_tokens / report.available) : null;
  const metrics = [
    ...(report.model_ms ? [
      [t("首字耗时", "First text"), report.first_text_ms == null ? "—" : number(report.first_text_ms) + " ms"],
      [t("模型轮次", "Model rounds"), number(report.model_ms.length)],
      [t("工具调用", "Tool calls"), number(report.tool_calls)],
      [t("重复请求", "Repeat calls"), number(report.repeat_calls)],
      [t("工具返回字符", "Tool characters"), number(report.tool_chars)],
    ] : []),
    [t("构建耗时", "Build time"), report.build_ms + " ms"],
    [t("服务端输入", "Provider input"), number(report.provider_input)],
    [t("服务端输出", "Provider output"), number(report.provider_output)],
  ];
  return (
    <details className="context-inspector" data-overflow={!!report.overflow}>
      <summary>
        <Layers size={16} aria-hidden />
        {t("上下文检查", "Context inspector")}
        {usage != null && <span>{t("预估占用", "Estimated usage")} {usage}%</span>}
        <ChevronDown size={16} aria-hidden />
      </summary>
      <div className="context-body">
        <label>{t("对话轮次", "Turn")}
          <select value={selected === report.at ? selected : 0}
            onChange={e => setSelected(Number(e.target.value))}>
            <option value={0}>{t("跟随最新", "Follow latest")}</option>
            {reports.map(row => <option key={row.at} value={row.at}>
              {new Date(row.at).toLocaleString()}
            </option>)}
          </select>
        </label>
        <dl>{metrics.map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{value}</dd></div>)}</dl>
        {!!report.model_ms?.length && <small>
          {t("各轮模型耗时", "Model time per round")} (ms) · {report.model_ms.map(ms => number(ms)).join(" → ")}
        </small>}
        <small>{t("服务端用量仅统计首轮。— 表示暂无数据。", "Provider usage covers the first round only. A dash means unavailable.")}</small>
        {!!report.searches && <small>{t(
          `后续主动搜索 ${report.searches} 次，返回 ${report.search_hits ?? 0} 条结果`,
          `Follow-up searches: ${report.searches}, results: ${report.search_hits ?? 0}`,
        )}</small>}
        {report.overflow && <strong>{t("预计超出上下文预算", "Estimated budget exceeded")}</strong>}
        {report.available != null && report.estimated_tokens != null && <>
          <div className="context-line"><strong>{t("动态上下文预估", "Dynamic estimate")}</strong>
            <span>{number(report.estimated_tokens)} / {number(report.available)} tokens</span></div>
          <progress aria-label={t("动态上下文预估", "Dynamic estimate")} value={report.estimated_tokens} max={Math.max(1, report.available)} />
          <div className="context-layers">
            {Object.entries(report.layers ?? {}).map(([key, value]) =>
              <div className="context-line" key={key}>
                <span>{labels[key] ?? key}</span>
                <span data-muted={!value && !dropped.has(key)}>{layerStatus(key, value)}</span>
              </div>)}
          </div>
          {report.room && report.room_card && !dropped.has("relationship_context") &&
            <small>{t("群聊 · 可能包含说话人和被提及者的私人背景",
              "Group chat · May include private background on the speaker and people mentioned")}</small>}
          {!report.room && report.direct_card_chars != null && !dropped.has("relationship_context") &&
            <small>{t(`私聊 · 已读取说话人的人物卡，共 ${report.direct_card_chars} 字符（裁剪前）`,
              `Direct message · Read speaker card directly, ${report.direct_card_chars} characters before trimming`)}</small>}
          {dropped.has("history") && <small>{t("已缩短近期消息", "Recent history shortened")}</small>}
          <small>{report.unavailable ? t("检索已降级", "Recall unavailable")
            : report.eligible === false ? t("本轮未启用历史召回", "Recall skipped for this turn")
            : t(`候选 ${report.candidates ?? 0} 条，裁剪前选中 ${report.selected ?? 0} 条`,
                `${report.candidates ?? 0} candidates, ${report.selected ?? 0} selected before trimming`)}</small>
        </>}
      </div>
    </details>
  );
}
