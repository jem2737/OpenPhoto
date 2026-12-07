// Same list as IMAGE_EXTENSIONS in openphoto/image_processor/image_loader.py.
export const PHOTO_EXTENSIONS = [".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif"];
// Each file is sent at most 3 times in total (the first send plus 2 retries after going offline).
const MAX_SENDS = 3;
const relativePaths = new WeakMap();

export function isPhotoName(name) {
    const dot = name.lastIndexOf(".");
    return dot > 0 && PHOTO_EXTENSIONS.includes(name.slice(dot).toLowerCase());
}

// The path inside the chosen folder, or "" for a single photo.
export function relativePath(file) {
    return relativePaths.get(file) ?? file.webkitRelativePath ?? "";
}

function readEntries(reader) {
    return new Promise((resolve, reject) => reader.readEntries(resolve, reject));
}

function entryFile(entry) {
    return new Promise((resolve, reject) => entry.file(resolve, reject));
}

async function walk(entry, found, skipped) {
    if (entry.isFile) {
        try {
            const file = await entryFile(entry);
            relativePaths.set(file, entry.fullPath.replace(/^\/+/, ""));
            found.push(file);
        } catch {
            skipped.push({ name: entry.name, reason: "unreadable" });
        }
        return;
    }
    if (!entry.isDirectory) return;
    const reader = entry.createReader();
    try {
        // readEntries returns the folder in batches until it returns an empty one.
        for (let batch = await readEntries(reader); batch.length; batch = await readEntries(reader)) {
            for (const child of batch) await walk(child, found, skipped);
        }
    } catch {
        skipped.push({ name: entry.name, reason: "unreadable" });
    }
}

// Read the dropped entries synchronously: a DataTransfer empties after the drop event's first await.
export function entriesFrom(dataTransfer) {
    const entries = [];
    const files = [];
    for (const item of Array.from(dataTransfer?.items ?? [])) {
        if (item.kind !== "file") continue;
        const entry = item.webkitGetAsEntry?.();
        if (entry) entries.push(entry);
        else {
            const file = item.getAsFile();
            if (file) files.push(file);
        }
    }
    if (!entries.length && !files.length) files.push(...(dataTransfer?.files ?? []));
    return { entries, files };
}

// `source` is a FileList or array, a DataTransfer, or the result of entriesFrom().
export async function collectFiles(source, { maxBytes = Infinity } = {}) {
    const found = [];
    const skipped = [];
    let folderName = null;
    if (Array.isArray(source?.entries) || source?.items) {
        const { entries, files } = Array.isArray(source.entries) ? source : entriesFrom(source);
        found.push(...files);
        for (const entry of entries) {
            if (entry.isDirectory) folderName ??= entry.name;
            await walk(entry, found, skipped);
        }
    } else {
        for (const file of Array.from(source ?? [])) {
            found.push(file);
            if (file.webkitRelativePath) folderName ??= file.webkitRelativePath.split("/")[0];
        }
    }

    const photos = [];
    for (const file of found) {
        if (!isPhotoName(file.name)) skipped.push({ name: file.name, reason: "not_a_photo" });
        else if (file.size > maxBytes) skipped.push({ name: file.name, reason: "too_large" });
        else photos.push(file);
    }
    return { photos, skipped, folderName };
}

function isOffline(error) {
    return error?.status == null || (error.status >= 500 && error.status !== 507);
}

export class UploadQueue {
    constructor({ send, health, concurrency = 2, pollMs = 3000 }) {
        this.send = send;
        this.health = health;
        this.concurrency = concurrency;
        this.pollMs = pollMs;
        this.state = "idle";
        this.error = null;
        this.counts = { added: 0, duplicate: 0, restored: 0, failed: 0, skipped: 0 };
        this.items = [];
        this.active = new Set();
        this.listeners = { progress: [], item: [], state: [] };
        this.pollTimer = null;
    }

    on(event, fn) {
        this.listeners[event].push(fn);
    }

    emit(event, value) {
        for (const fn of this.listeners[event]) fn(value);
    }

    setState(state) {
        if (this.state === state) return;
        this.state = state;
        this.emit("state", state);
    }

    get finished() {
        return ["done", "cancelled", "stopped"].includes(this.state);
    }

    // `skipped` counts files the caller left out before queueing (not photos, too large).
    add(files, { albumId, batch, skipped = 0 } = {}) {
        if (this.finished) return;
        for (const file of files) {
            this.items.push({
                file, status: "pending", attempts: 0, loaded: 0, controller: null,
                params: { albumId, batch, relativePath: relativePath(file) },
            });
        }
        this.counts.skipped += skipped;
        if (this.state === "idle") this.setState("running");
        this.progress();
        this.pump();
    }

    pause() {
        if (this.state !== "running" && this.state !== "offline") return;
        clearTimeout(this.pollTimer);
        this.setState("paused");
    }

    resume() {
        if (this.state === "paused") {
            this.setState("running");
            this.pump();
        } else if (this.state === "offline") {
            clearTimeout(this.pollTimer);
            void this.checkHealth();
        }
    }

    cancel() {
        if (this.finished) return;
        clearTimeout(this.pollTimer);
        this.setState("cancelled");
        for (const item of this.active) item.controller.abort();
    }

    progress() {
        let doneBytes = 0;
        let totalBytes = 0;
        let done = 0;
        for (const item of this.items) {
            totalBytes += item.file.size;
            if (item.status === "done" || item.status === "failed") {
                done++;
                doneBytes += item.file.size;
            } else if (item.status === "sending") {
                doneBytes += Math.min(item.loaded, item.file.size);
            }
        }
        this.emit("progress", { done, total: this.items.length, doneBytes, totalBytes });
    }

    pump() {
        while (this.state === "running" && this.active.size < this.concurrency) {
            const item = this.items.find((candidate) => candidate.status === "pending");
            if (!item) break;
            void this.start(item);
        }
        if (this.active.size === 0 && (this.state === "running" || this.state === "paused") &&
            !this.items.some((item) => item.status === "pending")) {
            this.setState("done");
        }
    }

    async start(item) {
        item.status = "sending";
        item.loaded = 0;
        item.attempts++;
        item.controller = new AbortController();
        this.active.add(item);
        try {
            const result = await this.send(item.file, item.params, (loaded) => {
                item.loaded = loaded;
                this.progress();
            }, item.controller.signal);
            if (this.state === "cancelled") return;
            item.status = "done";
            item.result = result;
            if (Object.hasOwn(this.counts, result?.status)) this.counts[result.status]++;
            this.emit("item", item);
        } catch (error) {
            if (this.state === "cancelled") return;
            this.failed(item, error);
        } finally {
            this.active.delete(item);
            if (!this.finished) {
                this.progress();
                this.pump();
            }
        }
    }

    failed(item, error) {
        item.error = error;
        if (isOffline(error) && item.attempts < MAX_SENDS) {
            // Resend from this file once the server answers again: dedup makes it safe.
            item.status = "pending";
            if (this.state === "running") {
                this.setState("offline");
                this.schedulePoll();
            }
            return;
        }
        item.status = "failed";
        this.counts.failed++;
        this.emit("item", item);
        if (error?.status === 413 || error?.status === 422 || isOffline(error)) return;
        // 507 (disk full) and anything unexpected (deleted album, key changed) stop the queue.
        this.error = error;
        clearTimeout(this.pollTimer);
        this.setState("stopped");
        for (const other of this.active) other.controller.abort();
    }

    schedulePoll() {
        clearTimeout(this.pollTimer);
        this.pollTimer = setTimeout(() => void this.checkHealth(), this.pollMs);
    }

    async checkHealth() {
        try {
            await this.health();
        } catch {
            if (this.state === "offline") this.schedulePoll();
            return;
        }
        if (this.state !== "offline") return;
        this.setState("running");
        this.pump();
    }
}
