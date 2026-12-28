import "./conversation.css";

import {
  ArrowUp,
  Clock3,
  FileText,
  LoaderCircle,
  Paperclip,
  RotateCcw,
  Square,
  Upload,
  X,
} from "lucide-react";
import {
  type ChangeEvent,
  type ClipboardEvent,
  type DragEvent,
  type FormEvent,
  type KeyboardEvent,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";

import {
  PromptInput,
  PromptInputBody,
  PromptInputButton,
  PromptInputFooter,
  PromptInputTextarea,
  PromptInputTools,
} from "@/components/ai-elements/prompt-input";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/features/auth/auth-provider";
import type { RunUsage } from "@/lib/api/schemas";
import { cn } from "@/lib/utils";

import { isImageFile } from "./attachment-preview";
import { ContextUsageDialog } from "./context-usage-dialog";
import { QueuedMessageCard } from "./queued-message-card";
import { SlashSkillMenu, useSlashSkillMenu } from "./slash-skill-menu";
import type { PendingAttachment, QueuedMessage } from "./use-agent-workspace";

interface AgentComposerProps {
  variant?: "welcome" | "dock";
  suggestedPrompt?: { text: string; revision: number } | null;
  sessionId: string;
  pendingAttachments: PendingAttachment[];
  executionPreference?: "auto" | "single" | "team";
  teamCollaborationAvailable?: boolean;
  teamDisabledReason?: string | null;
  onExecutionPreferenceChange?: (pref: "auto" | "single" | "team") => void;
  contextObservation?: Record<string, unknown> | null;
  latestRunUsage?: RunUsage | null;
  queuedMessage?: QueuedMessage | null;
  isRunning: boolean;
  isUploading: boolean;
  isStopping?: boolean;
  uploadNotice?: string | null;
  waitingConfirmation?: boolean;
  onConfirm?: () => void;
  onCancelConfirmation?: () => void;
  onRetryAttachment?: (localId: string) => Promise<void>;
  onCancelUpload?: (localId: string) => void;
  onQueuedEditingChange?: (editing: boolean) => void;
  onCancelQueued?: () => void;
  onEditQueued?: (query: string) => void;
  onSend: (query: string) => Promise<void>;
  onStop: () => Promise<void>;
  onUpload: (files: File[]) => Promise<void>;
  onRemoveAttachment: (localId: string) => void;
}

export function AgentComposer({
  variant = "dock",
  suggestedPrompt,
  sessionId,
  pendingAttachments,
  executionPreference = "auto",
  teamCollaborationAvailable = true,
  teamDisabledReason = null,
  onExecutionPreferenceChange,
  contextObservation = null,
  latestRunUsage = null,
  queuedMessage = null,
  isRunning,
  isUploading,
  isStopping = false,
  uploadNotice = null,
  waitingConfirmation = false,
  onConfirm,
  onCancelConfirmation,
  onRetryAttachment = async () => {},
  onCancelUpload = () => {},
  onQueuedEditingChange = () => {},
  onCancelQueued = () => {},
  onEditQueued = () => {},
  onSend,
  onStop,
  onUpload,
  onRemoveAttachment,
}: AgentComposerProps) {
  const { user } = useAuth();
  const [draft, setDraft] = useState("");
  const [cursorPosition, setCursorPosition] = useState(0);
  const [isDraggingFiles, setIsDraggingFiles] = useState(false);
  const dragDepthRef = useRef(0);
  const composingRef = useRef(false);
  const consumedSuggestionRef = useRef<number | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const storageKey = `sb-agent-draft:v2:${user!.id}:${sessionId}`;
  const readyAttachmentCount = pendingAttachments.filter(
    (item) => item.attachment?.id && !item.error,
  ).length;
  const hasUnavailableAttachment = pendingAttachments.some((item) => item.uploading || item.error);
  const canSend = Boolean(draft.trim() || readyAttachmentCount) && !hasUnavailableAttachment;
  const isWelcome = variant === "welcome";

  useLayoutEffect(() => {
    try {
      setDraft(window.localStorage.getItem(storageKey) ?? "");
    } catch {
      setDraft("");
    }
    setCursorPosition(0);
  }, [storageKey]);

  // 输入框随内容平滑自动增高，超过 180px 后转为内部滚动
  useLayoutEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) {
      return;
    }
    textarea.style.height = "auto";
    const nextHeight = Math.min(textarea.scrollHeight, 180);
    if (nextHeight > 0) {
      textarea.style.height = `${nextHeight}px`;
    }
  }, [draft]);

  useEffect(() => {
    if (!suggestedPrompt || consumedSuggestionRef.current === suggestedPrompt.revision) return;
    consumedSuggestionRef.current = suggestedPrompt.revision;
    updateDraft(suggestedPrompt.text);
    textareaRef.current?.focus();
  }, [suggestedPrompt, storageKey]);

  function updateDraft(value: string) {
    setDraft(value);
    try {
      window.localStorage.setItem(storageKey, value);
    } catch {
      // 存储不可用时仍允许继续输入和发送。
    }
  }

  function syncCursorPosition() {
    const textarea = textareaRef.current;
    if (!textarea) {
      return;
    }
    setCursorPosition(textarea.selectionStart ?? textarea.value.length);
  }

  function restoreCursorPosition(position: number) {
    window.requestAnimationFrame(() => {
      const textarea = textareaRef.current;
      if (!textarea) {
        return;
      }
      textarea.focus();
      textarea.setSelectionRange(position, position);
      setCursorPosition(position);
    });
  }

  const slashSkillMenu = useSlashSkillMenu({
    cursorPosition,
    draft,
    onCursorRestore: restoreCursorPosition,
    onDraftChange: updateDraft,
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!canSend || queuedMessage) {
      return;
    }
    const query = draft.trim();
    updateDraft("");
    void onSend(query);
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (!composingRef.current && slashSkillMenu.handleKeyDown(event)) {
      return;
    }
    const nativeEvent = event.nativeEvent;
    if (
      event.key === "Enter"
      && !event.shiftKey
      && !composingRef.current
      && !nativeEvent.isComposing
      && nativeEvent.keyCode !== 229
    ) {
      event.preventDefault();
      event.currentTarget.form?.requestSubmit();
    }
  }

  function handlePaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    const imageFiles = extractClipboardImages(event.clipboardData);
    if (!imageFiles.length) {
      return;
    }
    event.preventDefault();
    void onUpload(imageFiles);
  }

  function handleFiles(event: ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.target.files ?? []);
    event.target.value = "";
    void onUpload(files);
  }

  function hasFilePayload(event: DragEvent) {
    return Array.from(event.dataTransfer?.types ?? []).includes("Files");
  }

  function handleDragEnter(event: DragEvent) {
    if (!hasFilePayload(event)) return;
    event.preventDefault();
    dragDepthRef.current += 1;
    setIsDraggingFiles(true);
  }

  function handleDragOver(event: DragEvent) {
    if (!hasFilePayload(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  }

  function handleDragLeave(event: DragEvent) {
    if (!hasFilePayload(event)) return;
    event.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) {
      setIsDraggingFiles(false);
    }
  }

  function handleDrop(event: DragEvent) {
    if (!hasFilePayload(event)) return;
    event.preventDefault();
    dragDepthRef.current = 0;
    setIsDraggingFiles(false);
    const files = Array.from(event.dataTransfer.files ?? []);
    if (files.length) {
      void onUpload(files);
    }
  }

  return (
    <div
      className={cn(
        "conversation-composer shrink-0",
        isWelcome ? "mx-auto w-full pb-2" : "is-dock px-4 pt-1 pb-2.5 sm:px-6",
      )}
    >
      <label className="sr-only" htmlFor="agent-message">
        发送给 SB Agent
      </label>
      <div
        className="relative"
        onDragEnter={handleDragEnter}
        onDragLeave={handleDragLeave}
        onDragOver={handleDragOver}
        onDrop={handleDrop}
      >
        <PromptInput
          className={cn(
            "composer-shadow relative",
            isWelcome ? "rounded-[20px] p-3.5 sm:p-4" : "rounded-[20px] px-3.5 py-2.5",
            isDraggingFiles && "border-primary/60 ring-3 ring-primary/15",
          )}
          onSubmit={submit}
        >
          {isDraggingFiles ? (
            <div
              aria-hidden="true"
              className="pointer-events-none absolute inset-1.5 z-30 flex items-center justify-center gap-2 rounded-[15px] border border-dashed border-primary/50 bg-primary/8 text-xs font-medium text-primary backdrop-blur-xs"
            >
              <Upload className="size-4" />
              <span>释放以上传附件</span>
            </div>
          ) : null}
          {waitingConfirmation ? (
            <div
              className="mx-1 my-1 flex items-center gap-2 border-b border-border/50 pb-1.5 pt-0.5 text-xs text-muted-foreground"
              role="status"
            >
              <span className="size-1.5 shrink-0 rounded-full bg-amber-500 animate-pulse" />
              <span className="truncate">请先在上方对话区确认或取消高风险操作后继续。</span>
            </div>
          ) : null}
          {queuedMessage ? (
            <QueuedMessageCard
              key={queuedMessage.id}
              message={queuedMessage}
              onCancel={onCancelQueued}
              onEdit={onEditQueued}
              onEditingChange={onQueuedEditingChange}
            />
          ) : null}
          {uploadNotice ? <p className="px-2 py-1 text-xs text-warning" role="status">{uploadNotice}</p> : null}
          {pendingAttachments.length ? (
            <div aria-label="待发附件" className="composer-attachments flex flex-wrap gap-1.5 px-1 pt-0.5">
              {pendingAttachments.map((item) => {
                const isImage = isImageFile(item.file);
                const label = item.attachment?.filename || item.file.name || "未命名附件";
                const status = item.error
                  ? item.error
                  : item.uploading
                    ? "上传中"
                    : item.attachment?.parse_status === "success"
                      ? "已就绪"
                      : item.attachment?.parse_message || "等待上传";
                return (
                  <div
                    className={cn(
                      "composer-attachment-chip relative flex max-w-full items-center gap-2 rounded-lg border border-border/75 bg-background/80 px-2 py-1 text-left text-xs",
                      item.error && "border-destructive/40 bg-destructive/5",
                    )}
                    key={item.localId}
                  >
                    {isImage && item.previewUrl ? (
                      <img
                        alt=""
                        className="size-7 shrink-0 rounded-md object-cover"
                        src={item.previewUrl}
                      />
                    ) : (
                      <span className="flex size-7 shrink-0 items-center justify-center rounded-md bg-muted/70">
                        <FileText aria-hidden="true" className="size-3.5 text-primary" />
                      </span>
                    )}
                    <span className="min-w-0 flex-1">
                      <strong className="block truncate text-[11.5px] font-medium text-foreground">{label}</strong>
                      <span className="block break-words text-[10.5px] text-muted-foreground" role={item.error ? "alert" : "status"}>{status}</span>
                    </span>
                    <div className="flex shrink-0 items-center gap-0.5">
                      {item.error ? (
                        <Button aria-label={`重试上传 ${label}`} onClick={() => void onRetryAttachment(item.localId)} size="icon-xs" type="button" variant="ghost">
                          <RotateCcw aria-hidden="true" className="size-3" />
                        </Button>
                      ) : null}
                      <Button
                        aria-label={item.uploading ? `取消上传 ${label}` : `移除附件 ${label}`}
                        onClick={() => item.uploading ? onCancelUpload(item.localId) : onRemoveAttachment(item.localId)}
                        size="icon-xs" type="button" variant="ghost"
                      >
                        <X aria-hidden="true" className="size-3" />
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          ) : null}
          {slashSkillMenu.isOpen ? (
            <SlashSkillMenu
              highlightedIndex={slashSkillMenu.highlightedIndex}
              isLoading={slashSkillMenu.isLoading}
              items={slashSkillMenu.items}
              onHighlight={slashSkillMenu.setHighlightedIndex}
              onSelect={slashSkillMenu.insertSkill}
            />
          ) : null}
          <PromptInputBody>
            <PromptInputTextarea
              id="agent-message"
              ref={textareaRef}
              onChange={(event) => {
                updateDraft(event.target.value);
                setCursorPosition(event.target.selectionStart ?? event.target.value.length);
              }}
              onClick={syncCursorPosition}
              onFocus={syncCursorPosition}
              onKeyUp={syncCursorPosition}
              onSelect={syncCursorPosition}
              onCompositionEnd={() => {
                composingRef.current = false;
              }}
              onCompositionStart={() => {
                composingRef.current = true;
              }}
              onKeyDown={handleKeyDown}
              onPaste={handlePaste}
              placeholder={queuedMessage
                ? "可继续起草，排队消息发送后可提交下一条…"
                : isRunning
                  ? "继续输入，按 Enter 排队发送…"
                  : "输入问题，或输入 / 调用技能…"}
              rows={1}
              value={draft}
            />
          </PromptInputBody>
          <PromptInputFooter className="mt-1 min-h-7">
            <PromptInputTools className="min-w-0 flex-1 items-center gap-1">
              <input
                accept=".txt,.md,.csv,.json,.pdf,.docx,.xlsx,.png,.jpg,.jpeg,.webp,.gif,image/*"
                aria-label="选择要上传的附件"
                className="sr-only"
                id="agent-attachments"
                multiple
                onChange={handleFiles}
                ref={fileInputRef}
                type="file"
              />
              <PromptInputButton
                aria-label="添加附件"
                className="size-7 rounded-lg text-muted-foreground hover:bg-muted/60 hover:text-foreground"
                onClick={() => fileInputRef.current?.click()}
                size="icon-sm"
                title="添加附件（支持粘贴截图）"
              >
                {isUploading
                  ? <LoaderCircle aria-hidden="true" className="size-3.5 animate-spin" />
                  : <Paperclip aria-hidden="true" className="size-3.5" />}
              </PromptInputButton>
              <button
                aria-label="插入斜杠技能"
                className="grid size-7 shrink-0 place-items-center rounded-lg font-mono text-xs font-medium text-muted-foreground transition-colors hover:bg-muted/60 hover:text-foreground"
                onClick={() => {
                  const next = draft.endsWith("/") ? draft : `${draft}${draft && !draft.endsWith(" ") ? " " : ""}/`;
                  updateDraft(next);
                  restoreCursorPosition(next.length);
                }}
                title="输入 / 调用技能"
                type="button"
              >
                /
              </button>
              <ContextUsageDialog
                contextObservation={contextObservation}
                usage={latestRunUsage}
              />
              {onExecutionPreferenceChange ? (
                <div
                  aria-label="执行模式选择"
                  className="ml-1 inline-flex items-center rounded-lg border border-border/75 bg-muted/35 p-0.5 text-[10.5px]"
                  role="group"
                >
                  {(
                    [
                      ["auto", "自动"],
                      ["single", "单智能体"],
                      ["team", "协作核对"],
                    ] as const
                  ).map(([value, label]) => {
                    const disabled = value === "team" && !teamCollaborationAvailable;
                    const active = executionPreference === value;
                    return (
                      <button
                        aria-pressed={active}
                        className={cn(
                          "rounded-md px-2 py-0.5 font-medium transition-colors",
                          active
                            ? "bg-background text-primary shadow-2xs"
                            : "text-muted-foreground hover:text-foreground",
                          disabled && "cursor-not-allowed opacity-45",
                        )}
                        disabled={disabled}
                        key={value}
                        onClick={() => onExecutionPreferenceChange(value)}
                        title={disabled ? (teamDisabledReason || "当前服务不支持多成员协作") : undefined}
                        type="button"
                      >
                        {label}
                      </button>
                    );
                  })}
                </div>
              ) : null}
            </PromptInputTools>

            <div className="flex shrink-0 items-center gap-2">
              {!isRunning && !queuedMessage ? (
                <span className="hidden select-none text-[11px] text-muted-foreground/55 sm:inline">
                  Enter 发送 · Shift+Enter 换行
                </span>
              ) : null}
              {isRunning ? (
                <div className="flex items-center gap-1.5">
                  <Button aria-label={isStopping ? "正在停止当前任务" : "停止当前任务"} disabled={isStopping} onClick={() => void onStop()} size="sm" type="button" variant="outline">
                    {isStopping ? <LoaderCircle aria-hidden="true" className="animate-spin" /> : <Square aria-hidden="true" />}
                    {isStopping ? "停止中…" : "停止"}
                  </Button>
                  {!queuedMessage ? (
                    <Button
                      aria-label="排队发送消息"
                      className="rounded-full"
                      disabled={!canSend}
                      size="sm"
                      type="submit"
                    >
                      <Clock3 aria-hidden="true" />
                      排队
                    </Button>
                  ) : null}
                </div>
              ) : queuedMessage ? (
                <Button disabled size="sm" type="button" variant="outline">
                  <Clock3 aria-hidden="true" />
                  已排队
                </Button>
              ) : (
                <Button
                  aria-label="发送消息"
                  title="发送消息 (Enter)"
                  className={cn(
                    "size-8 rounded-full p-0 transition-all duration-150",
                    canSend
                      ? "bg-foreground text-background shadow-xs hover:bg-foreground/90"
                      : "bg-muted text-muted-foreground shadow-none",
                  )}
                  disabled={!canSend}
                  size="icon-sm"
                  type="submit"
                  variant="ghost"
                >
                  <ArrowUp aria-hidden="true" className="size-4 stroke-[2.2]" />
                </Button>
              )}
            </div>
          </PromptInputFooter>
        </PromptInput>
      </div>
      {pendingAttachments.some((item) => item.error) ? (
        <p className="mt-1 px-2 text-[11px] text-destructive">
          请重试或移除未就绪附件后发送
        </p>
      ) : null}
    </div>
  );
}

function extractClipboardImages(clipboardData: DataTransfer | null): File[] {
  if (!clipboardData) {
    return [];
  }
  const files: File[] = [];
  for (const item of Array.from(clipboardData.items)) {
    if (item.kind !== "file" || !item.type.startsWith("image/")) {
      continue;
    }
    const file = item.getAsFile();
    if (!file) {
      continue;
    }
    const extension = file.type.split("/")[1] || "png";
    const filename = file.name && file.name.includes(".")
      ? file.name
      : `pasted-image-${Date.now()}.${extension}`;
    files.push(file.name === filename ? file : new File([file], filename, { type: file.type }));
  }
  return files;
}
