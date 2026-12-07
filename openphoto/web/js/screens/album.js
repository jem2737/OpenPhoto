import * as api from "../api.js";
import { refreshCounts } from "../chrome.js";
import { dateRange } from "../dates.js";
import { albumFieldError, confirmDialog, pickAlbumPhotos } from "../dialogs.js";
import { cloneTemplate, h, toast } from "../dom.js";
import { photoCountLabel, photoGrid } from "../grid.js";
import { go } from "../router.js";
import { setViewerContext } from "../viewer-context.js";
import { librarySelection } from "./library-selection.js";

export function render(main, { params, signal, thumbCache }) {
    const { id } = params;
    const page = cloneTemplate("album-template").firstElementChild;
    const heading = page.querySelector(".album-head");
    const status = page.querySelector("[role=status]");
    const container = page.querySelector(".album-photos");
    const menu = page.querySelector("#album-menu");
    const menuButton = page.querySelector("#album-actions");
    const sort = page.querySelector("#photo-sort");
    const addButtons = [...page.querySelectorAll("[data-add-photos]")];
    for (const button of page.querySelectorAll("[data-upload]")) button.dataset.albumId = id;
    const title = page.querySelector("#album-title");
    const description = page.querySelector("#album-description");
    const remove = h("button", { type: "button", id: "remove-selected" }, "Remove from album");
    const setCover = h("button", { type: "button", id: "set-cover" }, "Set as cover");
    let album;
    let grid;
    let busy = false;
    let choosingCover = false;

    const selection = librarySelection(main, { actions: [remove, setCover], exit: exitSelection, signal });
    main.classList.add("library-page");
    main.append(page);
    main.scrollTop = 0;

    function renderAlbum(updated) {
        album = updated;
        title.querySelector("span").textContent = album.name;
        description.querySelector("span").textContent = album.description || "Add a description";
        const range = dateRange(album.date_from, album.date_to);
        page.querySelector("#album-meta").textContent = [photoCountLabel(album.count), range].filter(Boolean).join(" · ");
        sort.parentElement.hidden = album.count === 0;
        page.querySelector("#change-cover").disabled = album.count === 0;
    }

    function updateSelection(ids) {
        selection.update(ids, { visible: grid.selecting, busy });
        setCover.disabled = busy || ids.size !== 1;
        remove.hidden = choosingCover;
    }

    function exitSelection() {
        if (busy) return;
        choosingCover = false;
        grid.setSelectMode(false);
        updateSelection(grid.selection);
    }

    function setMenu(open) {
        menu.hidden = !open;
        menuButton.setAttribute("aria-expanded", open);
    }

    function report(error) {
        if (!signal.aborted && error.status !== 401) toast(error.message);
    }

    async function refreshAlbum() {
        try {
            const updated = await api.album(id, { signal });
            if (!signal.aborted) renderAlbum(updated);
        } catch (error) {
            report(error);
        }
    }

    async function run(action) {
        if (busy || signal.aborted) return;
        busy = true;
        updateSelection(grid.selection);
        sort.disabled = menuButton.disabled = true;
        for (const button of addButtons) button.disabled = true;
        try {
            await action();
        } catch (error) {
            report(error);
        } finally {
            busy = false;
            if (!signal.aborted) {
                updateSelection(grid.selection);
                sort.disabled = menuButton.disabled = false;
                for (const button of addButtons) button.disabled = false;
            }
        }
    }

    function editInline(field, button) {
        const input = page.querySelector(`#edit-${field}`);
        function start() {
            if (busy || !input.hidden) return;
            input.value = album[field];
            input.hidden = false;
            button.hidden = true;
            input.focus();
            input.select();
        }
        function finish(save, focus) {
            if (input.hidden) return;
            input.hidden = true;
            button.hidden = false;
            if (focus) button.focus();
            if (!save || signal.aborted) return;
            const value = field === "name" ? input.value.trim() : input.value;
            if (value === album[field]) return;
            const message = albumFieldError(field, value);
            if (message) {
                toast(message);
                return;
            }
            void run(async () => {
                const updated = await api.updateAlbum(id, { [field]: value });
                if (!signal.aborted) renderAlbum(updated);
            });
        }
        button.addEventListener("click", start);
        input.addEventListener("blur", () => finish(true, false));
        input.addEventListener("keydown", (event) => {
            if (event.isComposing) return;
            // Shift+Enter inserts a line break in the description.
            if (event.key === "Escape" || (event.key === "Enter" && !(event.shiftKey && field === "description"))) {
                event.preventDefault();
                finish(event.key === "Enter", true);
            }
        });
        return start;
    }

    const rename = editInline("name", title);
    editInline("description", description);
    menuButton.addEventListener("click", () => setMenu(menu.hidden));
    document.addEventListener("click", (event) => {
        if (!menu.hidden && !menu.parentElement.contains(event.target)) setMenu(false);
    }, { signal });
    page.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !menu.hidden) {
            event.preventDefault();
            setMenu(false);
            menuButton.focus();
        }
    });
    page.querySelector("#rename-album").addEventListener("click", () => {
        setMenu(false);
        rename();
    });
    page.querySelector("#change-cover").addEventListener("click", () => {
        setMenu(false);
        choosingCover = true;
        grid.setSelectMode(true);
        updateSelection(grid.selection);
        container.querySelector(".tile-open")?.focus();
    });
    page.querySelector("#delete-album").addEventListener("click", () => {
        setMenu(false);
        menuButton.focus();
        void run(async () => {
            const confirmed = await confirmDialog({
                title: `Delete “${album.name}”?`,
                body: "The album is removed. Its photos stay in your library.",
                confirm: "Delete album",
                danger: true,
            });
            if (!confirmed || signal.aborted) return;
            await api.deleteAlbum(id);
            void refreshCounts();
            if (!signal.aborted) go("albums");
        });
    });

    async function changeMembership(ids, method, field, past) {
        try {
            return await api.batchPhotoIds(ids, (batch) => method(id, batch));
        } catch (error) {
            const done = error.partial?.[field];
            // run() reports the error, so put the saved count in its message.
            if (done) error.message = `${past} ${photoCountLabel(done)}, then failed: ${error.message}`;
            throw error;
        } finally {
            if (!signal.aborted) {
                choosingCover = false;
                grid.setSelectMode(false);
                await Promise.all([grid.reload(), refreshAlbum()]);
            }
        }
    }

    for (const button of addButtons) {
        button.addEventListener("click", () => void run(async () => {
            const ids = await pickAlbumPhotos({ album, thumbCache });
            if (!ids.length || signal.aborted) return;
            const { added } = await changeMembership(ids, api.addToAlbum, "added", "Added");
            if (!signal.aborted) toast(`Added ${photoCountLabel(added)} to ${album.name}`);
        }));
    }
    remove.addEventListener("click", () => void run(async () => {
        const { removed } = await changeMembership([...grid.selection], api.removeFromAlbum, "removed", "Removed");
        if (!signal.aborted) toast(`Removed ${photoCountLabel(removed)} from album`);
    }));
    setCover.addEventListener("click", () => void run(async () => {
        const [cover_id] = grid.selection;
        const updated = await api.updateAlbum(id, { cover_id });
        if (signal.aborted) return;
        renderAlbum(updated);
        choosingCover = false;
        grid.setSelectMode(false);
        toast("Album cover updated");
    }));
    sort.addEventListener("change", () => {
        exitSelection();
        void grid.reload();
    });

    async function load() {
        status.textContent = "Loading album…";
        try {
            const initial = await api.album(id, { signal });
            if (signal.aborted) return;
            renderAlbum(initial);
            grid = photoGrid(container, {
                load: (cursor, signal) => api.albumPhotos(id, { cursor, sort: sort.value, signal }),
                groupBy: "none",
                selectable: true,
                cache: thumbCache,
                root: main,
                empty: page.querySelector("#album-empty"),
                onSelectionChange: updateSelection,
                onOpen(photoId, ids) {
                    setViewerContext({
                        ids, label: album.name || "Album", loadMore: grid.continuation(),
                        remove: () => void Promise.all([grid.reload(), refreshAlbum()]),
                        setFavorite: grid.setFavorite,
                    });
                    go("photo", { id: photoId });
                },
                async onFavorite({ id: photoId }, on) {
                    try {
                        const { favorite } = await api.setFavorite(photoId, on);
                        grid.setFavorite(photoId, favorite);
                        void refreshCounts();
                    } catch (error) {
                        report(error);
                    }
                },
            });
            heading.hidden = false;
            status.hidden = true;
        } catch (error) {
            if (!signal.aborted && error.status !== 401) {
                status.textContent = error.message;
                status.append(" ", h("button", { type: "button", class: "text-btn", onClick: load }, "Retry"));
            }
        }
    }

    void load();
    return () => {
        selection.dispose();
        grid?.dispose();
        main.classList.remove("library-page");
    };
}
