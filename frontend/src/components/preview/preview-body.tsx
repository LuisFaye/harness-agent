import { Check, Code2, Copy, Eye } from "lucide-react";
import { lazy, Suspense, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

import type { PreviewItem } from "./preview-types";

const MessageResponse = lazy(async () => ({
  default: (await import("@/components/ai-elements/message-response")).MessageResponse,
}));

export function PreviewBody({ item }: { item: PreviewItem }) {
  if (item.kind === "image") {
    return <ImagePreview item={item} />;
  }
  if (item.kind === "pdf") {
    return (
      <div className="h-full w-full p-2">
        <iframe
          className="h-full w-full rounded-lg border border-border/70 bg-white"
          src={item.src}
          title={`PDF 预览：${item.title}`}
        />
      </div>
    );
  }
  if (item.kind === "docx") {
    return (
      <div className="h-full overflow-auto p-2">
        <DocxPreview href={item.src} />
      </div>
    );
  }
  if (item.kind === "markdown" || item.kind === "text" || item.kind === "html") {
    return (
      <TextPreview
        href={item.src}
        html={item.kind === "html"}
        markdown={item.kind === "markdown"}
        title={item.title}
      />
    );
  }
  return (
    <div className="p-4">
      <p className="text-sm text-muted-foreground" role="status">
        暂不支持在浏览器中预览此格式，请下载后打开。
      </p>
    </div>
  );
}

function ImagePreview({ item }: { item: PreviewItem }) {
  const [zoomed, setZoomed] = useState(false);

  useEffect(() => {
    setZoomed(false);
  }, [item.id, item.src]);

  return (
    <div className="flex h-full min-h-0 items-center justify-center overflow-auto bg-muted/20 p-2">
      <img
        alt={item.title}
        className={cn(
          "transition-transform duration-150",
          zoomed
            ? "max-w-none cursor-zoom-out"
            : "max-h-full max-w-full cursor-zoom-in object-contain",
        )}
        onClick={() => setZoomed((value) => !value)}
        src={item.src}
        title={zoomed ? "点击适应窗口" : "点击查看原始尺寸"}
      />
    </div>
  );
}

function TextPreview({
  href,
  markdown,
  html,
  title,
}: {
  href: string;
  markdown: boolean;
  html: boolean;
  title: string;
}) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showSource, setShowSource] = useState(false);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setText(null);
    setError(null);
    setShowSource(false);
    setCopied(false);
    void fetch(href, { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) {
          throw new Error("预览加载失败");
        }
        return response.text();
      })
      .then(setText)
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === "AbortError") {
          return;
        }
        setError(cause instanceof Error ? cause.message : "预览加载失败");
      });
    return () => controller.abort();
  }, [href]);

  async function handleCopy() {
    if (text === null) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // 忽略剪贴板不可用异常
    }
  }

  if (error) {
    return (
      <div className="p-4">
        <p className="rounded-xl border border-destructive/25 bg-destructive/6 px-3.5 py-2.5 text-sm text-destructive" role="alert">
          {error}，请下载后打开。
        </p>
      </div>
    );
  }
  if (text === null) {
    return (
      <div className="p-4">
        <p className="text-sm text-muted-foreground" role="status">
          正在加载预览…
        </p>
      </div>
    );
  }

  const canToggleSource = markdown || html;
  const toolbar = (
    <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/50 px-4 py-1.5 text-xs">
      <div className="flex items-center gap-1">
        {canToggleSource ? (
          <>
            <button
              aria-pressed={!showSource}
              className={cn(
                "inline-flex h-6.5 items-center gap-1 rounded-lg px-2 text-[11px] font-medium transition-colors",
                !showSource
                  ? "bg-primary-soft text-primary"
                  : "text-muted-foreground hover:bg-muted/70 hover:text-foreground",
              )}
              onClick={() => setShowSource(false)}
              type="button"
            >
              <Eye aria-hidden="true" className="size-3" />
              预览
            </button>
            <button
              aria-pressed={showSource}
              className={cn(
                "inline-flex h-6.5 items-center gap-1 rounded-lg px-2 text-[11px] font-medium transition-colors",
                showSource
                  ? "bg-primary-soft text-primary"
                  : "text-muted-foreground hover:bg-muted/70 hover:text-foreground",
              )}
              onClick={() => setShowSource(true)}
              type="button"
            >
              <Code2 aria-hidden="true" className="size-3" />
              源码
            </button>
          </>
        ) : (
          <span className="text-[11px] text-muted-foreground">纯文本内容</span>
        )}
      </div>
      <Button
        aria-label={copied ? "已复制内容" : "复制全文"}
        className="h-6.5 gap-1 rounded-lg px-2 text-[11px] text-muted-foreground hover:text-foreground"
        onClick={() => void handleCopy()}
        size="xs"
        type="button"
        variant="ghost"
      >
        {copied ? <Check aria-hidden="true" className="size-3 text-emerald-600" /> : <Copy aria-hidden="true" className="size-3" />}
        {copied ? "已复制" : "复制"}
      </Button>
    </div>
  );

  if (html && !showSource) {
    // 使用无权限沙箱保留 CSS/SVG 动画；禁止脚本、表单、外部资源和访问工作台身份。
    const policy = "default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; base-uri 'none'; form-action 'none'";
    return (
      <div className="flex h-full min-h-0 flex-col">
        {toolbar}
        <div className="min-h-0 flex-1 p-2">
          <iframe
            className="h-full w-full rounded-lg border border-border/70 bg-white"
            referrerPolicy="no-referrer"
            sandbox=""
            srcDoc={`<meta http-equiv="Content-Security-Policy" content="${policy}">${text}`}
            title={`HTML/SVG 预览：${title}`}
          />
        </div>
      </div>
    );
  }

  if (markdown && !showSource) {
    return (
      <div className="flex h-full min-h-0 flex-col">
        {toolbar}
        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3.5">
          <Suspense fallback={<p className="text-sm text-muted-foreground">正在渲染…</p>}>
            <MessageResponse>{text}</MessageResponse>
          </Suspense>
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      {toolbar}
      <div className="min-h-0 flex-1 overflow-auto p-3.5">
        <pre className="min-h-full overflow-auto whitespace-pre-wrap break-words rounded-xl border border-border/60 bg-muted/35 p-3.5 font-mono text-xs leading-relaxed text-foreground">
          {text}
        </pre>
      </div>
    </div>
  );
}

function DocxPreview({ href }: { href: string }) {
  const hostRef = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) {
      return;
    }
    const controller = new AbortController();
    host.replaceChildren();
    setError(null);
    setLoading(true);
    void (async () => {
      try {
        const response = await fetch(href, { signal: controller.signal });
        if (!response.ok) {
          throw new Error("预览加载失败");
        }
        const buffer = await response.arrayBuffer();
        const { renderAsync } = await import("docx-preview");
        if (controller.signal.aborted || !hostRef.current) {
          return;
        }
        await renderAsync(buffer, hostRef.current, undefined, {
          inWrapper: true,
          breakPages: true,
          ignoreHeight: true,
          className: "docx",
        });
        setLoading(false);
      } catch (cause) {
        if (cause instanceof DOMException && cause.name === "AbortError") {
          return;
        }
        setLoading(false);
        setError(cause instanceof Error ? cause.message : "预览加载失败");
      }
    })();
    return () => controller.abort();
  }, [href]);

  return (
    <div className="grid gap-2">
      {loading && !error ? (
        <p className="text-sm text-muted-foreground" role="status">
          正在渲染 Word 预览…
        </p>
      ) : null}
      {error ? (
        <p className="rounded-xl border border-destructive/25 bg-destructive/6 px-3.5 py-2.5 text-sm text-destructive" role="alert">
          {error}，请下载后用 Word 打开。
        </p>
      ) : null}
      <div
        className="docx-preview-host overflow-auto rounded-xl border border-border/70 bg-white text-black [&_.docx-wrapper]:bg-white [&_.docx-wrapper]:shadow-none"
        ref={hostRef}
        style={{ fontFamily: '"Noto Serif SC", "Source Han Serif SC", SimSun, serif' }}
      />
    </div>
  );
}
