export function h(tag, attrs = {}, ...children) {
    const element = document.createElement(tag);
    for (const [name, value] of Object.entries(attrs)) {
        if (value === false || value == null) continue;
        if (name === "dataset") {
            Object.assign(element.dataset, value);
        } else if (name.toLowerCase().startsWith("on")) {
            element.addEventListener(name.slice(2).toLowerCase(), value);
        } else {
            element.setAttribute(name, value === true ? "" : value);
        }
    }
    element.append(...children.filter((child) => child != null && child !== false));
    return element;
}

export function cloneTemplate(id) {
    return document.getElementById(id).content.cloneNode(true);
}

export function clear(element) {
    element.replaceChildren();
}

export function toast(message, { action } = {}) {
    const parent = document.getElementById("toasts");
    if (!parent) return;
    const content = cloneTemplate("toast-template");
    const toast = content.firstElementChild;
    const button = toast.querySelector("button");
    toast.querySelector("span").textContent = message;
    if (action) {
        button.hidden = false;
        button.textContent = action.label;
        button.addEventListener("click", () => {
            toast.remove();
            action.run();
        });
    }
    parent.replaceChildren(content);
    window.setTimeout(() => toast.remove(), action ? 8000 : 4000);
}
