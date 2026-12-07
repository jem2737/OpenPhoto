let accessKey = null;
let unauthorizedHandler = null;
let lastUnauthorizedKey;
let lastUnauthorizedAt = -Infinity;

// An upload with no progress and no response for this long is treated as a lost connection.
export const timeouts = { uploadStallMs: 60000 };

export class ApiError extends Error {
    constructor(status, code, message) {
        super(message);
        this.name = "ApiError";
        this.status = status;
        this.code = code;
    }
}

export function useKey(key) {
    accessKey = key;
}

export function authHeader() {
    return accessKey ? { Authorization: `Bearer ${accessKey}` } : {};
}

export function onUnauthorized(fn) {
    unauthorizedHandler = fn;
    lastUnauthorizedAt = -Infinity;
}

async function send(path, { method = "GET", query, json, signal } = {}) {
    const href = new URL(`/api/v1${path}`, window.location.origin);
    for (const [name, value] of Object.entries(query ?? {})) {
        if (value != null) href.searchParams.set(name, value);
    }
    const headers = authHeader();
    if (json !== undefined) headers["Content-Type"] = "application/json";
    const sentKey = accessKey;
    let response;
    try {
        response = await fetch(href.pathname + href.search, { method, headers, body: JSON.stringify(json), signal });
    } catch (error) {
        if (signal?.aborted || error.name === "AbortError") throw error;
        throw new ApiError(null, "network", "Could not reach OpenPhoto.");
    }
    if (response.ok) return response;

    let details = null;
    try {
        details = await response.json();
    } catch (error) {
        if (signal?.aborted || error.name === "AbortError") throw error;
    }
    throw responseError(response.status, details, sentKey);
}

function responseError(status, details, sentKey) {
    // A 401 only counts when it answers the key still in use; older requests are ignored.
    if (status === 401 && sentKey === accessKey && unauthorizedHandler) {
        const now = performance.now();
        if (lastUnauthorizedKey !== sentKey || now - lastUnauthorizedAt >= 2000) {
            lastUnauthorizedKey = sentKey;
            lastUnauthorizedAt = now;
            unauthorizedHandler(sentKey);
        }
    }
    const validError = typeof details?.error === "string" && typeof details?.message === "string";
    return new ApiError(
        status,
        validError ? details.error : "invalid_response",
        validError ? details.message : `OpenPhoto returned HTTP ${status}.`,
    );
}

// Uploads use XHR because fetch cannot report upload progress.
export function uploadFile(file, query, { onProgress, signal } = {}) {
    return new Promise((resolve, reject) => {
        if (signal?.aborted) {
            reject(new DOMException("Upload cancelled", "AbortError"));
            return;
        }
        const href = new URL("/api/v1/uploads", window.location.origin);
        for (const [name, value] of Object.entries(query)) {
            if (value != null && value !== "") href.searchParams.set(name, value);
        }
        const sentKey = accessKey;
        const xhr = new XMLHttpRequest();
        let stalled = false;
        let watchdog;
        const kick = () => {
            clearTimeout(watchdog);
            watchdog = setTimeout(() => {
                stalled = true;
                xhr.abort();
            }, timeouts.uploadStallMs);
        };
        xhr.open("POST", href.pathname + href.search);
        for (const [name, value] of Object.entries(authHeader())) xhr.setRequestHeader(name, value);
        xhr.upload.addEventListener("progress", (event) => {
            kick();
            onProgress?.(event.loaded);
        });
        const cancel = () => xhr.abort();
        const cleanup = () => {
            clearTimeout(watchdog);
            signal?.removeEventListener("abort", cancel);
        };
        xhr.addEventListener("loadend", cleanup, { once: true });
        xhr.addEventListener("load", () => {
            let details = null;
            try {
                details = JSON.parse(xhr.responseText);
            } catch {
                // Reported below as an invalid response.
            }
            if (xhr.status >= 200 && xhr.status < 300) {
                if (details && typeof details === "object") resolve(details);
                else reject(new ApiError(xhr.status, "invalid_response", "OpenPhoto did not return valid JSON."));
            } else {
                reject(responseError(xhr.status, details, sentKey));
            }
        });
        xhr.addEventListener("error", () => {
            reject(new ApiError(null, "network", "Could not reach OpenPhoto."));
        });
        xhr.addEventListener("abort", () => {
            if (stalled) reject(new ApiError(null, "network", "The upload stalled."));
            else reject(new DOMException("Upload cancelled", "AbortError"));
        });
        signal?.addEventListener("abort", cancel, { once: true });
        kick();
        try {
            xhr.send(file);
        } catch (error) {
            cleanup();
            reject(error);
        }
    });
}

export async function request(path, options) {
    const response = await send(path, options);
    if (response.status === 204) return null;
    try {
        return await response.json();
    } catch (error) {
        if (options?.signal?.aborted || error.name === "AbortError") throw error;
        throw new ApiError(response.status, "invalid_response", "OpenPhoto did not return valid JSON.");
    }
}

export async function blob(path, options) {
    const response = await send(path, options);
    try {
        return await response.blob();
    } catch (error) {
        if (options?.signal?.aborted || error.name === "AbortError") throw error;
        throw new ApiError(null, "network", "Could not read the file from OpenPhoto.");
    }
}

function idSegment(id) {
    let n;
    try {
        n = Number(id);
    } catch {
        n = NaN;
    }
    if (!Number.isSafeInteger(n) || n <= 0) {
        throw new ApiError(null, "invalid_argument", "Expected a positive safe integer ID.");
    }
    return encodeURIComponent(String(n));
}

export const health = (options) => request("/health", options);
export const stats = (options) => request("/stats", options);
export const timeline = (options) => request("/timeline", options);
export const photos = ({ cursor, month, limit, signal } = {}) => request("/photos", { query: { cursor, month, limit }, signal });
export const photo = async (id, options) => request(`/photos/${idSegment(id)}`, options);
export const photoFile = async (id, { download = false, signal } = {}) =>
    blob(`/photos/${idSegment(id)}/file`, { query: download ? { download: 1 } : undefined, signal });
export const thumbnail = async (id, size, options) => blob(`/photos/${idSegment(id)}/thumb`, { ...options, query: { size } });
export const search = (q, { offset, limit, signal } = {}) => request("/search", { query: { q, offset, limit }, signal });
export const similar = (ref, { offset, limit, signal } = {}) => request("/similar", { query: { ref, offset, limit }, signal });
export const warmUp = (options) => request("/warm-up", { ...options, method: "POST" });
export const setFavorite = async (id, on, options) => request(`/photos/${idSegment(id)}/favorite`, { ...options, method: on ? "PUT" : "DELETE" });
export const favorites = ({ cursor, limit, signal } = {}) => request("/favorites", { query: { cursor, limit }, signal });

export const trashPhotos = (ids, options) => request("/photos/trash", { ...options, method: "POST", json: { ids } });
export const restorePhotos = (ids, options) => request("/photos/restore", { ...options, method: "POST", json: { ids } });
export const trashList = ({ cursor, limit, signal } = {}) => request("/trash", { query: { cursor, limit }, signal });
export const deleteForGood = (ids, options) => request("/trash/delete", { ...options, method: "POST", json: { ids } });
export const emptyTrash = (options) => request("/trash/empty", { ...options, method: "POST" });

export const albums = (sort, options) => request("/albums", { ...options, query: { sort } });
export const createAlbum = ({ name, description }, options) => request("/albums", { ...options, method: "POST", json: { name, description } });
export const album = async (id, options) => request(`/albums/${idSegment(id)}`, options);
export const updateAlbum = async (id, patch, options) => request(`/albums/${idSegment(id)}`, { ...options, method: "PATCH", json: patch });
export const deleteAlbum = async (id, options) => request(`/albums/${idSegment(id)}`, { ...options, method: "DELETE" });
export const albumPhotos = async (id, { sort, cursor, limit, signal } = {}) => request(`/albums/${idSegment(id)}/photos`, { query: { sort, cursor, limit }, signal });
export const addToAlbum = async (id, ids, options) => request(`/albums/${idSegment(id)}/photos`, { ...options, method: "POST", json: { ids } });
export const removeFromAlbum = async (id, ids, options) => request(`/albums/${idSegment(id)}/photos`, { ...options, method: "DELETE", json: { ids } });

export const uploadCheck = (hashes, options) => request("/uploads/check", { ...options, method: "POST", json: { sha256: hashes } });
export const activity = (options) => request("/activity", options);
export const power = (options) => request("/power", options);
export const settings = (options) => request("/settings", options);
export const updateSettings = (patch, options) => request("/settings", { ...options, method: "PATCH", json: patch });
export const newKey = (options) => request("/key", { ...options, method: "POST" });
export const indexStatus = (options) => request("/index/status", options);
export const startIndex = (folder, options) => request("/index", { ...options, method: "POST", json: { folder } });

// Each request accepts at most 1,000 photo IDs. Sum the API counts across batches.
export async function batchPhotoIds(ids, sendBatch) {
    // If a later batch fails, the thrown error carries the totals so far in error.partial.
    const totals = {};
    for (let start = 0; start < ids.length; start += 1000) {
        try {
            const counts = await sendBatch(ids.slice(start, start + 1000));
            for (const [field, count] of Object.entries(counts)) {
                totals[field] = (totals[field] ?? 0) + count;
            }
        } catch (error) {
            if (start > 0 && error && typeof error === "object") error.partial = totals;
            throw error;
        }
    }
    return totals;
}
