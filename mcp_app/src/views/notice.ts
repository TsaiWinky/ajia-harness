import { message, t } from "../i18n";
import * as icons from "../icons";
import { el } from "../markdown";

export interface Notice {
  tone: "ok" | "warn" | "danger";
  text: () => string;
  signIn?: boolean;
}

export function signInNotice(): Notice {
  return { tone: "warn", text: message("signInRequired"), signIn: true };
}

export function renderNotice(
  root: HTMLElement, notice: Notice | null, refresh: HTMLButtonElement, onDismiss: () => void,
): void {
  if (!notice) return;
  const { tone, text } = notice;
  const toast = root.appendChild(el("div", `toast-banner tone-${tone}`));
  const content = toast.appendChild(el("div", "toast-message"));
  content.setAttribute("role", tone === "danger" || notice.signIn ? "alert" : "status");
  content.append(tone === "ok" ? icons.checkCircle() : icons.alertTriangle(), el("span", "", text()));
  if (notice.signIn) {
    // Keep this task and any unsent rework draft intact. Never replay a failed write.
    const login = toast.appendChild(el("a", "btn btn-sm toast-login", t("signIn")));
    login.href = "/approval-login";
    login.target = "_blank";
    login.rel = "noopener noreferrer";
  }
  const dismiss = toast.appendChild(el("button", "btn btn-sm dashboard-action toast-dismiss"));
  dismiss.type = "button";
  dismiss.dataset.dashboardFocus = "dismiss-notice";
  dismiss.title = t("dismissNotice");
  dismiss.setAttribute("aria-label", dismiss.title);
  dismiss.appendChild(icons.close());
  dismiss.addEventListener("click", () => {
    onDismiss();
    if (document.activeElement === dismiss) refresh.focus({ preventScroll: true });
    toast.remove();
  });
}
