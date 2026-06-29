import * as vscode from "vscode";
import { DotApi, DotContext } from "./api";

/** What the sidebar renders: assembled context, or why there is none. */
export interface ContextState {
  context?: DotContext;
  warning?: string;
}

/**
 * Bridges Dot into the AI tooling inside VS Code:
 *
 * - queries the Dot daemon whenever the active editor changes, caching the
 *   assembled context for the sidebar and decorations
 * - registers a Language Model tool ("dot-context_lookup") so Copilot Chat
 *   and other LM API consumers can pull project memory on demand
 * - decorates lines that have captured decisions attached
 */
export class ContextProvider implements vscode.Disposable {
  private readonly disposables: vscode.Disposable[] = [];
  private readonly emitter = new vscode.EventEmitter<ContextState>();
  readonly onContextChanged = this.emitter.event;
  private current: ContextState = {};
  private readonly decorationType: vscode.TextEditorDecorationType;

  constructor(private readonly api: DotApi) {
    this.decorationType = vscode.window.createTextEditorDecorationType({
      gutterIconSize: "contain",
      overviewRulerColor: new vscode.ThemeColor("editorInfo.foreground"),
      after: {
        contentText: "  ● dot",
        color: new vscode.ThemeColor("editorCodeLens.foreground"),
        fontStyle: "italic",
      },
    });

    this.disposables.push(
      vscode.window.onDidChangeActiveTextEditor((editor) => {
        void this.refresh(editor);
      }),
      vscode.workspace.onDidSaveTextDocument(() => {
        void this.refresh(vscode.window.activeTextEditor);
      })
    );
    void this.refresh(vscode.window.activeTextEditor);
  }

  get currentContext(): ContextState {
    return this.current;
  }

  registerLanguageModelTool(): vscode.Disposable {
    return vscode.lm.registerTool("dot-context_lookup", {
      invoke: async (options: vscode.LanguageModelToolInvocationOptions<{ query: string }>) => {
        // Never feed another project's memory to Copilot: verify the daemon
        // serves this workspace before returning anything.
        const health = await this.api.checkHealth();
        if (!health.up) {
          const message = health.mismatch
            ? `Dot has no memory for this workspace. The daemon on the configured port is serving a different project (${health.mismatch}), so no project context was returned.`
            : `Dot's daemon is not reachable for this workspace, so no project context was returned.`;
          return new vscode.LanguageModelToolResult([
            new vscode.LanguageModelTextPart(message),
          ]);
        }
        const file = relativeActiveFile();
        const formatted = await this.api.contextFormatted(
          options.input.query,
          file,
          "markdown"
        );
        return new vscode.LanguageModelToolResult([
          new vscode.LanguageModelTextPart(formatted),
        ]);
      },
    });
  }

  private async refresh(editor: vscode.TextEditor | undefined): Promise<void> {
    if (!editor || editor.document.uri.scheme !== "file") {
      return;
    }
    const file = relativePath(editor.document.uri);

    // Gate on identity, not just reachability: a daemon serving a *different*
    // project must surface as a warning, not as bogus context.
    const health = await this.api.checkHealth();
    if (!health.up) {
      this.current = {
        warning: health.mismatch
          ? `Dot is serving a different project:\n${health.mismatch}\n\nOpen that folder, start Dot's daemon for this one (\`dot daemon start\`), or set \`dot.apiUrl\` for this workspace.`
          : undefined,
      };
      this.emitter.fire(this.current);
      editor.setDecorations(this.decorationType, []);
      return;
    }

    try {
      const budget = vscode.workspace.getConfiguration("dot").get<number>("tokenBudget", 4000);
      this.current = { context: await this.api.context("", file, budget) };
      this.emitter.fire(this.current);
      this.decorate(editor, file);
    } catch {
      this.current = {};
      this.emitter.fire(this.current);
    }
  }

  /** Highlight lines in the active file that have captured decisions. */
  private decorate(editor: vscode.TextEditor, file: string | undefined): void {
    const context = this.current.context;
    if (!context || !file) return;
    const ranges: vscode.DecorationOptions[] = [];
    for (const decision of context.decisions) {
      if (decision.file_path !== file) continue;
      ranges.push({
        range: new vscode.Range(0, 0, 0, 0),
        hoverMessage: new vscode.MarkdownString(
          `**Dot ${decision.kind}** (${decision.source})\n\n${decision.content}`
        ),
      });
    }
    for (const chunk of context.chunks) {
      if (chunk.file_path !== file || chunk.kind !== "comment") continue;
      const line = Math.max(0, chunk.start_line - 1);
      ranges.push({
        range: new vscode.Range(line, 0, line, 0),
        hoverMessage: new vscode.MarkdownString(
          `**Dot captured context**\n\n\`\`\`\n${chunk.content}\n\`\`\``
        ),
      });
    }
    editor.setDecorations(this.decorationType, ranges);
  }

  dispose(): void {
    this.decorationType.dispose();
    this.emitter.dispose();
    for (const disposable of this.disposables) disposable.dispose();
  }
}

export function relativePath(uri: vscode.Uri): string | undefined {
  const folder = vscode.workspace.getWorkspaceFolder(uri);
  if (!folder) return undefined;
  return vscode.workspace.asRelativePath(uri, false);
}

export function relativeActiveFile(): string | undefined {
  const editor = vscode.window.activeTextEditor;
  return editor ? relativePath(editor.document.uri) : undefined;
}
