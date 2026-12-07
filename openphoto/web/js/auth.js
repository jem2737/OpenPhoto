import { ApiError, stats, useKey } from "./api.js";
import { cloneTemplate } from "./dom.js";

export const KEY_STORAGE = "openphoto.key";

export function storedKey() {
    return localStorage.getItem(KEY_STORAGE);
}

export function saveKey(key) {
    localStorage.setItem(KEY_STORAGE, key);
    useKey(key);
}

// Only remove the key that failed; another tab may have stored a newer one.
export function forgetKey(failedKey) {
    if (failedKey && localStorage.getItem(KEY_STORAGE) === failedKey) localStorage.removeItem(KEY_STORAGE);
    useKey(null);
}

export async function checkAccess(key) {
    if (key && /[^!-~]/.test(key)) return "wrong_key";
    useKey(key);
    try {
        await stats();
        return "ok";
    } catch (error) {
        useKey(null);
        if (error instanceof ApiError && error.status === 401) return "wrong_key";
        return "offline";
    }
}

export function renderSignIn(root, { reason = null, offline = false, onDone }) {
    const content = cloneTemplate("sign-in-template");
    const form = content.querySelector("form");
    const input = form.querySelector("#sign-in-key");
    const submit = form.querySelector('[type="submit"]');
    const showKey = form.querySelector("#show-sign-in-key");
    const wrongKey = form.querySelector("#wrong-key-error");
    const changed = content.querySelector("#key-changed");
    const offlineNotice = content.querySelector("#server-offline");
    const retry = content.querySelector("#retry-access");
    let retryKey = storedKey();

    changed.hidden = reason !== "changed";
    offlineNotice.hidden = !offline;

    function showWrongKey(visible) {
        wrongKey.hidden = !visible;
        if (visible) {
            input.setAttribute("aria-invalid", "true");
            input.setAttribute("aria-describedby", wrongKey.id);
        } else {
            input.removeAttribute("aria-invalid");
            input.removeAttribute("aria-describedby");
        }
    }

    async function tryKey(key) {
        submit.disabled = retry.disabled = input.readOnly = true;
        showWrongKey(false);
        retryKey = key;
        const result = await checkAccess(key);
        if (result === "ok") {
            input.value = "";
            if (key) saveKey(key);
            onDone({ localMode: !key });
            return;
        }

        submit.disabled = retry.disabled = input.readOnly = false;
        offlineNotice.hidden = result !== "offline";
        if (result === "wrong_key") {
            if (key && key === storedKey()) {
                forgetKey(key);
                changed.hidden = false;
            } else {
                changed.hidden = true;
                showWrongKey(!!key);
            }
            retryKey = null;
            input.focus();
        } else if (document.activeElement === retry || document.activeElement === document.body) {
            retry.focus();
        }
    }

    form.addEventListener("submit", (event) => {
        event.preventDefault();
        const key = input.value.trim();
        if (key && !submit.disabled) void tryKey(key);
    });
    retry.addEventListener("click", () => {
        if (!retry.disabled) void tryKey(input.value.trim() || retryKey);
    });
    input.addEventListener("input", () => showWrongKey(false));
    showKey.addEventListener("click", () => {
        const visible = input.type === "password";
        input.type = visible ? "text" : "password";
        showKey.title = visible ? "Hide access key" : "Show access key";
        showKey.setAttribute("aria-label", showKey.title);
        form.querySelector("#eye-slash").toggleAttribute("hidden", !visible);
    });

    document.body.classList.add("sign-in-page");
    root.replaceChildren(content);
}
