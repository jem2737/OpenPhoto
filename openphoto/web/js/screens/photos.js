import * as api from "../api.js";
import { refreshCounts } from "../chrome.js";
import { monthLabel, yearOf } from "../dates.js";
import { albumPicker, confirmDialog } from "../dialogs.js";
import { cloneTemplate, toast } from "../dom.js";
import { photoCountLabel, photoGrid } from "../grid.js";
import { go } from "../router.js";
import { lazyImage, unlazyImage } from "../thumbs.js";
import { setViewerContext } from "../viewer-context.js";

function renderCovers(container, { years, months }, view, params, cache) {
    function cover({ label, count, id, year, month }) {
        const card = cloneTemplate("photo-cover-template").firstElementChild;
        card.querySelector("strong").textContent = label;
        card.querySelector("small").textContent = photoCountLabel(count);
        lazyImage(card.querySelector("img"), id, 256, cache);
        if (year !== undefined) {
            card.dataset.year = year;
            card.classList.add("year-card");
            card.addEventListener("click", () => go("photos", { view: "months", month }));
        } else {
            card.dataset.month = month;
            card.addEventListener("click", () => go("photos", { view: "all", month }));
        }
        return card;
    }

    if (view === "years") {
        const newestMonth = new Map();
        for (const { month } of months) {
            const year = yearOf(month);
            if (!newestMonth.has(year)) newestMonth.set(year, month);
        }
        for (const { year, count, cover_id } of years) {
            container.append(cover({ label: year, count, id: cover_id, year, month: newestMonth.get(year) }));
        }
        return;
    }

    const target = params.month && yearOf(params.month);
    const sections = new Map();
    for (const { month, count, cover_id } of months) {
        const year = yearOf(month);
        if (!sections.has(year)) {
            const section = cloneTemplate("photo-cover-year-template").firstElementChild;
            section.dataset.year = year;
            section.querySelector("h2").textContent = year;
            sections.set(year, section);
            container.append(section);
        }
        const label = monthLabel(month).slice(0, -5);
        sections.get(year).querySelector(".month-cards").append(cover({ label, count, id: cover_id, month }));
    }
    sections.get(target)?.scrollIntoView();
}

function yearMarker(root, marker, years) {
    const visible = new Set();
    const marks = new Map();
    let currentYear;
    for (const { year } of years) {
        const mark = cloneTemplate("photo-year-marker-template").firstElementChild;
        mark.textContent = year;
        marks.set(year, mark);
        marker.append(mark);
    }

    function markYear(year) {
        if (year === currentYear || !marks.has(year)) return;
        if (marks.has(currentYear)) {
            const previous = cloneTemplate("photo-year-marker-template").firstElementChild;
            previous.textContent = currentYear;
            marks.get(currentYear).replaceWith(previous);
            marks.set(currentYear, previous);
        }
        const active = cloneTemplate("photo-active-year-template").firstElementChild;
        active.textContent = year;
        marks.get(year).replaceWith(active);
        marks.set(year, active);
        currentYear = year;
        marker.hidden = false;
    }

    const observer = new IntersectionObserver((entries) => {
        for (const { target, isIntersecting } of entries) {
            if (isIntersecting) visible.add(target);
            else visible.delete(target);
        }
        // The sections keep a long month active when its header has scrolled away.
        let topMonth = "";
        for (const element of visible) {
            const { month } = element.closest("[data-month]").dataset;
            if (month > topMonth) topMonth = month;
        }
        if (topMonth) markYear(yearOf(topMonth));
    }, { root });

    return {
        observe(section) {
            observer.observe(section.querySelector("h3"));
            observer.observe(section);
        },
        dispose: () => observer.disconnect(),
    };
}

function showAll(main, page, { params, signal, thumbCache }, { years, months }) {
    const container = page.querySelector(".photo-grid");
    const selectButton = page.querySelector(".select-entry");
    const selectionBar = cloneTemplate("photo-selection-template").firstElementChild;
    const normalBar = main.parentElement.querySelector(".topbar");
    const exit = selectionBar.querySelector("#exit-selection");
    const selected = selectionBar.querySelector("#selected-count");
    const favorite = selectionBar.querySelector("#favorite-selected");
    const add = selectionBar.querySelector("#add-selected");
    const trash = selectionBar.querySelector("#trash-selected");
    const marker = yearMarker(main, page.querySelector(".scrubber"), years);
    const monthCounts = new Map(months.map(({ month, count }) => [month, count]));
    const month = /^\d{4}-(0[1-9]|1[0-2])$/.test(params.month) ? params.month : undefined;
    let bulkSaving = false;
    let trashing = false;
    const writes = new Map();
    container.hidden = selectButton.hidden = false;

    function updateActions(selection) {
        const selecting = container.querySelector(".selecting") !== null;
        if (selecting && !selectionBar.isConnected) {
            normalBar.after(selectionBar);
            normalBar.hidden = true;
        } else if (!selecting) {
            selectionBar.remove();
            normalBar.hidden = false;
        }
        selectButton.hidden = selecting;
        selected.textContent = `${selection.size} selected`;
        const noSelection = selection.size === 0;
        exit.disabled = trashing;
        favorite.disabled = bulkSaving || trashing || noSelection;
        add.disabled = trashing || noSelection;
        trash.disabled = bulkSaving || trashing || noSelection;
    }

    async function saveFavorite(id, on) {
        const pending = writes.get(id);
        const write = (pending?.catch(() => {}) ?? Promise.resolve()).then(() => api.setFavorite(id, on));
        writes.set(id, write);
        try {
            await write;
            if (!signal.aborted) grid.setFavorite(id, on);
        } finally {
            if (writes.get(id) === write) writes.delete(id);
        }
    }

    const grid = photoGrid(container, {
        load: (cursor, pageSignal) => api.photos({ cursor, month: cursor === null ? month : undefined, signal: pageSignal }),
        groupBy: "month",
        selectable: true,
        cache: thumbCache,
        root: main,
        monthCounts,
        empty: page.querySelector(".grid-empty"),
        onGroup: marker.observe,
        onSelectionChange: updateActions,
        onOpen(id, ids) {
            setViewerContext({
                ids, loadMore: grid.continuation(), label: "Photos",
                remove: grid.remove, setFavorite: grid.setFavorite,
            });
            go("photo", { id });
        },
        async onFavorite(photo, on) {
            try {
                await saveFavorite(photo.id, on);
                await refreshCounts();
            } catch (error) {
                if (error.status !== 401 && !signal.aborted) toast("Could not update Favorites.");
            }
        },
    });

    function exitSelection() {
        if (trashing) return;
        grid.setSelectMode(false);
        selectButton.focus();
    }

    selectButton.addEventListener("click", () => {
        grid.setSelectMode(true);
        exit.focus();
    });
    exit.addEventListener("click", exitSelection);
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && selectionBar.isConnected && !document.querySelector("dialog[open]")) {
            exitSelection();
        }
    }, { signal });
    favorite.addEventListener("click", async () => {
        const ids = [...grid.selection];
        bulkSaving = true;
        updateActions(grid.selection);
        let saved = 0;
        let failed = 0;
        for (const id of ids) {
            if (signal.aborted) break;
            try {
                await saveFavorite(id, true);
                saved++;
            } catch (error) {
                if (error.status === 401) break;
                failed++;
            }
        }
        if (saved) await refreshCounts();
        if (signal.aborted) return;
        bulkSaving = false;
        updateActions(grid.selection);
        if (saved) toast(`Added ${photoCountLabel(saved)} to Favorites${failed ? ` · ${failed} failed` : ""}`);
        else if (failed) toast("Could not update Favorites.");
    });
    add.addEventListener("click", async () => {
        try {
            await albumPicker({ ids: [...grid.selection], thumbCache });
        } catch {
            if (!signal.aborted) toast("Could not open the album picker.");
        }
    });
    trash.addEventListener("click", async () => {
        const ids = [...grid.selection];
        trashing = true;
        updateActions(grid.selection);
        let moved = 0;
        let completed = false;
        try {
            const confirmed = await confirmDialog({
                title: `Move ${photoCountLabel(ids.length)} to Trash?`,
                body: "You can restore them from Trash.",
                confirm: "Move to Trash",
                danger: true,
            });
            if (!confirmed || signal.aborted) return;
            // The bulk endpoint accepts at most 1,000 photo IDs per request.
            const batchSize = 1000;
            for (let offset = 0; offset < ids.length; offset += batchSize) {
                const batch = ids.slice(offset, offset + batchSize);
                const result = await api.trashPhotos(batch, { signal });
                if (signal.aborted) return;
                moved += result.trashed;
                grid.remove(batch);
            }
            completed = true;
            toast(moved ? `Moved ${photoCountLabel(moved)} to Trash` : "The selected photos are already in Trash.");
        } catch (error) {
            if (!signal.aborted && error.status !== 401) {
                toast(moved
                    ? `Moved ${photoCountLabel(moved)} to Trash. Could not move the remaining photos.`
                    : "Could not move the selected photos to Trash.");
            }
        } finally {
            trashing = false;
            if (!signal.aborted) {
                if (completed) exitSelection();
                else updateActions(grid.selection);
                if (moved || completed) void refreshCounts({ signal });
            }
        }
    });

    return () => {
        grid.dispose();
        marker.dispose();
        selectionBar.remove();
        normalBar.hidden = false;
    };
}

export function render(main, route) {
    const { params, signal, thumbCache } = route;
    const view = ["years", "months"].includes(params.view) ? params.view : "all";
    const page = cloneTemplate("photos-template").firstElementChild;
    const status = page.querySelector(".timeline-status");
    let disposeGrid;

    for (const button of page.querySelectorAll("[data-view]")) {
        const active = button.dataset.view === view;
        button.classList.toggle("on", active);
        button.setAttribute("aria-pressed", active);
        button.addEventListener("click", () => go("photos", { view: button.dataset.view }));
    }

    main.append(page);
    main.scrollTop = 0;
    status.textContent = "Loading timeline…";
    status.hidden = false;
    page.setAttribute("aria-busy", "true");

    async function loadTimeline() {
        let timeline;
        try {
            timeline = await api.timeline({ signal });
        } catch (error) {
            if (signal.aborted || error.status === 401) return;
            status.textContent = "Could not load the timeline.";
        } finally {
            page.removeAttribute("aria-busy");
        }
        if (signal.aborted) return;
        if (timeline) status.hidden = true;
        if (view === "all") {
            disposeGrid = showAll(main, page, route, timeline ?? { years: [], months: [] });
        } else if (timeline?.total) {
            const container = page.querySelector(view === "years" ? ".year-cards" : ".months-view");
            container.hidden = false;
            renderCovers(container, timeline, view, params, thumbCache);
        } else if (timeline) {
            page.querySelector(".grid-empty").hidden = false;
        }
    }

    void loadTimeline();
    return () => {
        if (disposeGrid) disposeGrid();
        else for (const img of page.querySelectorAll("img")) unlazyImage(img);
    };
}
