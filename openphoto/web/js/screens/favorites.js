import * as api from "../api.js";
import { refreshCounts } from "../chrome.js";
import { cloneTemplate, toast } from "../dom.js";
import { photoCountLabel, photoGrid } from "../grid.js";
import { go } from "../router.js";
import { setViewerContext } from "../viewer-context.js";

let refreshFavorites;

export function render(main, { signal, thumbCache }) {
    const page = cloneTemplate("favorites-template").firstElementChild;
    const total = page.querySelector(".favorites-total");
    const container = page.querySelector(".photo-grid");
    let totalRequest = 0;
    main.classList.add("library-page");
    main.append(page);
    main.scrollTop = 0;

    async function updateTotal() {
        if (signal.aborted) return;
        const request = ++totalRequest;
        try {
            const { favorites } = await api.stats({ signal });
            if (!signal.aborted && request === totalRequest) {
                total.textContent = `${photoCountLabel(favorites)} · newest first`;
            }
        } catch {
            // The photo list remains usable if the separate stats request fails.
        }
    }

    async function undo(id) {
        try {
            await api.setFavorite(id, true);
            await Promise.all([refreshFavorites?.(), refreshCounts()]);
        } catch (error) {
            if (error.status !== 401) toast("Could not restore the favorite.");
        }
    }

    const grid = photoGrid(container, {
        load: (cursor, pageSignal) => api.favorites({ cursor, signal: pageSignal }),
        groupBy: "month",
        selectable: false,
        cache: thumbCache,
        root: main,
        empty: page.querySelector(".library-empty"),
        onOpen(id, ids) {
            setViewerContext({
                ids, loadMore: grid.continuation(), label: "Favorites",
                remove(ids) {
                    grid.remove(ids);
                    void updateTotal();
                },
                setFavorite(photoId, on) {
                    if (!on) {
                        grid.remove([photoId]);
                        void updateTotal();
                    } else {
                        // Re-favorited in the viewer: reload so the tile returns in order.
                        void refreshFavorites?.();
                    }
                },
            });
            go("photo", { id });
        },
        async onFavorite({ id }) {
            try {
                await api.setFavorite(id, false);
                if (!signal.aborted) {
                    const focused = document.activeElement?.closest(".tile")?.dataset.photo === String(id);
                    grid.remove([id]);
                    if (focused) (container.querySelector(".tile-heart") ?? page.querySelector("h1")).focus();
                }
                toast("Removed from Favorites", { action: { label: "Undo", run: () => void undo(id) } });
                await Promise.all([refreshCounts(), updateTotal()]);
            } catch (error) {
                if (error.status !== 401) toast("Could not remove the favorite.");
            }
        },
    });
    refreshFavorites = () => Promise.all([grid.reload(), updateTotal()]);
    void updateTotal();
    return () => {
        refreshFavorites = undefined;
        grid.dispose();
        main.classList.remove("library-page");
    };
}
