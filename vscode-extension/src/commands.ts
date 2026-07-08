import { execFile } from "child_process";
import * as vscode from "vscode";
import { DotApi } from "./api";
import { relativeActiveFile } from "./contextProvider";

export function registerCommands(
  context: vscode.ExtensionContext,
  api: DotApi
): void {
  context.subscriptions.push(
    vscode.commands.registerCommand("dot.captureDecision", async () => {
      const editor = vscode.window.activeTextEditor;
      const selected = editor?.document.getText(editor.selection) ?? "";
      const content = await vscode.window.showInputBox({
        title: "Capture decision",
        prompt: "What was decided, and why?",
        value: selected.trim().slice(0, 500),
        ignoreFocusOut: true,
      });
      if (!content) return;
      const kind =
        (await vscode.window.showQuickPick(
          ["decision", "rejected", "action_item", "note"],
          { title: "Kind of memory" }
        )) ?? "decision";
      try {
        await api.captureMemory(content, kind, relativeActiveFile() ?? "");
        vscode.window.showInformationMessage("Dot captured the decision.");
      } catch (error) {
        vscode.window.showErrorMessage(`Dot: capture failed - ${String(error)}`);
      }
    }),

    vscode.commands.registerCommand("dot.showContext", async () => {
      const file = relativeActiveFile();
      try {
        const markdown = await api.contextFormatted("", file, "markdown");
        const document = await vscode.workspace.openTextDocument({
          content: markdown,
          language: "markdown",
        });
        await vscode.window.showTextDocument(document, { preview: true });
      } catch (error) {
        vscode.window.showErrorMessage(`Dot: ${String(error)}`);
      }
    }),

    vscode.commands.registerCommand("dot.sync", async () => {
      try {
        await api.sync();
        vscode.window.showInformationMessage("Dot: re-index started.");
      } catch (error) {
        vscode.window.showErrorMessage(`Dot: sync failed - ${String(error)}`);
      }
    }),

    vscode.commands.registerCommand("dot.startDaemon", () => startDaemon()),

    vscode.commands.registerCommand("dot.stopDaemon", () => {
      runDotCli(["daemon", "stop"]);
    }),

    vscode.commands.registerCommand("dot.openDashboard", () => {
      void vscode.env.openExternal(vscode.Uri.parse(`${api.baseUrl()}/ui`));
    })
  );
}

export function startDaemon(onDone?: (ok: boolean) => void): void {
  runDotCli(["daemon", "start"], onDone);
}

function dotExecutable(): string {
  const configured = vscode.workspace
    .getConfiguration("dot")
    .get<string>("executablePath", "")
    .trim();
  return configured || "dot";
}

/**
 * Run the dot CLI as a child process (not a hidden terminal) so failures are
 * visible. GUI-launched VS Code often lacks the venv/pipx PATH, which used to
 * make "Start Daemon" silently do nothing — now it explains itself.
 */
function runDotCli(args: string[], onDone?: (ok: boolean) => void): void {
  const cwd = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
  if (!cwd) {
    vscode.window.showWarningMessage("Dot: open a workspace folder first.");
    onDone?.(false);
    return;
  }
  const exe = dotExecutable();
  execFile(
    exe,
    args,
    { cwd, shell: process.platform === "win32", timeout: 30000 },
    (error, _stdout, stderr) => {
      if (!error) {
        onDone?.(true);
        return;
      }
      const details = `${stderr ?? ""} ${error.message}`;
      const notFound =
        (error as NodeJS.ErrnoException).code === "ENOENT" ||
        /not recognized|command not found|no such file/i.test(details);
      if (notFound) {
        void vscode.window
          .showErrorMessage(
            `Dot: '${exe}' isn't on VS Code's PATH. If Dot is installed in a ` +
              `virtualenv or via pipx, set "dot.executablePath" to the full ` +
              `path of the dot executable.`,
            "Open Settings"
          )
          .then((pick) => {
            if (pick === "Open Settings") {
              void vscode.commands.executeCommand(
                "workbench.action.openSettings",
                "dot.executablePath"
              );
            }
          });
      } else {
        vscode.window.showErrorMessage(
          `Dot: \`dot ${args.join(" ")}\` failed — ${(stderr || error.message).trim()}`
        );
      }
      onDone?.(false);
    }
  );
}
