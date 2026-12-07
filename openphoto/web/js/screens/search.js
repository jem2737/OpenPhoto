import * as api from "../api.js";
import { refreshCounts } from "../chrome.js";
import { formatTaken } from "../dates.js";
import { cloneTemplate, h, toast } from "../dom.js";
import { photoGrid } from "../grid.js";
import { go } from "../router.js";
import { setViewerContext } from "../viewer-context.js";

const PAGE_SIZE = 60;
const MAX_RESULTS = 1000;
const number = new Intl.NumberFormat();
let warmUpRequested = false;

function compareDates(a, b, sort) {
    if (a.taken_at === b.taken_at) return 0;
    if (!a.taken_at) return 1;
    if (!b.taken_at) return -1;
    const order = a.taken_at < b.taken_at ? -1 : 1;
    return sort === "oldest" ? order : -order;
}

export function render(main, { params, signal, thumbCache }) {
    const { q, similar } = params;
    const page = cloneTemplate("search-template").firstElementChild;
    const count = page.querySelector("#results-count");
    const switcher = page.querySelector(".view");
    const more = page.querySelector("#show-more");
    const loading = page.querySelector("#search-loading");
    const empty = page.querySelector("#search-empty");
    const progress = page.querySelector(".search-progress");
    const error = page.querySelector(".grid-status");
    const hits = new Map();
    const hasQuery = Boolean(similar || q?.trim());
    let sort;
    let offset = 0;
    let hasMore = false;
    let took = 0;
    let pending;
    let pollTimer;
    let checkingModel = false;
    let modelReady = false;
    let covered = false;
    let retry;
    let context;

    page.querySelector("h1").textContent = similar ? "Similar photos" : q ? `Results for "${q}"` : "Search";
    empty.querySelector("h2").textContent = similar ? "No similar photos found" : `No photos matched "${q}"`;
    empty.querySelector("ul").hidden = Boolean(similar);
    main.classList.add("search-page");
    main.append(page);
    main.scrollTop = 0;

    const grid = photoGrid(page.querySelector(".results"), {
        groupBy: "none",
        selectable: false,
        cache: thumbCache,
        root: main,
        decorate(tile, hit) {
            if (hit.taken_at) {
                tile.querySelector(".tile-open").append(h("time", {
                    class: "tile-date", datetime: hit.taken_at,
                }, formatTaken(hit.taken_at)));
            }
        },
        onOpen(id, ids) {
            context = { ids, label: "Search", loadMore: hasMore ? loadPage : undefined, remove, setFavorite };
            setViewerContext(context);
            go("photo", { id });
        },
        async onFavorite({ id }, on) {
            try {
                await api.setFavorite(id, on, { signal });
                if (signal.aborted) return;
                setFavorite(id, on);
                await refreshCounts({ signal });
            } catch (err) {
                if (!signal.aborted && err.status !== 401) toast("Could not update Favorites.");
            }
        },
    });

    function setFavorite(id, on) {
        const hit = hits.get(id);
        if (hit) hit.favorite = on;
        grid.setFavorite(id, on);
    }

    function remove(ids) {
        if (signal.aborted) return;
        for (const id of ids) {
            if (hits.delete(id)) offset--;
        }
        showResults();
    }

    function showResults() {
        const ordered = [...hits.values()];
        if (sort !== "best") ordered.sort((a, b) => compareDates(a, b, sort));
        grid.setPhotos(ordered);
        if (context) {
            context.ids.splice(0, context.ids.length, ...ordered.map(({ id }) => id));
            context.loadMore = hasMore ? loadPage : undefined;
        }
        const matchLabel = hits.size === 1 ? "best match" : "best matches";
        count.textContent = `${number.format(hits.size)} ${matchLabel} · ${number.format(took)} ms`;
        empty.hidden = hits.size > 0;
        count.hidden = switcher.hidden = !hits.size;
        more.hidden = !hasMore;
    }

    function setSort(value) {
        sort = value === "newest" || value === "oldest" ? value : "best";
        for (const button of switcher.querySelectorAll("button")) {
            const active = button.dataset.sort === sort;
            button.classList.toggle("on", active);
            button.setAttribute("aria-pressed", active);
        }
        if (hits.size) showResults();
    }

    function showError(message, tryAgain) {
        error.querySelector("span").textContent = message;
        error.hidden = false;
        retry = tryAgain;
    }

    function loadPage() {
        if (pending) return pending;
        error.hidden = true;
        more.disabled = true;
        const options = { offset, limit: Math.min(PAGE_SIZE, MAX_RESULTS - offset), signal };
        pending = (similar ? api.similar(similar, options) : api.search(q, options)).then((result) => {
            if (signal.aborted) return [];
            for (const hit of result.hits) hits.set(hit.id, hit);
            offset += result.hits.length;
            took += result.took_ms;
            hasMore = result.has_more && offset < MAX_RESULTS;
            showResults();
            return result.hits.map(({ id }) => id);
        }).catch((err) => {
            if (!signal.aborted && err.status !== 401) showError("Could not load search results.", loadPage);
            return null;
        }).finally(() => {
            pending = null;
            more.disabled = false;
            progress.hidden = true;
        });
        return pending;
    }

    async function checkModel() {
        if (covered || checkingModel || signal.aborted) return;
        checkingModel = true;
        error.hidden = true;
        try {
            const { model } = await api.health({ signal });
            if (signal.aborted || covered) return;
            if (model === "ready") {
                modelReady = true;
                loading.hidden = true;
                progress.hidden = false;
                void loadPage();
                return;
            }
            loading.hidden = false;
            progress.hidden = true;
            if (!warmUpRequested) {
                warmUpRequested = true;
                void api.warmUp().catch(() => {});
            }
        } catch (err) {
            if (signal.aborted || covered || err.status === 401) return;
            if (loading.hidden) {
                progress.hidden = true;
                showError("Could not reach OpenPhoto.", checkModel);
            }
        } finally {
            checkingModel = false;
        }
        if (!covered && !loading.hidden) pollTimer = setTimeout(checkModel, 2000);
    }

    switcher.addEventListener("click", (event) => {
        const button = event.target.closest("button");
        if (button) go("search", { ...params, sort: button.dataset.sort }, { replace: true });
    });
    more.addEventListener("click", () => void loadPage());
    error.querySelector("button").addEventListener("click", () => void retry());
    setSort(params.sort);
    if (hasQuery) {
        progress.hidden = false;
        void checkModel();
    }

    return {
        update(route) {
            if (route.name !== "search" || route.params.q !== q || route.params.similar !== similar) return false;
            setSort(route.params.sort);
            return true;
        },
        setCovered(on) {
            if (covered === on) return;
            covered = on;
            clearTimeout(pollTimer);
            if (!covered && hasQuery && !modelReady) void checkModel();
        },
        dispose() {
            clearTimeout(pollTimer);
            grid.dispose();
            main.classList.remove("search-page");
        },
    };
}
