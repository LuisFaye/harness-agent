import {
  createContext,
  type PropsWithChildren,
  useCallback,
  useContext,
  useMemo,
  useState,
} from "react";

import type { PreviewItem } from "./preview-types";

export interface PreviewSidebarContextValue {
  activeItem: PreviewItem | null;
  openPreview: (item: PreviewItem) => void;
  closePreview: () => void;
  /** True when a route-level container (e.g. AgentPage) hosts the preview inside its integrated right sidebar. */
  hasCustomHost: boolean;
  registerHost: () => () => void;
}

const PreviewSidebarContext = createContext<PreviewSidebarContextValue | null>(null);

export function PreviewSidebarProvider({ children }: PropsWithChildren) {
  const [activeItem, setActiveItem] = useState<PreviewItem | null>(null);
  const [hostCount, setHostCount] = useState(0);

  const openPreview = useCallback((item: PreviewItem) => {
    // 总是创建新引用，确保在同一文件再次点击预览时能重新切回预览页签。
    setActiveItem({ ...item });
  }, []);

  const closePreview = useCallback(() => {
    setActiveItem(null);
  }, []);

  const registerHost = useCallback(() => {
    setHostCount((count) => count + 1);
    return () => {
      setHostCount((count) => Math.max(0, count - 1));
    };
  }, []);

  const value = useMemo<PreviewSidebarContextValue>(
    () => ({
      activeItem,
      openPreview,
      closePreview,
      hasCustomHost: hostCount > 0,
      registerHost,
    }),
    [activeItem, openPreview, closePreview, hostCount, registerHost],
  );

  return (
    <PreviewSidebarContext.Provider value={value}>
      {children}
    </PreviewSidebarContext.Provider>
  );
}

/** Ensures a PreviewSidebarProvider exists (no-op if already inside one). */
export function EnsurePreviewSidebarProvider({ children }: PropsWithChildren) {
  const existing = useContext(PreviewSidebarContext);
  if (existing) {
    return <>{children}</>;
  }
  return <PreviewSidebarProvider>{children}</PreviewSidebarProvider>;
}

export function useOptionalPreviewSidebar(): PreviewSidebarContextValue | null {
  return useContext(PreviewSidebarContext);
}

export function usePreviewSidebar(): PreviewSidebarContextValue {
  const context = useContext(PreviewSidebarContext);
  if (!context) {
    throw new Error("usePreviewSidebar must be used within PreviewSidebarProvider");
  }
  return context;
}
