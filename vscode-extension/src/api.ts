import * as vscode from "vscode";

export interface DotChunk {
  file_path: string;
  symbol: string;
  kind: string;
  start_line: number;
  end_line: number;
  language: string;
  content: string;
  score: number;
}

export interface DotDecision {
  id: string;
  kind: string;
  content: string;
  source: string;
  file_path: string;
  created_at: string | null;
  weight: number;
}

export interface DotPlan {
  id: string;
  kind: string;
  content: string;
  source: string;
  created_at: string | null;
}

export interface DotContext {
  query: string;
  current_file: string | null;
  token_budget: number;
  tokens_used: number;
  assembly_ms: number;
  chunks: DotChunk[];
  decisions: DotDecision[];
  plans: DotPlan[];
}

export interface DotStatus {
  project: string;
  project_root: string;
  files_indexed: number;
  chunks: number;
  memories: number;
  last_indexed: string | null;
}

const DEFAULT_BASE_URL = "http://127.0.0.1:7337";

/** Compare two filesystem paths tolerant of OS casing and separator style. */
export function pathsEqual(a: string | undefined, b: string | undefined): boolean {
  if (!a || !b) return false;
  const norm = (p: string) => p.replace(/[\\/]+/g, "/").replace(/\/$/, "").toLowerCase();
  return norm(a) === norm(b);
}

export class DotApi {
  // Resolved once at activation (and on workspace change) so every request
  // targets the daemon that actually serves the open folder — not whatever
  // happens to be sitting on 7337.
  private baseUrlValue = DEFAULT_BASE_URL;
  private workspaceRootValue: string | undefined;

  get workspaceRoot(): string | undefined {
    return this.workspaceRootValue;
  }

  /**
   * Resolve the daemon URL for the open workspace. An explicit user-set
   * `dot.apiUrl` always wins; otherwise we read the project's
   * `.dot/config.json` (whose `api_port` the daemon keeps current as it
   * walks past busy ports), falling back to the default 7337.
   */
  async resolveBaseUrl(): Promise<void> {
    const folder = vscode.workspace.workspaceFolders?.[0];
    this.workspaceRootValue = folder?.uri.fsPath;

    const inspected = vscode.workspace.getConfiguration("dot").inspect<string>("apiUrl");
    const explicit =
      inspected?.workspaceFolderValue ??
      inspected?.workspaceValue ??
      inspected?.globalValue;
    if (explicit) {
      this.baseUrlValue = explicit.replace(/\/$/, "");
      return;
    }

    if (folder) {
      try {
        const configUri = vscode.Uri.joinPath(folder.uri, ".dot", "config.json");
        const bytes = await vscode.workspace.fs.readFile(configUri);
        const config = JSON.parse(Buffer.from(bytes).toString("utf8"));
        const host = config.api_host || "127.0.0.1";
        const port = config.api_port || 7337;
        this.baseUrlValue = `http://${host}:${port}`;
        return;
      } catch {
        // No .dot/config.json (not a Dot project, or not initialized yet) —
        // fall through to the default.
      }
    }
    this.baseUrlValue = DEFAULT_BASE_URL;
  }

  baseUrl(): string {
    return this.baseUrlValue;
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    const response = await fetch(this.baseUrlValue + path, {
      ...init,
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) {
      throw new Error(`Dot API ${response.status}: ${await response.text()}`);
    }
    return (await response.json()) as T;
  }
  async status(): Promise<DotStatus> {
    return this.request<DotStatus>("/status");
  }

  async isUp(): Promise<boolean> {
    try {
      await this.status();
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Is the daemon we're talking to actually serving the open workspace?
   * Returns `mismatch` (the project root the daemon serves) when a daemon is
   * up but indexing a *different* project — the safety net against silently
   * showing another project's memory.
   */
  async checkHealth(): Promise<{ up: boolean; mismatch?: string }> {
    try {
      const status = await this.status();
      if (
        this.workspaceRootValue &&
        status.project_root &&
        !pathsEqual(this.workspaceRootValue, status.project_root)
      ) {
        return { up: false, mismatch: status.project_root };
      }
      return { up: true };
    } catch {
      return { up: false };
    }
  }

  async context(query: string, file?: string, tokenBudget?: number): Promise<DotContext> {
    const params = new URLSearchParams({ query, fmt: "raw" });
    if (file) params.set("file", file);
    if (tokenBudget) params.set("token_budget", String(tokenBudget));
    return this.request<DotContext>(`/context?${params}`);
  }

  async contextFormatted(query: string, file: string | undefined, fmt: string): Promise<string> {
    const params = new URLSearchParams({ query, fmt });
    if (file) params.set("file", file);
    const response = await fetch(`${this.baseUrlValue}/context?${params}`, {
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error(`Dot API ${response.status}`);
    return await response.text();
  }

  async captureMemory(content: string, kind: string, filePath: string): Promise<void> {
    await this.request("/memory", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ content, kind, file_path: filePath, source: "vscode" }),
    });
  }

  async sync(): Promise<void> {
    await this.request("/sync", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ force: false }),
    });
  }
}
