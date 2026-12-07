import * as api from "./api.js";
import { cloneTemplate } from "./dom.js";
import { go } from "./router.js";

const count = new Intl.NumberFormat();
const watts = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const activityDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const activityIcons = new Map([
    ["upload", "activity-upload-icon"],
    ["import", "activity-upload-icon"],
    ["trash_emptied", "activity-trash-icon"],
    ["trash_purged", "activity-trash-icon"],
]);
let unmount;
let countsRequest = 0;
let refreshFooterPower;

export function mountChrome({ localMode }) {
    unmountChrome();
    const root = document.getElementById("app");
    root.replaceChildren(cloneTemplate("shell-template"));
    document.body.classList.remove("sign-in-page");
    const controller = new AbortController();
    const { signal } = controller;
    const account = root.querySelector("#chrome-account");
    const activity = root.querySelector("#chrome-activity");

    const signOut = root.querySelector("#sign-out");
    if (localMode) {
        signOut.remove();
        root.querySelector("#account-status").textContent = "Local mode";
    } else {
        signOut.addEventListener("click", () => root.dispatchEvent(new Event("openphoto:signout")));
    }

    const search = root.querySelector(".search");
    search.addEventListener("submit", (event) => {
        event.preventDefault();
        const q = search.querySelector("input").value.trim();
        if (q) go("search", { q });
    });

    const narrow = window.matchMedia("(max-width: 760px)");
    const menuButton = root.querySelector(".menu-btn");
    function showSidebar(show) {
        root.classList.toggle("sidebar-closed", !show);
        menuButton.setAttribute("aria-expanded", String(show));
    }
    showSidebar(!narrow.matches);
    narrow.addEventListener("change", () => showSidebar(!narrow.matches), { signal });
    menuButton.addEventListener("click", () => showSidebar(menuButton.getAttribute("aria-expanded") === "false"));
    root.querySelector(".nav").addEventListener("click", (event) => {
        if (narrow.matches && event.target.closest("a")) showSidebar(false);
    });

    let openMenu;
    let activityController;
    let activityTimer;
    function closeMenu(restoreFocus = false) {
        if (!openMenu) return;
        const { panel, trigger } = openMenu;
        openMenu = null;
        panel.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        if (restoreFocus) trigger.focus();
        activityController?.abort();
        clearInterval(activityTimer);
    }

    for (const panel of [account, activity]) {
        const trigger = root.querySelector(`[aria-controls="${panel.id}"]`);
        const menu = { panel, trigger, anchor: trigger.parentElement };
        trigger.addEventListener("click", () => {
            const wasOpen = openMenu === menu;
            closeMenu();
            if (wasOpen) return;

            openMenu = menu;
            panel.hidden = false;
            trigger.setAttribute("aria-expanded", "true");
            if (panel === activity) {
                activityController = new AbortController();
                const activitySignal = activityController.signal;
                let updating = false;
                const poll = async () => {
                    if (updating) return;
                    updating = true;
                    try {
                        await refreshActivity(panel, activitySignal);
                    } finally {
                        updating = false;
                    }
                };
                void poll();
                activityTimer = window.setInterval(poll, 5000);
            }
        });
    }

    account.querySelector("a").addEventListener("click", () => closeMenu(true));
    for (const type of ["click", "focusin"]) {
        document.addEventListener(type, (event) => {
            if (openMenu && !openMenu.anchor.contains(event.target)) closeMenu();
        }, { signal });
    }
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || root.querySelector("dialog[open]")) return;
        if (openMenu) {
            event.preventDefault();
            closeMenu(true);
        } else if (narrow.matches && menuButton.getAttribute("aria-expanded") === "true") {
            event.preventDefault();
            showSidebar(false);
            menuButton.focus();
        }
    }, { signal });

    const footerPower = root.querySelector(".power");
    refreshFooterPower = () => refreshPower(footerPower, signal);
    void refreshFooterPower();
    const footerTimer = window.setInterval(() => {
        void refreshCounts({ signal });
        void refreshPower(footerPower, signal);
    }, 30000);

    unmount = () => {
        closeMenu();
        controller.abort();
        clearInterval(footerTimer);
        refreshFooterPower = null;
    };
}

// After the show_power setting changes, update the sidebar reading at once.
export function refreshChromePower() {
    return refreshFooterPower?.();
}

export function unmountChrome() {
    unmount?.();
    unmount = null;
}

export function setActive(routeName) {
    const page = routeName === "album" ? "albums" : routeName === "photo" ? "photos" : routeName;
    for (const link of document.querySelectorAll("#app [data-page]")) {
        const active = link.dataset.page === page;
        link.classList.toggle("active", active);
        if (active) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
    }
}

export async function refreshCounts({ signal } = {}) {
    const footer = document.querySelector("#app .library");
    if (!footer) return;

    const request = ++countsRequest;
    let stats;
    try {
        stats = await api.stats({ signal });
    } catch (error) {
        if (!(error instanceof api.ApiError) && !signal?.aborted) throw error;
        return;
    }
    if (!footer.isConnected || signal?.aborted || request !== countsRequest) return;

    for (const element of document.querySelectorAll("#app [data-count]")) {
        element.textContent = count.format(stats[element.dataset.count]);
    }
    const { library_photos, library_embedded } = stats;
    const noun = library_photos === 1 ? "photo" : "photos";
    const duplicateNoun = stats.duplicates === 1 ? "duplicate" : "duplicates";
    footer.querySelector("strong").textContent = `${count.format(library_photos)} ${noun} in your library`;
    footer.querySelector(".library-detail").textContent =
        `${count.format(library_embedded)} searchable · ${count.format(stats.duplicates)} ${duplicateNoun}`;
    footer.querySelector(".bar span").style.width = `${library_photos ? library_embedded / library_photos * 100 : 0}%`;
    footer.hidden = false;
}

async function readPower(signal) {
    try {
        const [settings, power] = await Promise.all([api.settings({ signal }), api.power({ signal })]);
        return settings.show_power && power.available ? `${watts.format(power.watts)} W` : null;
    } catch (error) {
        if (!(error instanceof api.ApiError) && !signal.aborted) throw error;
        return null;
    }
}

function displayPower(element, text) {
    element.hidden = !text;
    element.querySelector("span").textContent = text ?? "";
}

async function refreshPower(element, signal) {
    const reading = await readPower(signal);
    if (!signal.aborted) displayPower(element, reading);
}

async function refreshActivity(panel, signal) {
    const reading = readPower(signal);
    let data;
    try {
        data = await api.activity({ signal });
    } catch (error) {
        if (!(error instanceof api.ApiError) && !signal.aborted) throw error;
    }
    if (signal.aborted) return;

    const { job, uploads } = data ?? {};
    const recent = Array.isArray(data?.recent) ? data.recent : [];
    const running = panel.querySelector(".chrome-running");
    const idle = panel.querySelector(".chrome-idle");
    running.hidden = !job;
    idle.hidden = !!(job || uploads);
    if (job) {
        const scanning = job.phase === "scanning";
        running.querySelector("strong").textContent = scanning ? "Checking library" : "Making photos searchable";
        const bar = running.querySelector(".activity-progress");
        const progress = job.progress;
        bar.hidden = !progress?.total || scanning;
        if (!bar.hidden) {
            bar.setAttribute("aria-valuemax", progress.total);
            bar.setAttribute("aria-valuenow", progress.done);
            bar.firstElementChild.style.width = `${progress.done / progress.total * 100}%`;
        }
        running.querySelector(".activity-stats").textContent = scanning
            ? `${count.format(job.scanned ?? 0)} files checked`
            : progress ? `${count.format(progress.done)} of ${count.format(progress.total)} photos processed` : "";
    } else {
        idle.textContent = data ? "Nothing running right now" : "Could not load activity";
    }

    const uploadStatus = panel.querySelector(".chrome-uploads");
    uploadStatus.hidden = !uploads;
    if (uploads) {
        const details = [
            `${count.format(uploads.added)} added`,
            uploads.restored && `${count.format(uploads.restored)} restored`,
            uploads.duplicate && `${count.format(uploads.duplicate)} already in library`,
            uploads.failed && `${count.format(uploads.failed)} failed`,
        ].filter(Boolean);
        uploadStatus.textContent = `Recent uploads · ${details.join(" · ")}`;
    }

    const rows = recent.map(({ kind, summary, at }) => {
        const row = cloneTemplate("activity-row-template");
        row.querySelector(".status-icon").append(cloneTemplate(activityIcons.get(kind) ?? "activity-index-icon"));
        row.querySelector(".activity-summary").textContent = summary;
        const time = row.querySelector("time");
        const date = new Date(at);
        if (!Number.isNaN(date.getTime())) {
            time.dateTime = at;
            time.textContent = activityDate.format(date);
        }
        return row;
    });
    panel.querySelector("ul").replaceChildren(...rows);
    panel.querySelector("h3").hidden = !rows.length;

    const power = await reading;
    if (!signal.aborted) {
        const status = job ? "Working" : uploads ? "Recent uploads" : "Idle";
        displayPower(panel.querySelector(".chrome-power"), power && `${status} · ${power}`);
    }
}
