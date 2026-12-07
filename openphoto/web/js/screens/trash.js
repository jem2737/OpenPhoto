import * as api from "../api.js";
import { refreshCounts } from "../chrome.js";
import { confirmDialog } from "../dialogs.js";
import { cloneTemplate, h, toast } from "../dom.js";
import { photoCountLabel, photoGrid } from "../grid.js";
import { go } from "../router.js";
import { setViewerContext } from "../viewer-context.js";
import { librarySelection } from "./library-selection.js";

function deletionSummary({ deleted, files_deleted, refused, failed, changed, orphaned }) {
    const parts = [`Deleted ${photoCountLabel(deleted)} for good`, `${files_deleted} ${files_deleted === 1 ? "file" : "files"} removed`];
    if (orphaned) parts.push(`${orphaned} missing ${orphaned === 1 ? "entry" : "entries"} cleared`);
    if (refused) parts.push(`${refused} refused`);
    if (failed) parts.push(`${failed} failed`);
    if (changed) parts.push(`${changed} changed on disk`);
    return parts.join(" · ");
}

export function render(main, { signal, thumbCache }) {
    const page = cloneTemplate("trash-template").firstElementChild;
    const empty = page.querySelector(".trash-empty");
    const container = page.querySelector(".trash-grid");
    const notice = page.querySelector(".trash-notice");
    const total = page.querySelector("#trash-total");
    const emptyTrash = page.querySelector("#empty-trash");
    const restore = h("button", { type: "button", id: "restore-selected" }, "Restore");
    const permanentlyDelete = h("button", {
        type: "button", id: "delete-selected", class: "danger-text", "aria-haspopup": "dialog",
    }, "Delete for good");
    let busy = false;
    let trashCount = 0;
    let retention;

    const selection = librarySelection(main, {
        actions: [restore, permanentlyDelete],
        exit: () => grid.setSelectMode(false),
        signal,
    });
    main.classList.add("library-page");
    main.append(page);
    main.scrollTop = 0;

    function updateControls() {
        selection.update(grid.selection, { visible: grid.selecting, busy });
        emptyTrash.disabled = busy;
        total.textContent = photoCountLabel(trashCount);
        emptyTrash.hidden = trashCount === 0;
        notice.hidden = trashCount === 0 || retention == null;
    }

    const grid = photoGrid(container, {
        load: (cursor, signal) => api.trashList({ cursor, signal }),
        groupBy: "none",
        selectable: true,
        cache: thumbCache,
        root: main,
        empty,
        decorate(tile, { id, days_left }) {
            const badge = h("span", { class: "trash-expiry", id: `trash-expiry-${id}` },
                days_left === null ? "Date unknown"
                    : days_left ? `${days_left} ${days_left === 1 ? "day" : "days"} left` : "Deleting soon");
            badge.classList.toggle("expiring", days_left !== null && days_left < 3);
            const open = tile.querySelector(".tile-open");
            open.setAttribute("aria-describedby", badge.id);
            open.append(badge);
        },
        onSelectionChange: updateControls,
        onOpen(id, ids) {
            setViewerContext({
                ids, label: "Trash", loadMore: grid.continuation(),
                remove: () => void refreshList(),
            });
            go("photo", { id });
        },
    });

    async function updateTotal() {
        try {
            const stats = await api.stats({ signal });
            if (!signal.aborted) {
                trashCount = stats.trash;
                updateControls();
            }
            return true;
        } catch {
            // The trash list remains available if the separate count request fails.
            return false;
        }
    }

    async function refreshList() {
        if (signal.aborted) return;
        grid.setSelectMode(false);
        const [, counted] = await Promise.all([grid.reload(), updateTotal()]);
        return counted;
    }

    async function changeTrash({ ids, confirm, mutate, summarize, partial, fresh }) {
        if (busy || signal.aborted) return;
        busy = true;
        updateControls();
        try {
            if (fresh) {
                // The server empties whatever is in trash now, so confirm the current count.
                const counted = await refreshList();
                if (signal.aborted) return;
                if (!counted) {
                    toast("Could not check the trash. Try again.");
                    return;
                }
                if (trashCount === 0) return;
            }
            const options = typeof confirm === "function" ? confirm() : confirm;
            if (options && !await confirmDialog(options)) return;
            if (signal.aborted) return;
            try {
                const result = ids ? await api.batchPhotoIds(ids, mutate) : await mutate();
                if (!signal.aborted) toast(summarize(result));
            } catch (error) {
                if (error.partial && partial && !signal.aborted && error.status !== 401) {
                    error.message = `${partial(error.partial)}, then failed: ${error.message}`;
                }
                throw error;
            } finally {
                await Promise.all([refreshList(), refreshCounts()]);
            }
        } catch (error) {
            if (!signal.aborted && error.status !== 401) toast(error.message);
        } finally {
            busy = false;
            if (!signal.aborted) updateControls();
        }
    }

    const body = "The photo files are deleted from the server's disk. This can't be undone.";
    restore.addEventListener("click", () => void changeTrash({
        ids: [...grid.selection],
        mutate: api.restorePhotos,
        summarize: ({ restored }) => `Restored ${photoCountLabel(restored)}`,
        partial: ({ restored = 0 }) => `Restored ${photoCountLabel(restored)}`,
    }));
    permanentlyDelete.addEventListener("click", () => void changeTrash({
        ids: [...grid.selection],
        confirm: {
            title: `Delete ${photoCountLabel(grid.selection.size)} for good?`,
            body,
            confirm: "Delete for good",
            danger: true,
        },
        mutate: api.deleteForGood,
        summarize: deletionSummary,
        partial: ({ deleted = 0 }) => `Deleted ${photoCountLabel(deleted)} for good`,
    }));
    emptyTrash.addEventListener("click", () => void changeTrash({
        fresh: true,
        confirm: () => ({
            title: `Delete ${photoCountLabel(trashCount)} for good?`,
            body,
            confirm: "Delete for good",
            danger: true,
            checkbox: "I understand these files will be gone for good",
        }),
        mutate: api.emptyTrash,
        summarize: deletionSummary,
    }));

    void updateTotal();
    api.settings({ signal }).then(({ trash_days }) => {
        if (signal.aborted) return;
        retention = trash_days;
        page.querySelector(".trash-retention").textContent = `${retention} days`;
        page.querySelector(".trash-empty-retention").textContent = `for ${retention} days `;
        updateControls();
    }).catch((error) => {
        if (!signal.aborted && error.status !== 401) toast(error.message);
    });
    return () => {
        selection.dispose();
        grid.dispose();
        main.classList.remove("library-page");
    };
}
