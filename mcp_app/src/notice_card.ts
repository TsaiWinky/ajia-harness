import { logoDataUrl } from "./icons";
import { el } from "./markdown";
import { McpClient } from "./mcp";
import { isRecord, type JsonObject } from "./types";

const tones = ["info", "warn", "ok", "danger", "muted"] as const;
const textFields = ["status_label", "headline", "summary", "task_title", "task_id", "meta"] as const;
type NoticeCard = Record<(typeof textFields)[number], string> & {
  tone: (typeof tones)[number];
  created_at: number;
};

const root = document.getElementById("notice-root")!;

function isNoticeCard(value: unknown): value is NoticeCard {
  if (!value || typeof value !== "object") return false;
  const card = value as NoticeCard;
  return tones.includes(card.tone) && textFields.every(field => typeof card[field] === "string") &&
    typeof card.created_at === "number" && Number.isFinite(new Date(card.created_at * 1000).getTime());
}

async function copyTaskId(button: HTMLButtonElement, taskId: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(taskId);
    return true;
  } catch {
    // A sandboxed host may deny the Clipboard API while permitting a selection copy.
    const input = el("textarea", "notice-copy-buffer");
    input.readOnly = true;
    input.value = taskId;
    document.body.append(input);
    try {
      input.select();
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      input.remove();
      button.focus({ preventScroll: true });
    }
  }
}

function render(card: NoticeCard) {
  const article = el("article", `notice-card tone-${card.tone}`);
  const rail = article.appendChild(el("div", "notice-rail"));
  rail.setAttribute("aria-hidden", "true");
  const badge = rail.appendChild(el("div", "notice-badge"));
  const logo = badge.appendChild(el("img", "notice-logo"));
  logo.src = logoDataUrl;
  logo.alt = "";
  badge.append(el("span", "notice-dot"));
  rail.append(el("span", "notice-stem"));

  const body = article.appendChild(el("div", "notice-body"));
  const header = body.appendChild(el("header", "notice-header"));
  header.append(el("h2", "notice-headline", card.headline), el("span", "status-pill", card.status_label));
  body.append(el("p", "notice-summary", card.summary));

  const footer = body.appendChild(el("footer", "notice-footer"));
  const metadata = footer.appendChild(el("span", "notice-metadata"));
  const copy = el("button", "notice-task-id", card.task_id);
  copy.type = "button";
  copy.title = "复制任务 ID";
  copy.setAttribute("aria-live", "polite");
  let feedbackTimer: ReturnType<typeof setTimeout> | undefined;
  copy.addEventListener("click", async () => {
    if (!await copyTaskId(copy, card.task_id)) return;
    copy.textContent = "已复制";
    clearTimeout(feedbackTimer);
    feedbackTimer = setTimeout(() => { copy.textContent = card.task_id; }, 1400);
  });
  const meta = el("span", "notice-meta");
  for (const part of card.meta.split(/(→)/)) {
    meta.append(part === "→" ? el("span", "notice-arrow", part) : document.createTextNode(part));
  }
  metadata.append(el("span", "notice-task-title", card.task_title), document.createTextNode(" · "),
    copy, document.createTextNode(" · "), meta);

  const date = new Date(card.created_at * 1000);
  const hhmm = [date.getHours(), date.getMinutes()].map(part => String(part).padStart(2, "0")).join(":");
  const time = footer.appendChild(el("time", "notice-time", hhmm));
  time.dateTime = date.toISOString();
  root.replaceChildren(article);
}

function showPlaceholder(message: string) {
  const placeholder = el("p", "notice-placeholder", message);
  placeholder.setAttribute("role", "status");
  root.replaceChildren(placeholder);
}

function applyHostContext(ctx: JsonObject) {
  const root = document.documentElement;
  if (ctx.theme === "dark" || ctx.theme === "light") {
    root.setAttribute("data-theme", ctx.theme);
    root.style.colorScheme = ctx.theme;
  }
  if (isRecord(ctx.styles) && isRecord(ctx.styles.variables)) {
    for (const [name, value] of Object.entries(ctx.styles.variables)) {
      if (name.startsWith("--") && typeof value === "string") root.style.setProperty(name, value);
    }
  }
}

const app = new McpClient();
app.on("tool-input", () => showPlaceholder("正在接收任务通知…"));
app.on("tool-result", result => {
  const card = isRecord(result.structuredContent) ? result.structuredContent.notice_card : undefined;
  if (!result.isError && isNoticeCard(card)) render(card);
  else showPlaceholder("任务通知不可用");
});
app.on("host-context-changed", applyHostContext);
app.connect().then(applyHostContext).catch(() => showPlaceholder("任务通知不可用"));
