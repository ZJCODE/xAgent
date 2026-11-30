import type { FileNode } from "../types";

export function ancestorDirectoryPaths(filePath: string): string[] {
  const normalized = filePath.trim().replace(/^\/+|\/+$/g, "");
  if (!normalized) return [];
  const segments = normalized.split("/").filter(Boolean);
  if (segments.length <= 1) return [];
  const ancestors: string[] = [];
  for (let index = 1; index < segments.length; index += 1) {
    ancestors.push(segments.slice(0, index).join("/"));
  }
  return ancestors;
}

export function findNodeByPath(nodes: FileNode[], targetPath: string): FileNode | undefined {
  for (const node of nodes) {
    if (node.path === targetPath) return node;
    if (node.type === "dir" && node.children?.length) {
      const match = findNodeByPath(node.children, targetPath);
      if (match) return match;
    }
  }
  return undefined;
}

function mergeShallowChildren(existingChildren: FileNode[] | undefined, nextChildren: FileNode[]): FileNode[] {
  if (!existingChildren?.length) return nextChildren;
  const previousByPath = new Map(existingChildren.map((child) => [child.path, child]));
  return nextChildren.map((child) => {
    if (child.type !== "dir") return child;
    if (child.has_children === false) {
      return { ...child, children: [] };
    }
    const previous = previousByPath.get(child.path);
    if (previous?.type === "dir" && previous.children !== undefined && child.children === undefined) {
      return { ...child, children: previous.children };
    }
    return child;
  });
}

export function setDirectoryChildren(nodes: FileNode[], dirPath: string, children: FileNode[]): FileNode[] {
  if (!dirPath) {
    return mergeShallowChildren(nodes, children);
  }
  let changed = false;
  const next = nodes.map((node) => {
    if (node.type !== "dir") return node;
    if (node.path === dirPath) {
      changed = true;
      const merged = mergeShallowChildren(node.children, children);
      return {
        ...node,
        has_children: merged.length > 0,
        children: merged,
      };
    }
    if (dirPath.startsWith(`${node.path}/`) && node.children?.length) {
      const updatedChildren = setDirectoryChildren(node.children, dirPath, children);
      if (updatedChildren !== node.children) {
        changed = true;
        return { ...node, children: updatedChildren };
      }
    }
    return node;
  });
  return changed ? next : nodes;
}

export function applyDirectorySnapshots(
  rootNodes: FileNode[],
  snapshots: ReadonlyMap<string, FileNode[]>,
): FileNode[] {
  const orderedEntries = Array.from(snapshots.entries()).sort(
    ([pathA], [pathB]) => pathA.split("/").length - pathB.split("/").length,
  );
  let current = rootNodes;
  for (const [dirPath, children] of orderedEntries) {
    if (!dirPath) continue;
    current = setDirectoryChildren(current, dirPath, children);
  }
  return current;
}

export function pruneDeletedPaths(paths: Iterable<string>, deletedPath: string): Set<string> {
  const normalized = deletedPath.trim().replace(/^\/+|\/+$/g, "");
  const next = new Set<string>();
  for (const item of paths) {
    if (item === normalized || item.startsWith(`${normalized}/`)) continue;
    next.add(item);
  }
  return next;
}
