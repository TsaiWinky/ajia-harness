import type { App } from "@modelcontextprotocol/ext-apps";
import { z } from "zod";

const ToggleAuxPaneResultSchema = z
  .object({
    isError: z.boolean().optional(),
  })
  .passthrough();

export type FileOpenOutcome = "opened" | "copied" | "failed";

function stripLineSuffix(raw: string): string {
  return raw.replace(/(?::\d+(?::\d+)?|#L\d+(?:-L\d+)?)$/, "");
}

function toAbsoluteFilePath(target: string, repoRoot?: string | null): string | null {
  const cleaned = stripLineSuffix(target.trim());
  if (!cleaned) return null;
  if (/^file:\/{3}/i.test(cleaned)) {
    try {
      return decodeURIComponent(cleaned.replace(/^file:\/\//i, ""));
    } catch {
      return cleaned.replace(/^file:\/\//i, "");
    }
  }
  if (cleaned.startsWith("/")) {
    return cleaned;
  }
  if (repoRoot && repoRoot.trim().startsWith("/")) {
    const base = repoRoot.trim().replace(/\/+$/, "");
    const rel = cleaned.replace(/^\.\//, "").replace(/^\/+/, "");
    return `${base}/${rel}`;
  }
  return null;
}

function toFileUri(absPath: string): string {
  const normalized = absPath.startsWith("/") ? absPath : `/${absPath}`;
  const encoded = normalized
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  return `file://${encoded}`;
}

export class HostBridge {
  private attachedLabel: string | null = null;

  constructor(private readonly app: App | null) {}

  private caps(): Record<string, unknown> {
    if (!this.app) return {};
    return ((this.app.getHostCapabilities() as Record<string, unknown> | undefined) ?? {});
  }

  canMessage(): boolean {
    return Boolean(this.caps().message);
  }

  canUpdateContext(): boolean {
    return Boolean(this.caps().updateModelContext);
  }

  getAttachedLabel(): string | null {
    return this.attachedLabel;
  }

  async sendConversationMessage(text: string): Promise<boolean> {
    if (!this.app || !this.canMessage()) return false;
    const result = await this.app.sendMessage({
      role: "user",
      content: [{ type: "text", text }],
    });
    return !result.isError;
  }

  async attachModelContext(label: string, text: string): Promise<boolean> {
    if (!this.app || !this.canUpdateContext()) return false;
    await this.app.updateModelContext({
      content: [{ type: "text", text }],
    });
    this.attachedLabel = label;
    return true;
  }

  async clearModelContext(): Promise<boolean> {
    if (!this.app || !this.canUpdateContext()) return false;
    await this.app.updateModelContext({ content: [] });
    this.attachedLabel = null;
    return true;
  }

  async openWorkspaceFile(
    target: string,
    repoRoot?: string | null
  ): Promise<{ outcome: FileOpenOutcome; displayPath: string }> {
    const absPath = toAbsoluteFilePath(target, repoRoot);
    const displayPath = absPath || target;

    if (this.app && absPath) {
      const uri = toFileUri(absPath);
      try {
        const res = await this.app.request(
          {
            method: "com.google.antigravity/toggle-aux-pane",
            params: { tabType: "fileView", uri },
          },
          ToggleAuxPaneResultSchema
        );
        if (!res?.isError) {
          return { outcome: "opened", displayPath };
        }
      } catch {
        // Not supported on this surface (e.g. global view or -32601); fall through to clipboard copy.
      }
    }

    try {
      await navigator.clipboard.writeText(displayPath);
      return { outcome: "copied", displayPath };
    } catch {
      return { outcome: "failed", displayPath };
    }
  }
}
