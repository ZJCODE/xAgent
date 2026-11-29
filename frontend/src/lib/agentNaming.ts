import type { AgentSummary } from "../types";

export const AGENT_ID_PATTERN = /^[a-z][a-z0-9_-]*$/;

export function deriveAgentSlug(title: string, existingNames: Set<string>): string {
  const ascii = title
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  let base = ascii;
  if (!base || !/^[a-z]/.test(base)) {
    base = base ? `agent-${base}` : "agent";
  }
  if (!existingNames.has(base)) return base;
  let index = 2;
  while (existingNames.has(`${base}-${index}`)) index += 1;
  return `${base}-${index}`;
}

export function resolveAgentDisplayName(agent?: Pick<AgentSummary, "name" | "title"> | null): string {
  if (!agent) return "";
  return agent.title?.trim() || agent.name;
}
