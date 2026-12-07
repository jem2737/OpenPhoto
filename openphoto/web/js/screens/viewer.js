import * as api from "../api.js";
import { refreshCounts } from "../chrome.js";
import { formatTaken, monthKey } from "../dates.js";
import { albumPicker, confirmDialog } from "../dialogs.js";
import { cloneTemplate, h, toast } from "../dom.js";
import { env } from "../env.js";
import { formatRoute, go } from "../router.js";
import { lazyImage, unlazyImage } from "../thumbs.js";

const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });

function formatSize(bytes) {
    if (bytes >= 1_000_000) return `${number.format(bytes / 1_000_000)} MB`;
    if (bytes >= 1_000) return `${number.format(bytes / 1_000)} KB`;
    return `${number.format(bytes)} B`;
}

function showMetadata(page, detail) {
    page.querySelector("#photo-date").textContent = formatTaken(detail.taken_at);
    page.querySelector("#photo-name").textContent = detail.filename;
    page.querySelector("#photo-dimensions").textContent = detail.width && detail.height
        ? `${detail.width} × ${detail.height}`
        : "Unknown";
    page.querySelector("#photo-size").textContent = formatSize(detail.size);
    page.querySelector("#photo-folder").textContent = detail.folder;
    page.querySelector("#photo-added").textContent = detail.added_at ? `Added ${formatTaken(detail.added_at)}` : "";
    page.querySelector("#photo-searchable").hidden = !detail.embedded;
    page.querySelector("#photo-trashed").hidden = !detail.trashed_at;

    const { title, description, device_type: device } = detail.takeout ?? {};
    page.querySelector("#photo-device-row").hidden = !device;
    page.querySelector("#photo-device").textContent = device ?? "";
    page.querySelector("#photo-takeout").hidden = !title && !description;
    page.querySelector("#photo-title").textContent = title ?? "";
    page.querySelector("#photo-description").textContent = description ?? "";

    const albums = page.querySelector("#photo-albums");
    albums.replaceChildren();
    for (const album of detail.albums) {
        if (albums.childNodes.length) albums.append(", ");
        const link = h("a", { href: formatRoute("album", { id: album.id }) });
        link.textContent = album.name;
        albums.append(link);
    }
    if (!detail.albums.length) albums.append(h("span", {}, "Not in any album"));
}

function photoMonth({ taken_at, mtime }) {
    // A file without a capture date is grouped by UTC modification time in the timeline.
    return monthKey(taken_at ?? new Date(mtime * 1000).toISOString());
}

export function render(root, { signal, thumbCache, context: source, returnHash, back }) {
    const page = cloneTemplate("viewer-template").firstElementChild;
    const photoArea = page.querySelector(".viewer-photo");
    const image = page.querySelector("#viewer-image");
    const status = page.querySelector(".viewer-status");
    const strip = page.querySelector("#viewer-filmstrip");
    const previous = page.querySelector("#previous-photo");
    const next = page.querySelector("#next-photo");
    const info = page.querySelector("#viewer-info");
    const infoToggle = page.querySelector("#toggle-info");
    const metadata = page.querySelector(".viewer-metadata");
    const infoStatus = page.querySelector(".viewer-info-message");
    const share = page.querySelector("#viewer-share");
    const shareOptions = page.querySelector("#viewer-share-options");
    const send = page.querySelector("#viewer-send");
    const shareDownload = page.querySelector("#viewer-share-download");
    const more = page.querySelector("#viewer-more");
    const moreOptions = page.querySelector("#viewer-more-options");
    const download = page.querySelector("#viewer-download");
    const addAlbum = page.querySelector("#viewer-add-album");
    const similar = page.querySelector("#viewer-similar");
    const zoom = page.querySelector("#viewer-zoom");
    const favorite = page.querySelector("#viewer-favorite");
    const trash = page.querySelector("#viewer-trash");
    const restore = page.querySelector("#viewer-restore");
    const backLink = page.querySelector("#viewer-back");
    const thumbnails = new Map();
    const favoriteWrites = new Set();
    const context = source ?? { ids: [] };
    const backLabel = context.label ? `Back to ${context.label}` : "Back";

    let current;
    let idleTimer;
    let pendingMore;
    let needsNeighbors = !source;
    let drag;
    let panX = 0;
    let panY = 0;

    backLink.href = returnHash;
    backLink.title = backLabel;
    backLink.setAttribute("aria-label", backLabel);
    backLink.addEventListener("click", (event) => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        back();
    });

    function wake() {
        page.classList.remove("is-idle");
        clearTimeout(idleTimer);
        idleTimer = setTimeout(() => page.classList.add("is-idle"), 3000);
    }

    function setInfo(open) {
        info.inert = !open;
        infoToggle.setAttribute("aria-expanded", open);
        page.classList.toggle("info-open", open);
        if (!open) {
            wake();
            if (info.contains(document.activeElement)) infoToggle.focus();
        }
    }

    function setPopover(open) {
        for (const [trigger, popup] of [[share, shareOptions], [more, moreOptions]]) {
            popup.hidden = popup !== open;
            trigger.setAttribute("aria-expanded", !popup.hidden);
        }
    }

    function centerThumbnail() {
        const selected = thumbnails.get(current?.id);
        if (selected) strip.scrollLeft = selected.offsetLeft + (selected.offsetWidth - strip.clientWidth) / 2;
    }

    function updateArrows() {
        const index = context.ids.indexOf(current?.id);
        previous.disabled = index < 1 || current.trashing;
        next.disabled = current?.trashing || (!context.loadMore && (index < 0 || index === context.ids.length - 1));
    }

    function updateFilmstrip(center = false) {
        const ids = new Set(context.ids);
        for (const [id, button] of thumbnails) {
            if (ids.has(id)) continue;
            unlazyImage(button.firstElementChild);
            button.remove();
            thumbnails.delete(id);
        }

        let position = strip.firstElementChild;
        for (const id of ids) {
            let button = thumbnails.get(id);
            if (!button) {
                const thumbnail = h("img", { alt: "" });
                button = h("button", {
                    type: "button", "aria-label": `Open photo ${id}`, dataset: { photo: id },
                    onClick: () => navigate(id),
                }, thumbnail);
                thumbnails.set(id, button);
                lazyImage(thumbnail, id, 256, thumbCache);
            }
            if (button !== position) strip.insertBefore(button, position);
            position = button.nextElementSibling;
            if (id === current?.id) button.setAttribute("aria-current", "true");
            else button.removeAttribute("aria-current");
        }
        updateArrows();
        if (center) centerThumbnail();
    }

    function loadMore() {
        const load = context.loadMore;
        if (!load || signal.aborted || current?.trashing) return;
        pendingMore ??= Promise.resolve().then(() => load(signal)).then((ids) => {
            if (signal.aborted) return;
            if (!ids) {
                toast("Could not load more photos.");
                return;
            }
            if (!ids.length) context.loadMore = undefined;
            const known = new Set(context.ids);
            context.ids.push(...ids.filter((id) => !known.has(id)));
            updateFilmstrip();
        }).catch((error) => {
            if (!signal.aborted && error.status !== 401) toast("Could not load more photos.");
        }).finally(() => { pendingMore = null; });
        return pendingMore;
    }

    function maybeLoadMore() {
        const index = context.ids.indexOf(current?.id);
        if (index !== -1 && context.ids.length - index <= 3) void loadMore();
    }

    function navigate(id) {
        if (id != null && !current.trashing) go("photo", { id }, { replace: true });
    }

    async function step(direction) {
        const target = current;
        if (target.trashing) return;
        let index = context.ids.indexOf(target.id);
        if (direction === 1 && index === context.ids.length - 1) {
            await loadMore();
            if (current !== target || signal.aborted) return;
            index = context.ids.indexOf(target.id);
        }
        if (index !== -1) navigate(context.ids[index + direction]);
    }

    async function loadNeighbors(target) {
        const { signal: photoSignal } = target.controller;
        const month = photoMonth(target.detail);
        const ids = [];
        let cursor;
        let page = await api.photos({ month, signal: photoSignal });
        while (true) {
            ids.push(...page.photos.map(({ id }) => id));
            cursor = page.next_cursor;
            if (!cursor || ids.includes(target.id) || !page.photos.at(-1)?.sort_date.startsWith(month)) break;
            page = await api.photos({ cursor, signal: photoSignal });
        }
        if (photoSignal.aborted) return;
        if (!ids.includes(target.id)) ids.unshift(target.id);
        context.ids = ids;
        if (cursor) {
            context.loadMore = async (nextSignal) => {
                const result = await api.photos({ cursor, signal: nextSignal });
                cursor = result.next_cursor;
                if (!cursor) context.loadMore = undefined;
                return result.photos.map(({ id }) => id);
            };
        }
        needsNeighbors = false;
        updateFilmstrip(true);
        maybeLoadMore();
    }

    function updateActions() {
        const detail = current?.detail;
        share.disabled = more.disabled = !detail;
        send.disabled = download.disabled = shareDownload.disabled = !detail;
        zoom.disabled = !current?.thumbnailUrl;
        const trashed = detail?.trashed_at != null;
        favorite.hidden = addAlbum.hidden = trash.hidden = trashed;
        restore.hidden = !trashed;
        favorite.disabled = !detail || trashed || favoriteWrites.has(current.id);
        trash.disabled = !detail || trashed || current.trashing;
        restore.disabled = !trashed || current.trashing;
        addAlbum.disabled = !detail || trashed;
        favorite.setAttribute("aria-pressed", Boolean(detail?.favorite));
    }

    function report(error, message, requestSignal = signal) {
        if (!requestSignal.aborted && error.status !== 401) toast(message);
    }

    function releasePhoto() {
        if (!current) return;
        current.controller.abort();
        image.removeAttribute("src");
        for (const url of current.urls) URL.revokeObjectURL(url);
        current = null;
    }

    async function loadDetail(target) {
        const { signal: photoSignal } = target.controller;
        try {
            const detail = await api.photo(target.id, { signal: photoSignal });
            if (photoSignal.aborted) return;
            target.detail = detail;
            image.alt = detail.filename;
            showMetadata(page, detail);
            metadata.hidden = false;
            infoStatus.hidden = true;
            updateActions();
        } catch (error) {
            if (!photoSignal.aborted && error.status !== 401) infoStatus.textContent = "Could not load photo info.";
        }
        if (target.detail && needsNeighbors && !photoSignal.aborted) {
            try {
                await loadNeighbors(target);
            } catch (error) {
                report(error, "Could not load nearby photos.", photoSignal);
            }
        }
    }

    async function loadPreview(target) {
        const { signal: photoSignal } = target.controller;
        try {
            const blob = await api.thumbnail(target.id, 1600, { signal: photoSignal });
            if (photoSignal.aborted) return;
            target.thumbnailUrl = URL.createObjectURL(blob);
            target.urls.add(target.thumbnailUrl);
            image.src = target.thumbnailUrl;
            image.hidden = false;
            status.hidden = true;
            updateActions();
        } catch (error) {
            if (!photoSignal.aborted && error.status !== 401) status.textContent = "Could not load this photo.";
        }
    }

    function clampPan() {
        const limitX = Math.max(0, (image.naturalWidth - photoArea.clientWidth) / 2);
        const limitY = Math.max(0, (image.naturalHeight - photoArea.clientHeight) / 2);
        panX = Math.max(-limitX, Math.min(limitX, panX));
        panY = Math.max(-limitY, Math.min(limitY, panY));
        image.style.setProperty("--pan-x", `${panX}px`);
        image.style.setProperty("--pan-y", `${panY}px`);
    }

    function stopPan() {
        if (!drag) return;
        const { pointerId } = drag;
        drag = null;
        photoArea.classList.remove("is-panning");
        if (photoArea.hasPointerCapture(pointerId)) photoArea.releasePointerCapture(pointerId);
    }

    function setZoom(on) {
        stopPan();
        panX = panY = 0;
        clampPan();
        photoArea.classList.toggle("is-zoomed", on);
        zoom.setAttribute("aria-pressed", on);
        zoom.title = on ? "Zoom out" : "Zoom in";
    }

    async function toggleZoom() {
        const target = current;
        if (zoom.disabled || !target) return;
        const { signal: photoSignal } = target.controller;
        if (photoArea.classList.contains("is-zoomed")) {
            setZoom(false);
            image.src = target.thumbnailUrl;
            return;
        }
        zoom.disabled = true;
        try {
            if (!target.originalUrl) {
                const blob = await api.photoFile(target.id, { signal: photoSignal });
                if (photoSignal.aborted) return;
                const url = URL.createObjectURL(blob);
                target.urls.add(url);
                const original = new Image();
                original.src = url;
                try {
                    await original.decode();
                } catch (error) {
                    target.urls.delete(url);
                    URL.revokeObjectURL(url);
                    throw error;
                }
                if (photoSignal.aborted) return;
                target.originalUrl = url;
            }
            image.src = target.originalUrl;
            setZoom(true);
        } catch (error) {
            report(error, "Could not display the original photo.", photoSignal);
        } finally {
            if (!photoSignal.aborted) zoom.disabled = false;
        }
    }

    async function toggleFavorite() {
        const target = current;
        if (favorite.disabled || !target) return;
        favoriteWrites.add(target.id);
        updateActions();
        try {
            const { favorite: on } = await api.setFavorite(target.id, !target.detail.favorite);
            context.setFavorite?.(target.id, on);
            if (current?.id === target.id && current.detail) current.detail.favorite = on;
            await refreshCounts();
        } catch (error) {
            report(error, "Could not update Favorites.");
        } finally {
            favoriteWrites.delete(target.id);
            if (!signal.aborted) updateActions();
        }
    }

    async function changeTrash(restoring) {
        const target = current;
        if (!target || (restoring ? restore.disabled : trash.disabled)) return;
        const { signal: photoSignal } = target.controller;
        target.trashing = true;
        updateActions();
        updateArrows();
        try {
            if (!restoring) {
                const settings = await api.settings({ signal: photoSignal }).catch(() => null);
                if (photoSignal.aborted) return;
                const retention = settings ? ` for ${settings.trash_days} days` : "";
                const confirmed = await confirmDialog({
                    title: "Move to trash?",
                    body: `It disappears from your library and albums. You can restore it from Trash${retention}.`,
                    confirm: "Move to trash",
                    danger: true,
                });
                if (!confirmed || photoSignal.aborted) return;
            }
            await pendingMore;
            if (photoSignal.aborted) return;
            if (restoring) {
                await api.restorePhotos([target.id]);
                if (!photoSignal.aborted) toast("Restored 1 photo");
            } else {
                await api.trashPhotos([target.id]);
            }
            const index = context.ids.indexOf(target.id);
            if (index !== -1) context.ids.splice(index, 1);
            context.remove?.([target.id]);
            void refreshCounts();
            if (photoSignal.aborted) return;
            target.trashing = false;
            if (index === context.ids.length) await loadMore();
            if (photoSignal.aborted) return;
            const adjacent = context.ids[index] ?? context.ids[index - 1];
            if (adjacent != null) navigate(adjacent);
            else back();
        } catch (error) {
            report(error, restoring ? "Could not restore this photo." : "Could not move this photo to Trash.", photoSignal);
        } finally {
            target.trashing = false;
            if (!photoSignal.aborted) {
                updateArrows();
                updateActions();
            }
        }
    }

    async function downloadOriginal() {
        const target = current;
        if (!target?.detail) return;
        const { signal: photoSignal } = target.controller;
        setPopover(null);
        try {
            const blob = await api.photoFile(target.id, { download: true, signal: photoSignal });
            if (photoSignal.aborted) return;
            const url = URL.createObjectURL(blob);
            const link = h("a", { href: url, download: target.detail.filename });
            page.append(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (error) {
            report(error, "Could not download this photo.", photoSignal);
        }
    }

    function toggleShare() {
        if (!shareOptions.hidden) {
            setPopover(null);
            return;
        }
        // Test file sharing without reading or downloading the original.
        const probe = new File([], "photo.jpg", { type: "image/jpeg" });
        send.hidden = !env.secure || !env.canShare(probe);
        setPopover(shareOptions);
    }

    async function shareOriginal() {
        const target = current;
        if (!target?.detail || send.disabled) return;
        const { signal: photoSignal } = target.controller;
        send.disabled = true;
        try {
            if (!target.shareFile) {
                const blob = await api.photoFile(target.id, { signal: photoSignal });
                if (photoSignal.aborted) return;
                target.shareFile = new File([blob], target.detail.filename, { type: blob.type });
            }
            if (!env.canShare(target.shareFile)) {
                send.hidden = true;
                toast("Download this photo to share it.");
                return;
            }
            await navigator.share({ files: [target.shareFile] });
            if (!photoSignal.aborted) setPopover(null);
        } catch (error) {
            if (error.name !== "AbortError") report(error, "Could not share this photo. Try again or download it to share.", photoSignal);
        } finally {
            if (!photoSignal.aborted) send.disabled = false;
        }
    }

    const resize = new ResizeObserver(() => {
        centerThumbnail();
        clampPan();
    });
    resize.observe(strip);
    resize.observe(photoArea);
    page.addEventListener("pointermove", wake);
    page.addEventListener("pointerdown", wake);
    page.addEventListener("click", (event) => {
        if (!event.target.closest(".viewer-tools")) setPopover(null);
    });
    photoArea.addEventListener("dblclick", () => void toggleZoom());
    photoArea.addEventListener("pointerdown", (event) => {
        if (!photoArea.classList.contains("is-zoomed") || event.button !== 0 || !event.isPrimary) return;
        photoArea.setPointerCapture(event.pointerId);
        drag = { pointerId: event.pointerId, x: event.clientX - panX, y: event.clientY - panY };
        photoArea.classList.add("is-panning");
    });
    photoArea.addEventListener("pointermove", (event) => {
        if (drag?.pointerId !== event.pointerId) return;
        panX = event.clientX - drag.x;
        panY = event.clientY - drag.y;
        clampPan();
    });
    photoArea.addEventListener("lostpointercapture", stopPan);
    image.addEventListener("load", clampPan);
    strip.addEventListener("scroll", () => {
        if (strip.scrollWidth - strip.scrollLeft - strip.clientWidth < strip.clientWidth / 2) void loadMore();
    });
    previous.addEventListener("click", () => void step(-1));
    next.addEventListener("click", () => void step(1));
    zoom.addEventListener("click", () => void toggleZoom());
    favorite.addEventListener("click", () => void toggleFavorite());
    trash.addEventListener("click", () => void changeTrash(false));
    restore.addEventListener("click", () => void changeTrash(true));
    infoToggle.addEventListener("click", () => setInfo(info.inert));
    page.querySelector("#close-info").addEventListener("click", () => setInfo(false));
    page.querySelector(".viewer-scrim").addEventListener("click", () => setInfo(false));
    share.addEventListener("click", toggleShare);
    send.addEventListener("click", () => void shareOriginal());
    shareDownload.addEventListener("click", () => void downloadOriginal());
    more.addEventListener("click", () => setPopover(moreOptions.hidden ? moreOptions : null));
    download.addEventListener("click", () => void downloadOriginal());
    addAlbum.addEventListener("click", async () => {
        const target = current;
        setPopover(null);
        try {
            const album = await albumPicker({ ids: [target.id], thumbCache });
            if (album && current === target && !signal.aborted) await loadDetail(target);
        } catch (error) {
            report(error, "Could not open the album picker.");
        }
    });
    document.addEventListener("keydown", (event) => {
        if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey ||
            document.querySelector("dialog[open]") ||
            event.target.closest?.("input, textarea, select, [role=textbox]") ||
            event.target.isContentEditable) return;
        wake();
        const key = event.key.toLowerCase();
        if (key === "escape") {
            event.preventDefault();
            back();
        } else if (key === "arrowleft" || key === "arrowright") {
            event.preventDefault();
            void step(key === "arrowleft" ? -1 : 1);
        } else if (key === "f" && !event.repeat) {
            void toggleFavorite();
        } else if (key === "i" && !event.repeat) {
            setInfo(info.inert);
        }
    }, { signal });
    root.append(page);
    page.focus();

    return {
        show(id) {
            if (current?.id === id) return;
            releasePhoto();
            current = { id, controller: new AbortController(), urls: new Set() };
            if (!context.ids.includes(id)) context.ids.unshift(id);
            setZoom(false);
            setPopover(null);
            image.alt = `Photo ${id}`;
            image.hidden = true;
            status.textContent = "Loading photo…";
            status.hidden = false;
            metadata.hidden = true;
            infoStatus.textContent = "Loading photo info…";
            infoStatus.hidden = false;
            similar.href = formatRoute("search", { similar: id });
            updateActions();
            updateFilmstrip(true);
            wake();
            void loadDetail(current);
            void loadPreview(current);
            maybeLoadMore();
        },
        dispose() {
            clearTimeout(idleTimer);
            resize.disconnect();
            stopPan();
            releasePhoto();
            for (const button of thumbnails.values()) unlazyImage(button.firstElementChild);
            page.remove();
        },
    };
}
