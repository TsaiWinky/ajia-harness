type CopyResult = "copied" | "unavailable" | "failed";

export async function copyText(text: string, restoreFocus?: HTMLElement): Promise<CopyResult> {
  let clipboardFailed = false;
  // window.origin reflects the security origin even when the iframe URL has an origin.
  if (window.origin !== "null" && typeof navigator.clipboard?.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return "copied";
    } catch {
      clipboardFailed = true;
    }
  }

  if (typeof document.execCommand !== "function") return clipboardFailed ? "failed" : "unavailable";

  const previousFocus = restoreFocus ?? document.activeElement;
  const textarea = document.createElement("textarea");
  textarea.readOnly = true;
  textarea.value = text;
  Object.assign(textarea.style, {
    position: "fixed",
    top: "0",
    left: "-9999px",
    opacity: "0",
    pointerEvents: "none",
  });
  document.body.append(textarea);
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    return document.execCommand("copy") ? "copied" : "failed";
  } catch {
    return "failed";
  } finally {
    textarea.remove();
    if (previousFocus instanceof HTMLElement) previousFocus.focus({ preventScroll: true });
  }
}
