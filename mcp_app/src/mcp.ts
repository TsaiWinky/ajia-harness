import { version } from "../../plugin.json";
import { isRecord, type JsonObject } from "./types";

type Notification = "tool-input" | "tool-input-partial" | "tool-result" | "tool-cancelled" | "host-context-changed";
type HostMethod = "ui/initialize" | "tools/call" | "ui/update-model-context" | "com.google.antigravity/toggle-aux-pane";
type Pending = {
  method: HostMethod;
  resolve: (result: JsonObject) => void;
  reject: (error: Error) => void;
  renew: () => void;
};

/** The MCP Apps methods used by this pane. Each instance belongs to one parent frame. */
export class McpClient {
  private nextId = 0;
  private pending = new Map<number, Pending>();
  private handlers = new Map<string, (params: JsonObject) => void>();
  private sizes?: ResizeObserver;
  private closed = false;
  private origin = "*"; // Sandboxed parents can have an opaque ("null") origin.
  capabilities: JsonObject = {};
  onTeardown?: () => void;

  on(event: Notification, handler: (params: JsonObject) => void) {
    this.handlers.set("ui/notifications/" + event, handler);
  }

  async connect(): Promise<JsonObject> {
    window.addEventListener("message", this.receive);
    try {
      const init = await this.request("ui/initialize", {
        appInfo: { name: "Ajia Harness", version },
        appCapabilities: {},
        protocolVersion: "2026-01-26",
      });
      if (!isRecord(init.hostCapabilities) || !isRecord(init.hostContext) ||
          typeof init.protocolVersion !== "string" || !isRecord(init.hostInfo)) {
        throw new Error("Invalid ui/initialize result");
      }
      if (this.closed) throw new Error("MCP pane closed");
      this.capabilities = init.hostCapabilities;
      this.send({ method: "ui/notifications/initialized" });
      this.observeSize();
      return init.hostContext;
    } catch (error) {
      this.close();
      throw error;
    }
  }

  private send(message: JsonObject) {
    window.parent.postMessage({ jsonrpc: "2.0", ...message }, this.origin);
  }

  request(method: HostMethod, params: JsonObject): Promise<JsonObject> {
    if (this.closed) return Promise.reject(new Error("MCP pane closed"));
    const id = this.nextId++;
    // Long-running approvals renew the deadline with notifications/progress.
    if (method === "tools/call") params = { ...params, _meta: { progressToken: id } };
    let timeout: number;
    return new Promise<JsonObject>((resolve, reject) => {
      const renew = () => {
        window.clearTimeout(timeout);
        timeout = window.setTimeout(() => {
          reject(new Error("MCP request timed out: " + method));
          this.send({ method: "notifications/cancelled", params: { requestId: id, reason: "Request timed out" } });
        }, 60_000);
      };
      this.pending.set(id, { method, resolve, reject, renew });
      renew();
      this.send({ id, method, params });
    }).finally(() => {
      window.clearTimeout(timeout);
      this.pending.delete(id);
    });
  }

  private receive = ({ source, data, origin }: MessageEvent) => {
    if (source !== window.parent || this.closed || !isRecord(data) || data.jsonrpc !== "2.0") return;
    if (this.origin !== "*" && origin !== this.origin) return;
    const { id, method, params = {}, result, error } = data;
    if (method === undefined) {
      const request = typeof id === "number" && this.pending.get(id);
      if (!request) return;
      if (isRecord(error)) request.reject(new Error(String(error.message ?? error.code)));
      else if (!isRecord(result) || (result.isError !== undefined && typeof result.isError !== "boolean")) {
        request.reject(new Error("Invalid MCP result"));
      } else {
        if (request.method === "ui/initialize" && origin && origin !== "null") this.origin = origin;
        request.resolve(result);
      }
    } else if (typeof id === "string" || typeof id === "number") {
      if (method === "ping" || method === "ui/resource-teardown") {
        this.send({ id, result: {} });
        if (method === "ui/resource-teardown") this.close();
      } else {
        this.send({ id, error: { code: -32601, message: "Method not found" } });
      }
    } else if (id === undefined && typeof method === "string" && isRecord(params)) {
      if (method === "notifications/progress" && typeof params.progressToken === "number") {
        const request = this.pending.get(params.progressToken);
        if (request?.method === "tools/call" && typeof params.progress === "number") request.renew();
      } else {
        this.handlers.get(method)?.(params);
      }
    }
  };

  private observeSize() {
    const root = document.documentElement;
    let scheduled = false, lastWidth = 0, lastHeight = 0;
    const schedule = () => {
      if (scheduled || this.closed) return;
      scheduled = true;
      requestAnimationFrame(() => {
        scheduled = false;
        if (this.closed) return;
        const saved = root.style.height;
        root.style.height = "max-content";
        const height = Math.ceil(root.getBoundingClientRect().height);
        root.style.height = saved;
        const width = Math.ceil(window.innerWidth);
        if (width === lastWidth && height === lastHeight) return;
        lastWidth = width;
        lastHeight = height;
        this.send({ method: "ui/notifications/size-changed", params: { width, height } });
      });
    };
    this.sizes = new ResizeObserver(schedule);
    this.sizes.observe(root);
    this.sizes.observe(document.body);
    schedule();
  }

  private close() {
    if (this.closed) return;
    this.closed = true;
    window.removeEventListener("message", this.receive);
    this.sizes?.disconnect();
    this.onTeardown?.();
    for (const request of this.pending.values()) request.reject(new Error("MCP pane closed"));
    this.pending.clear();
  }
}
