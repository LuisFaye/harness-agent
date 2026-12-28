import { Component, type ErrorInfo, type ReactNode } from "react";

import { Button } from "@/components/ui/button";

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo) {
    console.error("React 工作台渲染失败", error, errorInfo);
  }

  render() {
    if (!this.state.error) {
      return this.props.children;
    }

    return (
      <main className="auth-layout grid min-h-svh place-items-center p-6">
        <section
          aria-labelledby="fatal-error-title"
          className="liquid-glass w-full max-w-md rounded-3xl p-6 text-card-foreground sm:p-8"
          role="alert"
        >
          <p className="text-xs font-semibold tracking-wider text-destructive uppercase">渲染异常</p>
          <h1 className="mt-2 text-lg font-semibold tracking-tight" id="fatal-error-title">
            Harness Agent 页面遇到了意外错误
          </h1>
          <p className="mt-2 text-xs leading-relaxed text-muted-foreground">
            你的服务端会话与历史数据均安全保存。可以尝试刷新页面，或返回工作台首页开启新任务。
          </p>
          {this.state.error.message ? (
            <pre className="mt-3 max-h-28 overflow-auto rounded-xl border border-border/70 bg-muted/50 p-2.5 font-mono text-[11px] text-muted-foreground">
              {this.state.error.message}
            </pre>
          ) : null}
          <div className="mt-5 flex flex-wrap gap-2">
            <Button onClick={() => window.location.reload()}>刷新页面</Button>
            <Button
              onClick={() => {
                this.setState({ error: null });
                window.location.href = "/agent";
              }}
              variant="outline"
            >
              返回工作台首页
            </Button>
          </div>
        </section>
      </main>
    );
  }
}
