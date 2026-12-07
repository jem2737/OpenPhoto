import * as api from "../api.js";
import { refreshCounts } from "../chrome.js";
import { newAlbumDialog } from "../dialogs.js";
import { cloneTemplate, h, toast } from "../dom.js";
import { sha256Hex } from "../sha256.js";
import { collectFiles, entriesFrom, UploadQueue } from "../upload-queue.js";

// Add photos: a panel over the current screen, then a progress card that stays across routes.
const count = new Intl.NumberFormat();
const CHECK_BATCH = 1000;
const PREVIEWS = 8;
const SKIP_LABELS = { not_a_photo: "Not a photo", too_large: "Too large", unreadable: "Couldn't read" };
let mounted = null;
let panel = null;
let upload = null;

function plural(n, one, many = `${one}s`) {
    return `${count.format(n)} ${n === 1 ? one : many}`;
}

function formatBytes(bytes) {
    if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1)} GB`;
    if (bytes >= 1e6) return `${(bytes / 1e6).toFixed(1)} MB`;
    return `${Math.max(1, Math.round(bytes / 1e3))} KB`;
}

function formatDuration(ms) {
    const seconds = Math.max(1, Math.round(ms / 1000));
    const minutes = Math.floor(seconds / 60);
    return minutes ? `${minutes} min ${seconds % 60} s` : `${seconds} s`;
}

// Both work without a secure context (plain HTTP).
function batchId() {
    if (typeof crypto.randomUUID === "function") return `web-${crypto.randomUUID()}`;
    const bytes = crypto.getRandomValues(new Uint8Array(8));
    return `web-${Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
}

function activityButton() {
    return document.querySelector('#app [data-chrome="activity"]');
}

function sendFile(file, { albumId, batch, relativePath }, onProgress, signal) {
    const modified = Number.isSafeInteger(file.lastModified) && file.lastModified >= 0 &&
        file.lastModified <= 4102444800000 ? file.lastModified : null;
    return api.uploadFile(file, {
        name: file.name,
        last_modified: modified,
        album_id: albumId,
        batch,
        relative_path: relativePath && relativePath.length <= 1024 ? relativePath : null,
    }, { onProgress, signal });
}

export function mountUpload() {
    unmountUpload();
    const controller = new AbortController();
    const { signal } = controller;
    document.getElementById("app").addEventListener("click", (event) => {
        const trigger = event.target.closest("[data-upload]");
        if (trigger) openUpload({ albumId: Number(trigger.dataset.albumId) || null });
    }, { signal });
    window.addEventListener("beforeunload", (event) => {
        if (upload && !upload.queue.finished) {
            event.preventDefault();
            event.returnValue = "";
        }
    }, { signal });
    mounted = controller;
}

export function unmountUpload() {
    mounted?.abort();
    mounted = null;
    panel?.close();
    // Signing out stops the upload without updating the screen being torn down.
    const queue = upload?.queue;
    upload?.close();
    queue?.cancel();
}

export function openUpload({ albumId = null } = {}) {
    if (panel) return;
    if (upload && !upload.queue.finished) {
        toast("Wait for the current upload to finish.");
        upload.card.querySelector("h2").focus();
        return;
    }
    panel = createPanel({ albumId });
}

function createPanel({ albumId }) {
    const dialog = cloneTemplate("upload-panel-template").firstElementChild;
    const find = (selector) => dialog.querySelector(selector);
    const title = find("#upload-title");
    const choose = find("#upload-choose");
    const ready = find("#upload-ready");
    const drop = find("#upload-drop");
    const fileInput = find("#upload-file");
    const folderInput = find("#upload-folder");
    const chooseError = find("#upload-choose-error");
    const albumSelect = find("#upload-album");
    const previews = find(".upload-previews");
    const known = find("#upload-known");
    const skippedBox = find(".upload-skipped");
    const skippedList = find("#skipped-files");
    const toggleSkipped = find("#toggle-skipped");
    const start = find("#start-upload");
    const controller = new AbortController();
    const opener = document.activeElement;
    let maxBytes = Infinity;
    let selection = null;
    let previewUrls = [];
    let albumValue = "";

    const settingsLoaded = api.settings({ signal: controller.signal })
        .then((settings) => { maxBytes = settings.upload_max_mb * 1024 * 1024; })
        .catch(() => {});
    api.albums("name", { signal: controller.signal }).then((albums) => {
        for (const album of albums) {
            const option = h("option", { value: String(album.id) });
            option.textContent = album.name;
            albumSelect.append(option);
        }
        if (albumId && albumValue === "" && albums.some((album) => album.id === albumId)) {
            albumSelect.value = albumValue = String(albumId);
            if (selection) updateReady(selection);
        }
    }).catch(() => {});

    function showStep(step) {
        choose.hidden = step !== "choose";
        ready.hidden = step !== "ready";
        title.focus({ preventScroll: true });
    }

    function showError(message) {
        chooseError.textContent = message;
        chooseError.hidden = false;
        showStep("choose");
    }

    function revokePreviews() {
        for (const url of previewUrls) URL.revokeObjectURL(url);
        previewUrls = [];
        previews.replaceChildren();
    }

    function chosenAlbum() {
        return /^\d+$/.test(albumSelect.value) ? Number(albumSelect.value) : null;
    }

    // Photos already in the library are only sent when they should also join an album.
    function filesToSend(current) {
        const hashed = current.photos.filter((file) => current.hashes.has(file));
        if (chosenAlbum() !== null) return hashed;
        return hashed.filter((file) => !current.known.has(current.hashes.get(file)));
    }

    function renderSkipped(current) {
        const { skipped } = current;
        skippedBox.hidden = !skipped.length;
        skippedBox.querySelector("span").textContent = `${plural(skipped.length, "file")} will be skipped.`;
        skippedList.replaceChildren(...skipped.map(({ name, reason }) => {
            const item = h("li");
            item.textContent = `${name} · ${SKIP_LABELS[reason]}`;
            return item;
        }));
    }

    function renderReady(current) {
        const { photos, folderName } = current;
        find("#ready-name").textContent = folderName ?? photos[0]?.name ?? current.skipped[0]?.name ?? "";
        const bytes = photos.reduce((sum, file) => sum + file.size, 0);
        find("#ready-count").textContent = `${plural(photos.length, "photo")} · ${formatBytes(bytes)}`;
        revokePreviews();
        for (const file of photos.slice(0, PREVIEWS)) {
            const url = URL.createObjectURL(file);
            previewUrls.push(url);
            previews.append(h("img", { src: url, alt: "", loading: "lazy" }));
        }
        if (photos.length > PREVIEWS) previews.append(h("span", {}, `+${count.format(photos.length - PREVIEWS)} more`));
        renderSkipped(current);
        skippedList.hidden = true;
        toggleSkipped.textContent = "Show";
        toggleSkipped.setAttribute("aria-expanded", "false");
        updateReady(current);
    }

    function updateReady(current) {
        const finished = current.checked || current.checkFailed;
        if (!finished) {
            known.textContent = "Checking for photos already in your library… " +
                `${count.format(current.hashes.size)} of ${count.format(current.photos.length)}`;
        } else if (current.checkFailed) {
            known.textContent = "Could not check for photos already in your library. OpenPhoto will skip them as they upload.";
        } else {
            const inLibrary = current.photos.filter((file) => current.known.has(current.hashes.get(file))).length;
            const toAlbum = chosenAlbum() !== null ? " (they'll be added to the album)" : "";
            known.textContent = inLibrary ? `${count.format(inLibrary)} already in your library${toAlbum}`
                : current.photos.length ? "None of these are in your library yet." : "No photos to upload.";
        }
        const sending = finished ? filesToSend(current).length : 0;
        start.disabled = !finished || sending === 0;
        start.textContent = !finished ? "Upload" : sending ? `Upload ${plural(sending, "photo")}` : "Nothing new to upload";
    }

    async function checkLibrary(current) {
        const { signal } = current.controller;
        for (const file of [...current.photos]) {
            if (signal.aborted) return;
            try {
                current.hashes.set(file, await sha256Hex(file, { signal }));
            } catch {
                if (signal.aborted) return;
                current.photos.splice(current.photos.indexOf(file), 1);
                current.skipped.push({ name: file.name, reason: "unreadable" });
                if (!signal.aborted) renderSkipped(current);
            }
            if (!signal.aborted) updateReady(current);
        }
        const hashes = [...new Set(current.hashes.values())];
        try {
            for (let i = 0; i < hashes.length; i += CHECK_BATCH) {
                const result = await api.uploadCheck(hashes.slice(i, i + CHECK_BATCH), { signal });
                for (const hash of result.known) current.known.add(hash);
            }
            current.checked = true;
        } catch (error) {
            if (signal.aborted || error.name === "AbortError") return;
            current.known.clear();
            current.checkFailed = true;
        }
        if (!signal.aborted) updateReady(current);
    }

    async function prepare(source) {
        selection?.controller.abort();
        const current = {
            controller: new AbortController(), photos: [], skipped: [], folderName: null,
            hashes: new Map(), known: new Set(), checked: false, checkFailed: false,
        };
        selection = current;
        chooseError.hidden = true;
        await settingsLoaded;
        let collected;
        try {
            collected = await collectFiles(source, { maxBytes });
        } catch {
            if (selection === current) showError("Could not read those files.");
            return;
        }
        if (selection !== current || current.controller.signal.aborted) return;
        Object.assign(current, collected);
        if (!current.photos.length && !current.skipped.length) {
            showError("That folder is empty.");
            return;
        }
        renderReady(current);
        showStep("ready");
        await checkLibrary(current);
    }

    find("#pick-photo").addEventListener("click", () => fileInput.click());
    find("#pick-folder").addEventListener("click", () => folderInput.click());
    for (const input of [fileInput, folderInput]) {
        input.addEventListener("change", () => {
            const files = [...input.files];
            input.value = "";
            if (files.length) void prepare(files);
        });
    }
    // Keep a drop anywhere on the panel from opening the file in the tab.
    for (const type of ["dragover", "drop"]) dialog.addEventListener(type, (event) => event.preventDefault());
    drop.addEventListener("dragover", () => drop.classList.add("dragover"));
    drop.addEventListener("dragleave", (event) => {
        if (!drop.contains(event.relatedTarget)) drop.classList.remove("dragover");
    });
    drop.addEventListener("drop", (event) => {
        drop.classList.remove("dragover");
        const items = [...event.dataTransfer.items].filter((item) => item.kind === "file");
        if (items.length !== 1) showError("Drop one photo or one folder at a time.");
        else void prepare(entriesFrom(event.dataTransfer)); // read synchronously, before any await
    });
    find("#upload-change").addEventListener("click", () => {
        selection?.controller.abort();
        selection = null;
        revokePreviews();
        showStep("choose");
    });
    toggleSkipped.addEventListener("click", () => {
        skippedList.hidden = !skippedList.hidden;
        toggleSkipped.textContent = skippedList.hidden ? "Show" : "Hide";
        toggleSkipped.setAttribute("aria-expanded", String(!skippedList.hidden));
    });
    albumSelect.addEventListener("change", async () => {
        if (albumSelect.value === "new") {
            albumSelect.value = albumValue;
            const album = await newAlbumDialog();
            if (album && dialog.open) {
                const option = h("option", { value: String(album.id) });
                option.textContent = album.name;
                albumSelect.append(option);
                albumSelect.value = String(album.id);
            }
        }
        albumValue = albumSelect.value;
        if (selection) updateReady(selection);
    });
    for (const button of dialog.querySelectorAll("[data-close]")) {
        button.addEventListener("click", () => dialog.close());
    }
    start.addEventListener("click", () => {
        const current = selection;
        if (!current || start.disabled) return;
        const files = filesToSend(current);
        startUpload({
            files,
            albumId: chosenAlbum(),
            name: find("#ready-name").textContent,
            known: current.photos.length - files.length,
            skipped: current.skipped.length,
        });
        dialog.close();
    });

    const state = {
        close() {
            if (dialog.open) dialog.close();
        },
    };
    dialog.addEventListener("close", () => {
        controller.abort();
        selection?.controller.abort();
        revokePreviews();
        dialog.remove();
        if (panel === state) panel = null;
        if (opener?.isConnected) opener.focus();
    }, { once: true });
    document.getElementById("app").append(dialog);
    dialog.showModal();
    showStep("choose");
    return state;
}

function startUpload({ files, albumId, name, known, skipped }) {
    upload?.close();
    const queue = new UploadQueue({ send: sendFile, health: () => api.health() });
    const card = cloneTemplate("upload-card-template").firstElementChild;
    const find = (selector) => card.querySelector(selector);
    const title = find("h2");
    const icon = find(".status-icon");
    const progress = find(".upload-card-progress");
    const bar = find(".upload-progress");
    const speed = find("#upload-card-speed");
    const message = find("#upload-card-message");
    const summary = find(".upload-card-summary");
    const pause = find("#upload-card-pause");
    const resume = find("#upload-card-resume");
    const cancel = find("#upload-card-cancel");
    const view = find("#upload-card-view");
    const closeButton = find("#upload-card-close");
    const startedAt = performance.now();
    let latest = { done: 0, total: files.length, doneBytes: 0, totalBytes: 0 };
    let rate = { time: startedAt, bytes: 0 };
    let closed = false;

    function setIcon(kind) {
        icon.classList.toggle("done-icon", kind === "done");
        icon.classList.toggle("upload-problem-icon", kind === "problem");
        for (const svg of icon.querySelectorAll("svg")) svg.hidden = !svg.classList.contains(`upload-card-${kind}`);
    }

    function renderProgress(next) {
        if (closed) return;
        latest = next;
        const { done, total, doneBytes, totalBytes } = next;
        bar.firstElementChild.style.width = `${totalBytes ? doneBytes / totalBytes * 100 : 0}%`;
        bar.setAttribute("aria-valuemax", String(total));
        bar.setAttribute("aria-valuenow", String(done));
        find("#upload-card-count").textContent =
            `${count.format(done)} of ${count.format(total)} · ${formatBytes(doneBytes)} of ${formatBytes(totalBytes)}`;
        if (queue.state !== "running") return;
        const seconds = (performance.now() - rate.time) / 1000;
        const perSecond = seconds > 1 ? (doneBytes - rate.bytes) / seconds : 0;
        if (perSecond > 0) {
            const left = (totalBytes - doneBytes) / perSecond;
            const remaining = left < 60 ? "less than a minute left" : `about ${Math.round(left / 60)} min left`;
            speed.textContent = `${formatBytes(perSecond)}/s · ${remaining}`;
        } else {
            speed.textContent = "Uploading…";
        }
    }

    function finish(state) {
        const { added, duplicate, restored, failed } = queue.counts;
        activityButton()?.classList.remove("indexing");
        const inLibrary = known + duplicate;
        const lines = {
            "#upload-card-known": [
                inLibrary && `${count.format(inLibrary)} already in your library ${albumId !== null ? "(added to the album)" : "(skipped)"}`,
                restored && `${count.format(restored)} restored from Trash`,
            ].filter(Boolean).join(" · "),
            "#upload-card-skipped": skipped ? `${count.format(skipped)} skipped` : "",
            "#upload-card-failed": failed ? `${plural(failed, "photo")} failed to upload` : "",
            "#upload-card-time": state === "done" ? `Took ${formatDuration(performance.now() - startedAt)}` : "",
        };
        for (const [selector, text] of Object.entries(lines)) {
            find(selector).textContent = text;
            find(selector).hidden = !text;
        }
        const changed = added || restored || (albumId !== null && duplicate);
        summary.hidden = false;
        view.hidden = !changed;
        view.href = albumId !== null ? `#/album/${albumId}` : "#/photos?view=all";
        progress.hidden = pause.hidden = resume.hidden = cancel.hidden = true;
        closeButton.hidden = false;
        void refreshCounts();
        if (changed) window.dispatchEvent(new CustomEvent("app:library-changed", { detail: { albumId } }));
    }

    function renderState(state) {
        if (closed) return;
        const added = queue.counts.added + queue.counts.restored;
        message.hidden = true;
        if (state === "running" || state === "paused") {
            setIcon("running");
            title.textContent = state === "paused" ? `Upload paused · ${name}` : `Uploading from ${name}`;
            progress.hidden = cancel.hidden = pause.hidden = false;
            resume.hidden = true;
            pause.textContent = state === "paused" ? "Resume" : "Pause";
            if (state === "paused") speed.textContent = "Upload paused";
            rate = { time: performance.now(), bytes: latest.doneBytes };
        } else if (state === "offline") {
            setIcon("problem");
            title.textContent = "Upload stopped: connection lost";
            message.textContent = `${count.format(latest.done)} of ${count.format(latest.total)} uploaded. ` +
                "The rest will continue when OpenPhoto is back, or you can resume now.";
            message.hidden = false;
            progress.hidden = pause.hidden = true;
            resume.hidden = cancel.hidden = false;
        } else if (state === "done") {
            setIcon("done");
            title.textContent = `Added ${plural(added, "photo")}`;
            finish(state);
        } else if (state === "cancelled" || state === "stopped") {
            setIcon("problem");
            title.textContent = state === "cancelled" ? "Upload cancelled" : "Upload stopped";
            const reason = state === "cancelled" ? ""
                : queue.error?.status === 507 ? "The photo storage folder is full. Free up space, then upload the rest."
                    : queue.error?.message ?? "OpenPhoto could not store the upload.";
            message.textContent = [`${plural(added, "photo")} added.`, reason].filter(Boolean).join(" ");
            message.hidden = false;
            finish(state);
        }
    }

    pause.addEventListener("click", () => {
        if (queue.state === "paused") queue.resume();
        else queue.pause();
    });
    resume.addEventListener("click", () => queue.resume());
    cancel.addEventListener("click", () => queue.cancel());
    find("#upload-card-activity").addEventListener("click", (event) => {
        // Keep this click from reaching the document handler that closes open popovers.
        event.stopPropagation();
        activityButton()?.click();
    });

    const current = {
        queue,
        card,
        close() {
            closed = true;
            card.remove();
            activityButton()?.classList.remove("indexing");
            if (upload === current) upload = null;
        },
    };
    closeButton.addEventListener("click", () => current.close());
    view.addEventListener("click", () => current.close());
    upload = current;
    queue.on("progress", renderProgress);
    queue.on("state", renderState);
    document.getElementById("app").append(card);
    activityButton()?.classList.add("indexing");
    renderState("running");
    queue.add(files, { albumId: albumId ?? undefined, batch: batchId(), skipped });
}
