import * as api from "./api.js";
import { refreshCounts } from "./chrome.js";
import { copyOrSelect } from "./clipboard.js";
import { cloneTemplate, h, toast } from "./dom.js";
import { photoCountLabel, photoGrid } from "./grid.js";
import { lazyImage, unlazyImage } from "./thumbs.js";

function showDialog(dialog, teardown) {
    const opener = document.activeElement;
    return new Promise((resolve) => {
        dialog.addEventListener("close", () => {
            teardown?.();
            dialog.remove();
            if (opener?.isConnected) opener.focus();
            resolve(dialog.returnValue);
        }, { once: true });
        document.getElementById("app").append(dialog);
        dialog.showModal();
    });
}

export async function confirmDialog({ title, body, confirm, danger = false, checkbox }) {
    const dialog = cloneTemplate("confirm-dialog-template").firstElementChild;
    const confirmButton = dialog.querySelector('[value="confirm"]');
    const label = dialog.querySelector(".checkbox-field");
    const input = label.querySelector("input");
    dialog.querySelector("h2").textContent = title;
    dialog.querySelector(".add-description").textContent = body;
    confirmButton.textContent = confirm;
    confirmButton.classList.toggle("danger-btn", danger);
    label.hidden = !checkbox;
    label.querySelector("span").textContent = checkbox ?? "";
    confirmButton.disabled = !!checkbox;
    input.addEventListener("change", () => { confirmButton.disabled = !input.checked; });
    dialog.querySelector("form").addEventListener("submit", (event) => {
        if (event.submitter === confirmButton && checkbox && !input.checked) event.preventDefault();
    });
    return await showDialog(dialog) === "confirm" && (!checkbox || input.checked);
}

// Shows a new access key once. The key lives only in the dialog's text and is cleared on close.
export async function keyCreatedDialog(key, { saved = true } = {}) {
    const dialog = cloneTemplate("key-created-template").firstElementChild;
    const code = dialog.querySelector("#new-key");
    const status = dialog.querySelector("#key-copy-status");
    code.textContent = key;
    if (!saved) {
        const warning = dialog.querySelector("#key-save-warning");
        warning.textContent = "Couldn't save the key on this device. Copy it now; you'll need it to sign in again.";
        warning.hidden = false;
    }
    dialog.querySelector("#copy-new-key").addEventListener("click", async () => {
        const copied = await copyOrSelect(key, code);
        if (dialog.open) status.textContent = copied ? "Access key copied" : "Press Ctrl+C to copy the selected key";
    });
    dialog.querySelector("#done-key").addEventListener("click", () => dialog.close());
    await showDialog(dialog, () => { code.textContent = ""; });
}

export function dismissDialogs() {
    for (const dialog of document.querySelectorAll("#app dialog[open]")) dialog.close();
}

export function albumFieldError(field, value) {
    const length = Array.from(value).length;
    if (field === "name") {
        if (!length || length > 200) return "Album names must be 1–200 characters.";
    } else if (length > 2000) {
        return "Album descriptions must be at most 2,000 characters.";
    }
    for (const char of value) {
        if (char.charCodeAt(0) < 32 && (field === "name" || char !== "\n")) {
            return "Remove control characters from the album text.";
        }
    }
    return "";
}

export async function newAlbumDialog() {
    const dialog = cloneTemplate("new-album-template").firstElementChild;
    const form = dialog.querySelector("form");
    const submit = form.querySelector('[type="submit"]');
    const cancel = form.querySelector('[type="button"]');
    const name = form.elements.name;
    const description = form.elements.description;
    const status = form.querySelector("[role=status]");
    let album = null;
    let saving = false;
    cancel.addEventListener("click", () => dialog.close());
    dialog.addEventListener("cancel", (event) => {
        if (saving) event.preventDefault();
    });
    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (saving) return;
        const values = { name: name.value.trim(), description: description.value };
        for (const field of [name, description]) {
            const message = albumFieldError(field.name, values[field.name]);
            if (message) {
                status.textContent = message;
                field.focus();
                return;
            }
        }
        saving = submit.disabled = cancel.disabled = true;
        status.textContent = "";
        try {
            album = await api.createAlbum(values);
            void refreshCounts();
            if (dialog.open) dialog.close();
        } catch (error) {
            if (dialog.open && error.status !== 401) status.textContent = error.message;
        } finally {
            saving = submit.disabled = cancel.disabled = false;
        }
    });
    await showDialog(dialog);
    return album;
}

export async function albumPicker({ ids, thumbCache }) {
    if (!ids.length) return null;
    const dialog = cloneTemplate("album-choice-template").firstElementChild;
    const choices = dialog.querySelector(".album-choices");
    const status = dialog.querySelector("[role=status]");
    const create = dialog.querySelector("[data-new-album]");
    const cancel = dialog.querySelector("[data-cancel]");
    const controller = new AbortController();
    const images = [];
    const listed = new Set();
    let target = null;
    let busy = false;

    async function add(album) {
        try {
            const { added } = await api.batchPhotoIds(ids, (batch) => api.addToAlbum(album.id, batch));
            if (!dialog.open) return;
            target = album.id;
            toast(`Added ${photoCountLabel(added)} to ${album.name}`);
            dialog.close();
        } catch (error) {
            const added = error.partial?.added;
            if (added) {
                // Earlier batches were saved, so report them and let the caller refresh.
                target = album.id;
                if (error.status !== 401) toast(`Added ${photoCountLabel(added)} to ${album.name}, then failed: ${error.message}`);
                if (dialog.open) dialog.close();
            } else if (dialog.open && error.status !== 401) {
                status.textContent = error.message;
            }
        }
    }

    async function choose(getAlbum) {
        if (busy || !dialog.open) return;
        busy = create.disabled = cancel.disabled = choices.inert = true;
        status.textContent = "";
        try {
            const album = await getAlbum();
            if (album && dialog.open) await add(album);
        } finally {
            busy = create.disabled = cancel.disabled = choices.inert = false;
        }
    }

    create.addEventListener("click", () => void choose(async () => {
        const album = await newAlbumDialog();
        if (album && dialog.open) appendChoice(album);
        return album;
    }));
    cancel.addEventListener("click", () => dialog.close());
    dialog.addEventListener("cancel", (event) => {
        if (busy) event.preventDefault();
    });
    function appendChoice(album) {
        if (listed.has(album.id)) return;
        listed.add(album.id);
        const cover = album.cover_id && thumbCache
            ? h("img", { alt: "" })
            : cloneTemplate("empty-cover-template").firstElementChild;
        const name = h("strong");
        name.textContent = album.name;
        choices.append(h("button", {
            type: "button", class: "album-choice",
            onClick: () => void choose(() => album),
        }, cover, h("span", {}, name, h("small", {}, photoCountLabel(album.count)))));
        if (cover instanceof HTMLImageElement) {
            images.push(cover);
            lazyImage(cover, album.cover_id, 256, thumbCache);
        }
    }

    const closed = showDialog(dialog, () => {
        controller.abort();
        for (const image of images) unlazyImage(image);
    });
    api.albums("recent", { signal: controller.signal }).then((albums) => {
        if (!dialog.open) return;
        for (const album of albums) appendChoice(album);
        status.textContent = albums.length ? "" : "No albums yet.";
    }).catch((error) => {
        if (dialog.open && error.status !== 401) status.textContent = error.message;
    });
    await closed;
    return target;
}

export async function pickAlbumPhotos({ album, thumbCache }) {
    const dialog = cloneTemplate("photo-picker-template").firstElementChild;
    const container = dialog.querySelector(".picker-grid");
    const submit = dialog.querySelector("#add-picked-photos");
    const cancel = dialog.querySelector("[data-cancel]");
    const title = dialog.querySelector("h2");
    title.textContent = `Add photos to ${album.name}`;
    // The upload panel opens from the app-wide [data-upload] handler once this dialog has closed.
    const upload = dialog.querySelector("[data-upload]");
    upload.dataset.albumId = album.id;
    upload.addEventListener("click", () => dialog.close());
    const grid = photoGrid(container.querySelector("section"), {
        load: (cursor, signal) => api.photos({ cursor, signal }),
        groupBy: "month",
        selectable: true,
        cache: thumbCache,
        root: container,
        empty: dialog.querySelector(".grid-empty"),
        onSelectionChange(selection) {
            dialog.querySelector(".picker-count").textContent = `${selection.size} selected`;
            submit.disabled = selection.size === 0;
        },
    });
    grid.setSelectMode(true);
    let selected = [];
    cancel.addEventListener("click", () => dialog.close());
    submit.addEventListener("click", () => {
        selected = [...grid.selection];
        dialog.close();
    });
    await showDialog(dialog, () => grid.dispose());
    return selected;
}
