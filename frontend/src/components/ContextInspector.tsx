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
    working_summary: t("工作摘要", "Working summary"),
    recalled: t("历史召回", "Historical recall"),
    history: t("近期消息", "Recent messages"),
  };
  const dropped = new Set(report.dropped);
  const shadow = report.mode === "shadow";
  const metrics = [
    [t("构建耗时", "Build time"), report.build_ms + " ms"],
    [t("服务端输入", "Provider input"), number(report.provider_input)],
    [t("服务端输出", "Provider output"), number(report.provider_output)],
  ];
  return (
    <details className="context-inspector">
      <summary>{t("上下文检查", "Context inspector")} · {report.mode}</summary>
      <div className="context-body">
        <label>{t("对话轮次", "Turn")}
          <select value={selected === report.at ? selected : 0}
            onChange={e => setSelected(Number(e.target.value))}>
            <option value={0}>{t("跟随最新", "Follow latest")}</option>
            {reports.map(row => <option key={row.at} value={row.at}>
              {new Date(row.at).toLocaleString()} · {row.mode}
            </option>)}
          </select>
        </label>
        <dl>{metrics.map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{value}</dd></div>)}</dl>
        <small>{t("仅统计首轮模型请求。— 表示服务未返回用量。", "First model request only. A dash means usage is unavailable.")}</small>
        {report.overflow && <strong>{t("预计超出上下文预算", "Estimated budget exceeded")}</strong>}
        {report.available != null && report.estimated_tokens != null && <>
          <div className="context-line"><strong>{shadow ? t("影子方案预估", "Shadow estimate") : t("动态上下文预估", "Dynamic estimate")}</strong>
            <span>{number(report.estimated_tokens)} / {number(report.available)} tokens</span></div>
          <progress value={report.estimated_tokens} max={Math.max(1, report.available)} />
          {shadow && <small>{t("实际仍发送旧版上下文。", "The legacy context was sent.")}</small>}
          {Object.entries(report.layers ?? {}).map(([key, value]) =>
            <div className="context-line" key={key}><span>{labels[key] ?? key}</span>
              <span>{dropped.has(key) ? t("已裁剪", "Removed") : number(value)}</span></div>)}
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
