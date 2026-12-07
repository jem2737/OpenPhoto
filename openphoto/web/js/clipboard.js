import { env } from "./env.js";

// Copies the text when the browser allows it. Otherwise selects the visible text, so the
// person can press Ctrl+C, and returns false.
export async function copyOrSelect(text, display, beforeSelect) {
    if (env.canCopy()) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch {
            // Fall through to selecting the text.
        }
    }
    beforeSelect?.();
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(display);
    selection.removeAllRanges();
    selection.addRange(range);
    return false;
}
