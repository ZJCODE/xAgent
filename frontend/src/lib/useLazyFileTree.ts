import { useCallback, useEffect, useRef, useState } from "react";
import { useAgentSession } from "../context/AgentSessionContext";
import type { FileNode } from "../types";
import {
  ancestorDirectoryPaths,
  findNodeByPath,
  pruneDeletedPaths,
  setDirectoryChildren,
} from "./lazyTree";

export function useLazyFileTree(getTree: (options: { path: string; depth: number }) => Promise<{ tree: FileNode[] }>) {
  const fetchDirectory = useCallback(async (path: string) => {
    const response = await getTree({ path, depth: 1 });
    return response.tree || [];
  }, [getTree]);
  const { loading: sessionLoading, selectedAgent } = useAgentSession();
  const [tree, setTree] = useState<FileNode[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [expandedPaths, setExpandedPaths] = useState<Set<string>>(() => new Set());
  const [loadingPaths, setLoadingPaths] = useState<Set<string>>(() => new Set());

  const treeRef = useRef<FileNode[]>(tree);
  treeRef.current = tree;
  const expandedRef = useRef<Set<string>>(expandedPaths);
  expandedRef.current = expandedPaths;
  const inFlightRef = useRef<Map<string, Promise<FileNode[]>>>(new Map());

  const loadSingleDirectory = useCallback(
    (dirPath: string): Promise<FileNode[]> => {
      const existing = inFlightRef.current.get(dirPath);
      if (existing) return existing;

      setLoadingPaths((prev) => {
        if (prev.has(dirPath)) return prev;
        const next = new Set(prev);
        next.add(dirPath);
        return next;
      });

      const request = fetchDirectory(dirPath).finally(() => {
        inFlightRef.current.delete(dirPath);
        setLoadingPaths((prev) => {
          if (!prev.has(dirPath)) return prev;
          const next = new Set(prev);
          next.delete(dirPath);
          return next;
        });
      });

      inFlightRef.current.set(dirPath, request);
      return request;
    },
    [fetchDirectory],
  );

  const reload = useCallback(
    async (options?: { ensureExpanded?: string[]; pruneDeleted?: string; silent?: boolean }) => {
      if (!options?.silent) {
        setLoading(true);
      }
      setError("");

      let targetExpanded = new Set(expandedRef.current);
      if (options?.pruneDeleted) {
        targetExpanded = pruneDeletedPaths(targetExpanded, options.pruneDeleted);
      }
      if (options?.ensureExpanded?.length) {
        for (const dirPath of options.ensureExpanded) {
          if (dirPath) targetExpanded.add(dirPath);
        }
      }

      try {
        let workingTree = await fetchDirectory("");
        const validExpanded = new Set<string>();

        if (targetExpanded.size > 0) {
          const pathsByDepth = new Map<number, string[]>();
          for (const dirPath of targetExpanded) {
            const depth = dirPath.split("/").length;
            const group = pathsByDepth.get(depth) || [];
            group.push(dirPath);
            pathsByDepth.set(depth, group);
          }
          const depths = Array.from(pathsByDepth.keys()).sort((a, b) => a - b);
          for (const depth of depths) {
            const group = pathsByDepth.get(depth) || [];
            const toFetch: string[] = [];
            for (const dirPath of group) {
              const node = findNodeByPath(workingTree, dirPath);
              if (!node || node.type !== "dir") continue;
              if (node.has_children === false) {
                validExpanded.add(dirPath);
                continue;
              }
              toFetch.push(dirPath);
            }
            if (!toFetch.length) continue;
            const results = await Promise.all(
              toFetch.map(async (dirPath) => {
                try {
                  const children = await fetchDirectory(dirPath);
                  return { dirPath, children };
                } catch {
                  return null;
                }
              }),
            );
            for (const item of results) {
              if (!item) continue;
              workingTree = setDirectoryChildren(workingTree, item.dirPath, item.children);
              validExpanded.add(item.dirPath);
            }
          }
        }

        setExpandedPaths(validExpanded);
        setTree(workingTree);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (!options?.silent) {
          setLoading(false);
        }
      }
    },
    [fetchDirectory],
  );

  useEffect(() => {
    if (sessionLoading) return;
    if (!selectedAgent) {
      setTree([]);
      setLoading(false);
      return;
    }
    void reload();
  }, [reload, selectedAgent, sessionLoading]);

  const toggleDirectory = useCallback(
    async (node: FileNode) => {
      if (node.type !== "dir") return;
      const dirPath = node.path;

      if (expandedRef.current.has(dirPath)) {
        setExpandedPaths((prev) => {
          const next = new Set(prev);
          next.delete(dirPath);
          return next;
        });
        return;
      }

      setExpandedPaths((prev) => {
        const next = new Set(prev);
        next.add(dirPath);
        return next;
      });

      const currentNode = findNodeByPath(treeRef.current, dirPath) ?? node;
      if (currentNode.children !== undefined) return;

      setError("");
      try {
        const children = await loadSingleDirectory(dirPath);
        setTree((prev) => setDirectoryChildren(prev, dirPath, children));
      } catch (err) {
        setExpandedPaths((prev) => {
          const next = new Set(prev);
          next.delete(dirPath);
          return next;
        });
        setError(err instanceof Error ? err.message : String(err));
      }
    },
    [loadSingleDirectory],
  );

  const revealPath = useCallback(
    async (filePath: string) => {
      const ancestors = ancestorDirectoryPaths(filePath);
      if (!ancestors.length) return;

      setExpandedPaths((prev) => {
        const next = new Set(prev);
        for (const dirPath of ancestors) next.add(dirPath);
        return next;
      });

      let workingTree = treeRef.current;
      for (const dirPath of ancestors) {
        const existing = findNodeByPath(workingTree, dirPath);
        if (existing?.children !== undefined) continue;
        try {
          const children = await loadSingleDirectory(dirPath);
          workingTree = setDirectoryChildren(workingTree, dirPath, children);
          setTree(workingTree);
        } catch {
          break;
        }
      }
    },
    [loadSingleDirectory],
  );

  return {
    tree,
    loading,
    error,
    setError,
    expandedPaths,
    loadingPaths,
    reload,
    toggleDirectory,
    revealPath,
  };
}
