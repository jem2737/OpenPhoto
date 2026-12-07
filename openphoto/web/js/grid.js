import { monthKey, monthLabel } from "./dates.js";
import { cloneTemplate } from "./dom.js";
import { lazyImage, unlazyImage } from "./thumbs.js";

const number = new Intl.NumberFormat();

export function photoCountLabel(count) {
    return `${number.format(count)} ${count === 1 ? "photo" : "photos"}`;
}

function continueFrom(load, initialCursor) {
    if (initialCursor === null) return undefined;
    let cursor = initialCursor;
    let pending;
    return (signal) => {
        if (cursor === null) return Promise.resolve([]);
        pending ??= load(cursor, signal).then(({ photos, next_cursor }) => {
            cursor = next_cursor;
            return photos.map((photo) => photo.id);
        }).finally(() => { pending = null; });
        return pending;
    };
}

/**
 * Appends cursor pages to the container. For grouped grids, supply photos in month order.
 * @param {HTMLElement} container
 * @param {object} options
 * @param {(cursor: string|null, signal?: AbortSignal) => Promise<{photos: object[], next_cursor: string|null}>} [options.load]
 * For an ungrouped grid without a loader, setPhotos(photos) supplies the complete ordered list.
 * @param {"month"|"none"} options.groupBy
 * @param {boolean} options.selectable
 * @param {import("./thumbs.js").ThumbCache} options.cache
 * @param {(id: number, ids: number[]) => void} options.onOpen
 * @param {(tile: HTMLElement, photo: object) => void} [options.decorate] Adds per-tile content.
 * @param {Map<string, number>} [options.monthCounts] Totals for month headings.
 * @param {(group: HTMLElement) => void} [options.onGroup] Called when a month section is added.
 * @param {(selection: Set<number>) => void} [options.onSelectionChange]
 * @param {(photo: object, on: boolean) => Promise<void>} [options.onFavorite]
 * @param {HTMLElement} [options.empty] Shown when paging is exhausted and the grid is empty.
 * @param {HTMLElement} [options.root] Scroll container for the paging observer.
 * The returned continuation() captures the next cursor and yields additional IDs
 * after the grid is disposed. Loaders should honor the signal when one is supplied.
 * The returned setFavorite(id, on) updates the displayed heart after a successful write.
 * The selecting getter reports whether tile clicks toggle selection.
 */
export function photoGrid(container, {
    load, groupBy, selectable, cache, onOpen, decorate, monthCounts, onGroup,
    onSelectionChange, onFavorite, empty, root,
}) {
    const grouped = groupBy === "month";
    const content = cloneTemplate("photo-grid-template");
    const items = content.querySelector(".grid-items");
    const sentinel = content.querySelector(".grid-sentinel");
    const status = content.querySelector(".grid-status");
    const retry = status.querySelector("button");
    const message = status.querySelector("[role=status]");
    const tiles = new Map();
    const groups = new Map();
    const selection = new Set();
    let selectMode = false;
    let anchor = null;
    let cursor = null;
    let pageCount = 0;
    let exhausted = false;
    let disposed = false;
    let pending;
    let requests = new AbortController();

    container.classList.add("photo-grid");
    items.classList.add(grouped ? "groups" : "tiles");
    container.replaceChildren(content);

    const observer = new IntersectionObserver((entries) => {
        if (entries.some((entry) => entry.isIntersecting)) void nextPage();
    }, { root, rootMargin: "260px 0px" });
    retry.addEventListener("click", () => void nextPage());

    function showEmpty() {
        if (empty) empty.hidden = !exhausted || tiles.size > 0;
    }

    function updateGroup(group) {
        group.countLabel.textContent = photoCountLabel(monthCounts?.get(group.month) ?? group.items.childElementCount);
    }

    function groupFor(photo) {
        if (!grouped) return null;
        const month = photo.sort_date ? monthKey(photo.sort_date) : "";
        let group = groups.get(month);
        if (!group) {
            const section = cloneTemplate("photo-month-template").firstElementChild;
            section.dataset.month = month;
            section.querySelector(".month-label").textContent = month ? monthLabel(month) : "Date unknown";
            group = { month, section, items: section.querySelector(".tiles"), countLabel: section.querySelector(".photo-count") };
            groups.set(month, group);
            items.append(section);
            onGroup?.(section);
        }
        return group;
    }

    function updateSelection(id, entry) {
        const active = selection.has(id);
        entry.tile.classList.toggle("is-selected", active);
        entry.check.setAttribute("aria-pressed", active);
        if (selectMode) entry.open.setAttribute("aria-pressed", active);
        else entry.open.removeAttribute("aria-pressed");
    }

    function select(id, range) {
        const selected = !selection.has(id);
        let ids = [id];
        if (range && anchor !== null && tiles.has(anchor)) {
            const ordered = [...tiles.keys()];
            const start = ordered.indexOf(anchor);
            const end = ordered.indexOf(id);
            ids = ordered.slice(Math.min(start, end), Math.max(start, end) + 1);
        }
        for (const selectedId of ids) {
            if (selected) selection.add(selectedId);
            else selection.delete(selectedId);
            updateSelection(selectedId, tiles.get(selectedId));
        }
        anchor = id;
        onSelectionChange?.(selection);
    }

    function setFavorite(id, favorite) {
        const entry = tiles.get(id);
        if (!entry) return;
        entry.photo.favorite = favorite;
        const action = favorite ? "Remove from Favorites" : "Add to Favorites";
        entry.heart.setAttribute("aria-pressed", favorite);
        entry.heart.setAttribute("aria-label", `${action}: photo ${id}`);
        entry.heart.title = action;
    }

    function updateSelectMode(id, entry) {
        entry.open.setAttribute("aria-label", `${selectMode ? "Select" : "Open"} photo ${id}`);
        entry.check.hidden = !selectable;
        updateSelection(id, entry);
    }

    function appendPhoto(photo) {
        const { id, width, height } = photo;
        if (tiles.has(id)) return;
        const tile = cloneTemplate("photo-tile-template").firstElementChild;
        const img = tile.querySelector("img");
        const open = tile.querySelector(".tile-open");
        const check = tile.querySelector(".check");
        const heart = tile.querySelector(".tile-heart");
        const group = groupFor(photo);
        const entry = { tile, img, open, check, heart, photo, group };
        tile.dataset.photo = id;
        tile.style.setProperty("--ar", width > 0 && height > 0 ? width / height : 1);
        check.setAttribute("aria-label", `Select photo ${id}`);
        tiles.set(id, entry);
        updateSelectMode(id, entry);
        open.addEventListener("click", (event) => {
            if (selectMode) select(id, event.shiftKey);
            else onOpen(id, [...tiles.keys()]);
        });
        check.addEventListener("click", (event) => {
            if (!selectMode) setSelectMode(true);
            select(id, event.shiftKey);
        });
        if (onFavorite) {
            heart.hidden = false;
            setFavorite(id, Boolean(photo.favorite));
            heart.addEventListener("click", async () => {
                heart.disabled = true;
                try {
                    await onFavorite(photo, !photo.favorite);
                } finally {
                    heart.disabled = false;
                }
            });
        }
        decorate?.(tile, photo);
        (group?.items ?? items).append(tile);
        lazyImage(img, id, 256, cache);
        return group;
    }

    function nextPage() {
        if (disposed || exhausted || !load) return Promise.resolve();
        if (pending) return pending;
        const { signal } = requests;
        const pageCursor = cursor;
        observer.unobserve(sentinel);
        sentinel.hidden = true;
        container.setAttribute("aria-busy", "true");
        retry.hidden = true;
        status.hidden = false;
        message.textContent = "Loading photos…";
        pending = Promise.resolve().then(async () => {
            try {
                const page = await load(pageCursor, signal);
                if (signal.aborted) return;
                const changedGroups = new Set();
                for (const photo of page.photos) {
                    const group = appendPhoto(photo);
                    if (group) changedGroups.add(group);
                }
                for (const group of changedGroups) updateGroup(group);
                cursor = page.next_cursor;
                exhausted = cursor === null;
                pageCount++;
                status.hidden = true;
                sentinel.hidden = exhausted;
                if (!exhausted) observer.observe(sentinel);
                showEmpty();
            } catch (error) {
                if (signal.aborted || error?.status === 401) return;
                message.textContent = "Could not load photos.";
                retry.hidden = false;
            } finally {
                if (!signal.aborted) {
                    container.removeAttribute("aria-busy");
                    pending = null;
                }
            }
        });
        return pending;
    }

    function setSelectMode(on) {
        const next = selectable && on;
        if (next === selectMode) return;
        selectMode = next;
        items.classList.toggle("selecting", selectMode);
        if (!selectMode) {
            selection.clear();
            anchor = null;
        }
        for (const [id, entry] of tiles) updateSelectMode(id, entry);
        onSelectionChange?.(selection);
    }

    function remove(ids) {
        let selectionChanged = false;
        for (const id of ids) {
            const entry = tiles.get(id);
            if (!entry) continue;
            const { tile, img, group } = entry;
            unlazyImage(img);
            tile.remove();
            tiles.delete(id);
            if (selection.delete(id)) selectionChanged = true;
            if (!group) continue;
            if (monthCounts?.has(group.month)) monthCounts.set(group.month, monthCounts.get(group.month) - 1);
            if (group.items.childElementCount) updateGroup(group);
            else {
                groups.delete(group.month);
                group.section.remove();
            }
        }
        if (selectionChanged) onSelectionChange?.(selection);
        showEmpty();
    }

    function setPhotos(photos) {
        const ids = new Set(photos.map(({ id }) => id));
        remove([...tiles.keys()].filter((id) => !ids.has(id)));
        let position = items.firstElementChild;
        for (const photo of photos) {
            appendPhoto(photo);
            const entry = tiles.get(photo.id);
            if (entry.tile !== position) items.insertBefore(entry.tile, position);
            position = entry.tile.nextElementSibling;
            tiles.delete(photo.id);
            tiles.set(photo.id, entry);
        }
    }

    function clearPages() {
        requests.abort();
        observer.disconnect();
        for (const { img } of tiles.values()) unlazyImage(img);
        tiles.clear();
        groups.clear();
        selection.clear();
        anchor = null;
        items.replaceChildren();
        container.removeAttribute("aria-busy");
    }

    async function reload() {
        if (disposed) return;
        const pages = Math.max(1, pageCount);
        const scrollTop = root?.scrollTop;
        clearPages();
        const request = requests = new AbortController();
        cursor = null;
        exhausted = false;
        pending = null;
        pageCount = 0;
        showEmpty();
        onSelectionChange?.(selection);
        while (!request.signal.aborted && !exhausted && pageCount < pages) {
            const previous = pageCount;
            await nextPage();
            if (pageCount === previous) break;
        }
        if (root && !request.signal.aborted) root.scrollTop = scrollTop;
    }

    if (load) void nextPage();
    return {
        selection, reload, remove, setSelectMode, setFavorite, setPhotos,
        get selecting() { return selectMode; },
        continuation: () => continueFrom(load, cursor),
        dispose() {
            disposed = true;
            clearPages();
        },
    };
}
