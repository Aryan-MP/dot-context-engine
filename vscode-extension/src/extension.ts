import * as vscode from "vscode";
import { DotApi } from "./api";
import { registerCommands, startDaemon } from "./commands";
import { ContextProvider } from "./contextProvider";
import { SidebarProvider } from "./sidebar";

export async function activate(context: vscode.ExtensionContext): Promise<void> {
  const api = new DotApi();
  await api.resolveBaseUrl();
  const config = vscode.workspace.getConfiguration("dot");

  registerCommands(context, api);

  // Auto-start the daemon for Dot-initialized workspaces. Gate on identity,
  // not bare reachability: a daemon answering for a *different* project must
  // not suppress starting this workspace's own daemon.
  if (config.get<boolean>("autoStartDaemon", true) && !(await api.checkHealth()).up) {
    const root = vscode.workspace.workspaceFolders?.[0];
    if (root) {
      const dotDir = vscode.Uri.joinPath(root.uri, ".dot");
      try {
        await vscode.workspace.fs.stat(dotDir);
        startDaemon();
      } catch {
        // Not a Dot project; stay quiet.
      }
    }
  }

  const contextProvider = new ContextProvider(api);
  context.subscriptions.push(contextProvider);

  const sidebar = new SidebarProvider(api, contextProvider);
  context.subscriptions.push(
    vscode.window.registerWebviewViewProvider(SidebarProvider.viewType, sidebar)
  );

  // Expose Dot to Copilot Chat & friends via the Language Model tool API.
  if (config.get<boolean>("injectIntoCopilot", true)) {
    try {
      context.subscriptions.push(contextProvider.registerLanguageModelTool());
    } catch (error) {
      console.warn("dot: language model tool registration unavailable", error);
    }
  }

  const status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 90);
  status.text = "$(circle-filled) dot";
  status.command = "dot.showContext";
  context.subscriptions.push(status);

  let mismatchWarned = false;
  const updateStatus = async () => {
    const health = await api.checkHealth();
    if (health.up) {
      const info = await api.status();
      status.text = "$(circle-filled) dot";
      status.tooltip = `Dot: ${info.files_indexed} files indexed, ${info.memories} memories`;
    } else if (health.mismatch) {
      status.text = "$(warning) dot";
      status.tooltip = `Dot daemon on this port serves a different project: ${health.mismatch}`;
      if (!mismatchWarned) {
        mismatchWarned = true;
        void vscode.window.showWarningMessage(
          `Dot: the daemon on ${api.baseUrl()} is serving a different project (${health.mismatch}), not this workspace. ` +
            `Start Dot's daemon for this folder, or set "dot.apiUrl" for this workspace.`
        );
      }
    } else {
      mismatchWarned = false;
      status.text = "$(circle-outline) dot";
      status.tooltip = "Dot daemon offline - run `dot daemon start`";
    }
    status.show();
  };
  void updateStatus();
  const poll = setInterval(() => void updateStatus(), 30_000);
  context.subscriptions.push({ dispose: () => clearInterval(poll) });
}

export function deactivate(): void {
  // subscriptions dispose automatically
}
