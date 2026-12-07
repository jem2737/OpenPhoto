import { cloneTemplate } from "../dom.js";

export function librarySelection(main, { actions, exit, signal }) {
    const bar = cloneTemplate("library-selection-template").firstElementChild;
    const close = bar.querySelector("button");
    const count = bar.querySelector("strong");
    bar.querySelector(".selection-actions").append(...actions);
    const normalBar = main.parentElement.querySelector(".topbar");
    main.before(bar);
    close.addEventListener("click", exit);
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !event.defaultPrevented && !bar.hidden && !close.disabled && !document.querySelector("dialog[open]")) {
            exit();
        }
    }, { signal });

    return {
        dispose() {
            bar.remove();
            normalBar.hidden = false;
        },
        update({ size }, { visible, busy }) {
            bar.hidden = !visible;
            normalBar.hidden = visible;
            count.textContent = `${size} selected`;
            close.disabled = busy;
            for (const action of actions) action.disabled = busy || size === 0;
        },
    };
}
