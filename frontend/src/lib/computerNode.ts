export type NodePlatform = "linux" | "mac";

export function buildsFor(platform: NodePlatform, checksums: Record<string, string> = {}) {
  const prefix = platform === "mac" ? "mac-" : "";
  const amd64 = checksums[prefix + "amd64"];
  const arm64 = checksums[prefix + "arm64"];
  return [amd64, arm64].every(hash => /^[a-f0-9]{64}$/.test(hash)) ? { amd64, arm64 } : null;
}

export function installCommand(address: string, token: string, id: string, mode: string) {
  const mac = id.startsWith("mac-");
  const platform = mac ? "mac" : "linux";
  if (!/^pair_[A-Za-z0-9_-]+$/.test(token) || !["observer", "operator", "full"].includes(mode)) return "";
  let url: URL;
  try {
    url = new URL(address);
  } catch {
    return "";
  }
  if (url.username || url.password || url.search || url.hash) return "";
  if (url.protocol !== "wss:" && !(url.protocol === "ws:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname))) return "";
  const base = url.href.replace(/\/+$/, "");
  const origin = base.replace(/^ws/, "http");
  if (!/^[a-zA-Z0-9:/._%\[\]~-]+$/.test(origin)) return "";
  const download = origin + "/api/" + platform + "-node";
  const endpoint = origin.includes("[") ? "'" + download + "'" : download;
  const github = "https://raw.githubusercontent.com/ZJCODE/xAgent/main/xagent/node.sh";
  const access = mode === "observer" ? "" : " " + mode;
  // Never execute a partial transfer. Keep the token out of both download requests.
  return '(u=' + endpoint + '; s=$(curl -fsm5 ' + github + ') || s=$(curl -fsS "$u") || exit; CODE=' + token + ' sh -c "$s" sh "$u"' + access + ')';
}
