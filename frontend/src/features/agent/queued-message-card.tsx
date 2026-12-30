import { Clock3, Paperclip, Pencil, X } from "lucide-react";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import type { QueuedMessage } from "./use-agent-workspace";

export function QueuedMessageCard({
  message,
  onCancel,
  onEdit,
  onEditingChange,
}: {
  message: QueuedMessage;
  onCancel: () => void;
  onEdit: (query: string) => void;
  onEditingChange: (editing: boolean) => void;
}) {
  const [text, setText] = useState(message.query);

  useEffect(() => {
    setText(message.query);
  }, [message.query]);

  if (message.editing) {
    return (
      <div
        aria-label="编辑排队消息"
        className="composer-queued-message mx-1 my-1 border-b border-border/60 pb-2.5 pt-1 space-y-2"
      >
        <div className="flex items-center justify-between text-xs">
          <span className="flex items-center gap-1.5 font-medium text-primary">
            <Clock3 className="size-3.5" />
            修改排队消息
          </span>
          {message.attachments.length ? (
            <span className="flex items-center gap-1 text-[11px] text-muted-foreground">
              <Paperclip className="size-3" /> 保留 {message.attachments.length} 个附件
            </span>
          ) : null}
        </div>
        <label className="sr-only" htmlFor="queued-message-text">
          排队消息内容
        </label>
        <textarea
          autoFocus
          className="min-h-16 w-full resize-none rounded-xl border border-border/80 bg-background/80 p-2 text-xs leading-relaxed outline-none focus:border-ring focus:ring-1 focus:ring-ring/20"
          id="queued-message-text"
          onChange={(event) => setText(event.target.value)}
          placeholder="编辑排队问题…"
          value={text}
        />
        <div className="flex items-center justify-end gap-1.5">
          <Button
            className="h-6.5 rounded-lg px-2 text-xs"
            onClick={() => onEditingChange(false)}
            size="sm"
            type="button"
            variant="ghost"
          >
            放弃
          </Button>
          <Button
            className="h-6.5 rounded-lg px-3 text-xs font-medium"
            disabled={!text.trim() && !message.attachments.length}
            onClick={() => onEdit(text)}
            size="sm"
            type="button"
          >
            保存排队
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div
      aria-label="排队消息"
      aria-live="polite"
      className="composer-queued-message mx-0.5 mb-2 flex min-w-0 items-center justify-between gap-2 rounded-xl border border-primary/15 bg-primary-soft/60 px-3 py-1.5 text-xs transition-colors"
    >
      <div className="flex min-w-0 flex-1 items-center gap-2">
        <span className="size-1.5 rounded-full bg-primary animate-pulse" />
        <span className="shrink-0 font-medium text-primary">排队中</span>
        <span
          className="min-w-0 flex-1 truncate text-foreground/80 font-normal"
          title={message.query || "仅发送附件"}
        >
          {message.query || "仅发送附件"}
        </span>
        {message.attachments.length ? (
          <span
            aria-label={`${message.attachments.length} 个附件`}
            className="flex shrink-0 items-center gap-1 rounded bg-muted/60 px-1.5 py-0.2 text-[10px] text-muted-foreground"
          >
            <Paperclip aria-hidden="true" className="size-2.5" />
            {message.attachments.length}
          </span>
        ) : null}
      </div>
      <div className="flex shrink-0 items-center gap-1">
        <Button
          aria-label="编辑排队消息"
          className="h-6 rounded px-1.5 text-xs text-muted-foreground hover:text-foreground"
          onClick={() => {
            setText(message.query);
            onEditingChange(true);
          }}
          size="sm"
          type="button"
          variant="ghost"
        >
          <Pencil aria-hidden="true" className="size-3 mr-1" />
          编辑
        </Button>
        <Button
          aria-label="取消排队消息"
          className="h-6 rounded px-1.5 text-xs text-muted-foreground hover:text-destructive"
          onClick={onCancel}
          size="sm"
          type="button"
          variant="ghost"
        >
          <X aria-hidden="true" className="size-3 mr-0.5" />
          撤销
        </Button>
      </div>
    </div>
  );
}
