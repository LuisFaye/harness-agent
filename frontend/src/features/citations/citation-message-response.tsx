import { Collapsible } from "@base-ui/react/collapsible";
import { Check, ChevronDown, Copy, ExternalLink, Globe, SearchCheck } from "lucide-react";
import {
  Children,
  createContext,
  isValidElement,
  useContext,
  useId,
  useMemo,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type ReactNode,
} from "react";
import type { Components } from "streamdown";

import { MessageResponse } from "@/components/ai-elements/message-response";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type {
  CitationBundle,
  CitationChunk,
  CitationSource,
  CitationSupport,
} from "@/lib/stream/schemas";
import { cn } from "@/lib/utils";

interface CitationMessageResponseProps {
  children: string;
  citationBundle: CitationBundle | null;
  className?: string;
  settled?: boolean;
  streaming?: boolean;
}

interface CitationReference {
  number: number;
  source: CitationSource;
  chunks: CitationChunk[];
  support: CitationSupport;
}

const CitationReferencesContext = createContext<Map<string, CitationReference[]>>(new Map());

const CITATION_COMPONENTS: Components = {
  p: CitedParagraph,
  li: CitedListItem,
};

const LEVEL_META: Record<CitationSource["content_level"], { label: string; className: string }> = {
  metadata: {
    label: "仅来源信息",
    className: "border-muted-foreground/20 bg-muted text-muted-foreground",
  },
  snippet: {
    label: "搜索摘要",
    className: "border-warning/25 bg-warning/10 text-warning",
  },
  passage: {
    label: "已读取正文",
    className: "border-success/25 bg-success/10 text-success",
  },
  fulltext: {
    label: "完整内容",
    className: "border-success/25 bg-success/10 text-success",
  },
};

const ROLE_LABELS: Record<CitationSource["source_role"], string> = {
  primary: "一手来源",
  secondary: "二手来源",
  unknown: "来源属性未判定",
};

export function CitationMessageResponse({
  children,
  citationBundle,
  className,
  settled = false,
  streaming = false,
}: CitationMessageResponseProps) {
  const view = useMemo(() => buildCitationView(citationBundle), [citationBundle]);
  const sourceListLabelId = useId();

  return (
    <CitationReferencesContext.Provider value={view.referencesByQuote}>
      <>
        <MessageResponse
          components={CITATION_COMPONENTS}
          settled={settled}
          streaming={streaming}
          {...(className ? { className } : {})}
        >
          {children}
        </MessageResponse>
        {view.orderedSources.length ? (
          <CitationSourceList labelId={sourceListLabelId} sources={view.orderedSources} />
        ) : null}
      </>
    </CitationReferencesContext.Provider>
  );
}

function CitedParagraph({
  children,
  node: _node,
  ...props
}: ComponentPropsWithoutRef<"p"> & { node?: unknown }) {
  const referencesByQuote = useContext(CitationReferencesContext);
  return (
    <p {...props}>
      {children}
      <BlockCitations childrenNode={children} referencesByQuote={referencesByQuote} />
    </p>
  );
}

function CitedListItem({
  children,
  node,
  ...props
}: ComponentPropsWithoutRef<"li"> & { node?: unknown }) {
  const referencesByQuote = useContext(CitationReferencesContext);
  // 宽松列表的 li 在 AST 里会包含 p 子节点，但 React children 里拿不到稳定的 p 标记。
  // 直接读 markdown 节点，避免 li 与内部段落重复挂角标。
  const nestedBlock = listItemHasBlockChild(node);
  return (
    <li {...props}>
      {children}
      {nestedBlock ? null : (
        <BlockCitations childrenNode={children} referencesByQuote={referencesByQuote} />
      )}
    </li>
  );
}

function BlockCitations({
  childrenNode,
  referencesByQuote,
}: {
  childrenNode: ReactNode;
  referencesByQuote: Map<string, CitationReference[]>;
}) {
  const quote = normalizeText(nodeText(childrenNode));
  const references = referencesByQuote.get(quote) ?? [];
  return references.length ? <CitationBadges references={references} /> : null;
}

const LIST_ITEM_BLOCK_TAGS = new Set(["p", "blockquote", "pre", "div", "table", "ul", "ol"]);

function listItemHasBlockChild(node: unknown): boolean {
  if (!node || typeof node !== "object" || !("children" in node)) {
    return false;
  }
  const children = (node as { children?: unknown[] }).children ?? [];
  return children.some((child) => {
    if (!child || typeof child !== "object" || !("type" in child)) {
      return false;
    }
    if (child.type !== "element" || !("tagName" in child)) {
      return false;
    }
    const tagName = String((child as { tagName?: string }).tagName ?? "").toLowerCase();
    return LIST_ITEM_BLOCK_TAGS.has(tagName);
  });
}

function CitationBadges({ references }: { references: CitationReference[] }) {
  return (
    <span
      aria-label="本段引用来源"
      className="ml-1.5 inline-flex items-center align-baseline gap-1 whitespace-nowrap"
      role="group"
    >
      {references.map((reference) => (
        <CitationBadge key={`${reference.support.support_id}:${reference.source.source_id}`} reference={reference} />
      ))}
    </span>
  );
}

function CitationBadge({ reference }: { reference: CitationReference }) {
  const { source, number, chunks } = reference;
  const level = LEVEL_META[source.content_level];
  const triggerRef = useRef<HTMLButtonElement>(null);
  const [copied, setCopied] = useState(false);

  const fullQuoteText = chunks.map((c) => c.text).filter(Boolean).join("\n\n");

  const handleCopyQuote = async () => {
    if (!fullQuoteText) return;
    try {
      await navigator.clipboard.writeText(fullQuoteText);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // 剪贴板不可用时静默忽略
    }
  };

  return (
    <Popover
      onOpenChange={(open) => {
        if (!open) {
          window.requestAnimationFrame(() => triggerRef.current?.focus());
        }
      }}
    >
      <PopoverTrigger
        aria-label={`查看来源 ${number}：${source.title}`}
        className={cn(
          "relative inline-flex h-[18px] min-w-[18px] cursor-pointer items-center justify-center rounded-full px-1.5 align-baseline text-[10.5px] font-medium tracking-tight outline-none transition-all duration-150 select-none",
          "border border-border/70 bg-muted/65 text-muted-foreground hover:border-primary/45 hover:bg-primary-soft hover:text-primary hover:shadow-2xs",
          "focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1",
        )}
        ref={triggerRef}
      >
        <span className="font-mono leading-none">{number}</span>
      </PopoverTrigger>
      <PopoverContent align="center" className="w-[min(295px,calc(100vw-2rem))] overflow-hidden rounded-xl border border-border/80 bg-popover/95 p-0 shadow-elevated backdrop-blur-md" side="top">
        <div className="border-b border-border/50 bg-muted/20 px-3 py-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-1.5 text-[10.5px] font-medium text-muted-foreground">
              <Globe aria-hidden="true" className="size-3 shrink-0 text-primary/75" />
              <span className="truncate">{source.domain || "外部参考"}</span>
            </div>
            <span className={cn("shrink-0 rounded-full border px-1.5 py-0.2 text-[9.5px] font-medium leading-none", level.className)}>
              {level.label}
            </span>
          </div>
          <p className="mt-1 line-clamp-1 text-xs font-semibold leading-tight text-foreground" title={source.title}>
            {source.title}
          </p>
        </div>
        <div className="space-y-2 p-2.5">
          {fullQuoteText ? (
            <div className="group/quote relative rounded-lg border border-border/40 bg-muted/30 p-2">
              <blockquote className="max-h-24 overflow-y-auto pr-5 text-[11px] leading-relaxed text-muted-foreground font-sans">
                {fullQuoteText}
              </blockquote>
              <Button
                aria-label={copied ? "已复制引文" : "复制引文"}
                className="absolute right-1.5 top-1.5 size-5 rounded-md bg-background/80 text-muted-foreground shadow-2xs backdrop-blur-sm hover:text-foreground opacity-80 hover:opacity-100 transition-opacity"
                onClick={handleCopyQuote}
                size="icon-xs"
                title={copied ? "已复制" : "复制引文"}
                type="button"
                variant="ghost"
              >
                {copied ? <Check className="size-2.5 text-success" /> : <Copy className="size-2.5" />}
              </Button>
            </div>
          ) : null}
          <div className="flex items-center justify-between gap-2 pt-0.5 text-[10.5px] text-muted-foreground/80">
            <div className="flex min-w-0 items-center gap-1.5 truncate">
              <span>{ROLE_LABELS[source.source_role]}</span>
              <span aria-hidden="true" className="opacity-40">·</span>
              <time dateTime={source.retrieved_at}>{formatRetrievedAt(source.retrieved_at)}</time>
            </div>
            {source.url ? (
              <a
                className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md border border-border/70 bg-background px-2 text-[10.5px] font-medium text-foreground transition-colors hover:border-primary/40 hover:bg-primary-soft hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                href={source.url}
                rel="noreferrer noopener"
                target="_blank"
              >
                <span>访问</span>
                <ExternalLink aria-hidden="true" className="size-2.5" />
              </a>
            ) : null}
          </div>
        </div>
      </PopoverContent>
    </Popover>
  );
}

function CitationSourceList({
  labelId,
  sources,
}: {
  labelId: string;
  sources: Array<{ number: number; source: CitationSource }>;
}) {
  return (
    <Collapsible.Root className="group/sources mt-4 border-t border-border/60 pt-2">
      <Collapsible.Trigger
        className={cn(
          "flex min-h-9 w-full items-center gap-2 rounded-xl px-2 text-left text-xs font-medium outline-none transition-colors",
          "text-muted-foreground hover:bg-muted/50 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring",
        )}
      >
        <SearchCheck aria-hidden="true" className="size-3.5 shrink-0 text-primary" />
        <span className="min-w-0 flex-1 font-semibold text-foreground/90" id={labelId}>
          本次回答参考来源
        </span>
        <span className="rounded-full bg-primary-soft px-2 py-0.5 text-[10.5px] font-medium text-primary">
          {sources.length}
        </span>
        <ChevronDown
          aria-hidden="true"
          className="size-3.5 shrink-0 opacity-60 transition-transform duration-200 group-data-[open]/sources:rotate-180 motion-reduce:transition-none"
        />
      </Collapsible.Trigger>
      <Collapsible.Panel>
        <ol aria-labelledby={labelId} className="grid gap-2 px-1 pb-1 pt-2 sm:grid-cols-2">
          {sources.map(({ number, source }) => {
            const level = LEVEL_META[source.content_level];
            return (
              <li className="min-w-0" key={source.source_id}>
                <a
                  className="group flex min-h-12 items-start gap-2.5 rounded-xl border border-border/70 bg-card/85 p-2.5 transition-all duration-150 hover:-translate-y-0.5 hover:border-primary/40 hover:bg-muted/40 hover:shadow-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  href={source.url}
                  rel="noreferrer noopener"
                  target="_blank"
                >
                  <span className={cn(
                    "grid size-5.5 shrink-0 place-items-center rounded-lg border text-[10.5px] font-semibold transition-colors group-hover:border-primary/40 group-hover:bg-primary-soft group-hover:text-primary",
                    level.className
                  )}>
                    {number}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="line-clamp-1 block text-xs font-semibold leading-tight text-foreground transition-colors group-hover:text-primary" title={source.title}>
                      {source.title}
                    </span>
                    <span className="mt-1 flex items-center gap-1.5 text-[10.5px] text-muted-foreground">
                      <span className="truncate">{source.domain}</span>
                      <span aria-hidden="true" className="opacity-40">·</span>
                      <span className="shrink-0">{level.label}</span>
                    </span>
                  </span>
                  <ExternalLink aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground/60 transition-colors group-hover:text-primary" />
                </a>
              </li>
            );
          })}
        </ol>
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}

function buildCitationView(bundle: CitationBundle | null) {
  const sourceById = new Map((bundle?.sources ?? []).map((source) => [source.source_id, source]));
  const chunkById = new Map((bundle?.chunks ?? []).map((chunk) => [chunk.chunk_id, chunk]));
  const numberBySource = new Map<string, number>();
  const orderedSources: Array<{ number: number; source: CitationSource }> = [];
  const referencesByQuote = new Map<string, CitationReference[]>();
  const ambiguousQuotes = new Set<string>();
  if (!bundle || bundle.status === "unavailable") {
    return { orderedSources, referencesByQuote };
  }
  for (const support of bundle.supports) {
    if (support.support_status === "unsupported") {
      continue;
    }
    const references: CitationReference[] = [];
    const chunksBySource = new Map<string, CitationChunk[]>();
    for (const chunkId of support.chunk_ids) {
      const chunk = chunkById.get(chunkId);
      if (!chunk || !sourceById.has(chunk.source_id)) {
        continue;
      }
      chunksBySource.set(chunk.source_id, [...(chunksBySource.get(chunk.source_id) ?? []), chunk]);
    }
    for (const [sourceId, chunks] of chunksBySource) {
      const source = sourceById.get(sourceId);
      if (!source) {
        continue;
      }
      let number = numberBySource.get(sourceId);
      if (!number) {
        number = numberBySource.size + 1;
        numberBySource.set(sourceId, number);
        orderedSources.push({ number, source });
      }
      references.push({ number, source, chunks, support });
    }
    if (references.length) {
      const quote = normalizeText(support.answer_quote);
      if (referencesByQuote.has(quote)) {
        // 两个回答块文本完全相同时，仅靠渲染后的文本无法区分它们。此时保留底部
        // 来源汇总但移除行内角标，遵循“允许少引，不允许错引”的产品原则。
        referencesByQuote.delete(quote);
        ambiguousQuotes.add(quote);
      } else if (!ambiguousQuotes.has(quote)) {
        referencesByQuote.set(quote, references);
      }
    }
  }
  return { orderedSources, referencesByQuote };
}

function nodeText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") {
    return String(node);
  }
  return Children.toArray(node).map((child) => {
    if (typeof child === "string" || typeof child === "number") {
      return String(child);
    }
    if (isValidElement<{ children?: ReactNode }>(child)) {
      return nodeText(child.props.children);
    }
    return "";
  }).join("");
}

function normalizeText(value: string): string {
  return value.replace(/\s+/g, " ").trim();
}

function formatRetrievedAt(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "检索时间未知";
  }
  return `检索于 ${new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date)}`;
}
