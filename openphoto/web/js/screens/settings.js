import * as api from "../api.js";
import { saveKey, storedKey } from "../auth.js";
import { copyOrSelect } from "../clipboard.js";
import { refreshChromePower, refreshCounts } from "../chrome.js";
import { confirmDialog, keyCreatedDialog } from "../dialogs.js";
import { cloneTemplate, toast } from "../dom.js";

const SECTIONS = ["library", "search", "trash", "access", "power", "about"];
const count = new Intl.NumberFormat();
const watts = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const MODEL_TEXT = {
    ready: ["Ready", "Loaded in memory, so searches are fast"],
    loading: ["Loading", "Getting ready for the first search"],
    not_loaded: ["Not loaded yet", "Loads on your first search, which then takes a little longer"],
};

export function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 1000) return `${count.format(bytes || 0)} B`;
    let value = bytes;
    for (const unit of ["KB", "MB", "GB"]) {
        value /= 1000;
        if (value < 1000 || unit === "GB") return `${value.toFixed(1)} ${unit}`;
    }
}

function message(error) {
    return error instanceof api.ApiError ? error.message : "Something went wrong.";
}

function ignorable(error, signal) {
    return signal.aborted || error?.name === "AbortError";
}

export function render(main, { params, signal }) {
    const page = cloneTemplate("settings-template").firstElementChild;
    const $ = (selector) => page.querySelector(selector);
    const checkButton = $("#check-library");
    const checkStatus = $("#check-status");
    const keyCode = $("#access-key");
    const keyStatus = $("#key-status");
    const showKey = $("#show-key");
    const makeKey = $("#make-key");
    const powerReading = $("#power-reading");
    let current = null;
    let key = storedKey();
    let keyVisible = false;
    let indexTimer = null;
    let currentSection = null;

    main.classList.add("library-page");
    main.append(page);
    main.scrollTop = 0;

    // Section links
    function showSection(route) {
        const requested = route.params.section;
        const section = SECTIONS.includes(requested) ? requested : null;
        const active = section ?? SECTIONS[0];
        for (const link of page.querySelectorAll(".settings-nav a")) {
            if (link.dataset.section === active) link.setAttribute("aria-current", "location");
            else link.removeAttribute("aria-current");
        }
        if (section && section !== currentSection) {
            page.querySelector(`section[data-section="${section}"]`).scrollIntoView({ block: "start" });
        }
        currentSection = section;
    }
    showSection({ params });

    // Settings controls
    const controls = [...page.querySelectorAll("[data-setting]")];
    checkButton.disabled = true;
    for (const control of controls) control.disabled = true;

    function applySettings(settings) {
        current = settings;
        for (const control of controls) {
            const name = control.dataset.setting;
            const locked = settings.locked.includes(name);
            if (control.type === "checkbox") control.checked = !!settings[name];
            else control.value = String(settings[name]);
            control.disabled = locked;
            control.closest(".settings-row").querySelector("[data-locked]").hidden = !locked;
        }
    }

    for (const control of controls) {
        control.addEventListener("change", async () => {
            const name = control.dataset.setting;
            const value = control.type === "checkbox" ? control.checked : Number(control.value);
            control.disabled = true;
            try {
                const updated = await api.updateSettings({ [name]: value }, { signal });
                if (signal.aborted) return;
                applySettings(updated);
                toast("Saved");
                if (name === "show_power") {
                    void refreshChromePower();
                    void showPower();
                }
            } catch (error) {
                if (ignorable(error, signal)) return;
                applySettings(current);
                if (error.status !== 401) toast(message(error));
            }
        });
    }

    // Library
    function describeLibrary(stats) {
        const duplicates = stats.duplicates === 1 ? "duplicate" : "duplicates";
        $("#library-size").textContent = [
            `${count.format(stats.library_photos)} ${stats.library_photos === 1 ? "photo" : "photos"}`,
            `${count.format(stats.library_embedded)} searchable`,
            `${count.format(stats.duplicates)} ${duplicates}`,
            formatBytes(stats.library_bytes),
        ].join(" · ");
    }

    async function loadStats() {
        try {
            describeLibrary(await api.stats({ signal }));
        } catch (error) {
            if (!ignorable(error, signal)) $("#library-size").textContent = "Could not load the library size";
        }
    }

    function describeIndex(status) {
        if (status.state === "running") {
            checkStatus.textContent = status.phase === "scanning"
                ? `Checking library · ${count.format(status.scanned ?? 0)} files checked`
                : status.progress
                    ? `Making photos searchable · ${count.format(status.progress.done)} of ${count.format(status.progress.total)}`
                    : "Making photos searchable";
        } else if (status.state === "done" && status.summary) {
            const { added, updated, removed } = status.summary;
            checkStatus.textContent = `Done · ${count.format(added)} new, ${count.format(updated)} changed, ${count.format(removed)} removed`;
        } else if (status.state === "failed") {
            checkStatus.textContent = "The check could not finish";
        } else if (status.state === "cancelled") {
            checkStatus.textContent = "The check was stopped";
        }
    }

    function trackIndex() {
        if (indexTimer !== null) return;
        checkButton.disabled = true;
        const tick = async () => {
            let status;
            try {
                status = await api.indexStatus({ signal });
            } catch (error) {
                indexTimer = null;
                if (ignorable(error, signal)) return;
                checkStatus.textContent = "Could not read the progress";
                checkButton.disabled = !current?.storage;
                return;
            }
            if (signal.aborted) return;
            describeIndex(status);
            if (status.state === "running") {
                indexTimer = window.setTimeout(tick, 2000);
                return;
            }
            indexTimer = null;
            checkButton.disabled = !current?.storage;
            void loadStats();
            void refreshCounts({ signal });
        };
        indexTimer = window.setTimeout(tick, 0);
    }

    checkButton.addEventListener("click", async () => {
        if (!current?.storage) return;
        checkButton.disabled = true;
        checkStatus.textContent = "Starting…";
        try {
            describeIndex(await api.startIndex(current.storage, { signal }));
            trackIndex();
        } catch (error) {
            if (ignorable(error, signal)) return;
            if (error.code === "index_busy") {
                checkStatus.textContent = "Already working";
                trackIndex();
            } else {
                checkStatus.textContent = message(error);
                checkButton.disabled = false;
            }
        }
    });

    // Power
    async function showPower() {
        powerReading.hidden = true;
        if (!current?.show_power) return;
        try {
            const reading = await api.power({ signal });
            if (signal.aborted || !current.show_power || !reading.available) return;
            powerReading.textContent = `Right now: ${watts.format(reading.watts)} W`;
            powerReading.hidden = false;
        } catch (error) {
            if (!ignorable(error, signal) && error.status !== 401) powerReading.hidden = true;
        }
    }

    // Access
    function renderKey() {
        keyCode.textContent = keyVisible ? key : `••••${key.slice(-4)}`;
        showKey.textContent = keyVisible ? "Hide" : "Show";
        showKey.setAttribute("aria-label", keyVisible ? "Hide access key" : "Show access key");
    }

    function keyMessage(text) {
        keyStatus.textContent = text;
    }

    $("#access-local").hidden = !!key;
    $("#access-key-row").hidden = !key;
    if (key) renderKey();

    showKey.addEventListener("click", () => {
        keyVisible = !keyVisible;
        renderKey();
    });
    $("#copy-key").addEventListener("click", async () => {
        const copied = await copyOrSelect(key, keyCode, () => {
            keyVisible = true;
            renderKey();
        });
        keyMessage(copied ? "Access key copied" : "Press Ctrl+C to copy the selected key");
    });
    makeKey.addEventListener("click", async () => {
        keyMessage("");
        if (!await confirmDialog({
            title: "Make a new key?",
            body: "Every device that's signed in will need the new key.",
            confirm: "Make new key",
        }) || signal.aborted) return;
        makeKey.disabled = true;
        let created;
        let saved = true;
        try {
            created = await api.newKey();
        } catch (error) {
            if (error.status !== 401) keyMessage(message(error));
            makeKey.disabled = false;
            return;
        }
        // This device keeps working: use the new key before any other request.
        api.useKey(created.key);
        try {
            saveKey(created.key);
        } catch {
            saved = false;
        }
        makeKey.disabled = false;
        key = created.key;
        keyVisible = false;
        if (!signal.aborted) renderKey();
        await keyCreatedDialog(created.key, { saved });
        created = null;
    });

    // Network
    const origin = window.location.origin;
    function renderAddresses(addresses) {
        const rows = (addresses?.length ? addresses : [origin]).map((address) => {
            const row = cloneTemplate("address-row-template");
            const code = row.querySelector("code");
            code.textContent = address;
            row.querySelector(".ready-pill").hidden = address !== origin;
            row.querySelector("button").addEventListener("click", async () => {
                const copied = await copyOrSelect(address, code);
                $("#address-status").textContent = copied ? "Address copied" : "Press Ctrl+C to copy the selected address";
            });
            return row;
        });
        $("#addresses").replaceChildren(...rows);
    }
    renderAddresses([]);

    // About
    const updateInfo = $("#update-info");
    const checkUpdates = $("#check-updates");
    checkUpdates.addEventListener("click", () => {
        updateInfo.hidden = !updateInfo.hidden;
        checkUpdates.setAttribute("aria-expanded", String(!updateInfo.hidden));
        if (!updateInfo.hidden) updateInfo.scrollIntoView({ block: "nearest" });
    });

    // Load
    (async () => {
        void loadStats();
        api.health({ signal }).then(({ model }) => {
            const [label, detail] = MODEL_TEXT[model] ?? [model, ""];
            const pill = $("#model-status");
            pill.textContent = label;
            pill.classList.toggle("ready-pill", model === "ready");
            $("#model-description").textContent = detail;
        }).catch((error) => {
            if (!ignorable(error, signal)) $("#model-description").textContent = "Could not check the search model";
        });
        try {
            const settings = await api.settings({ signal });
            if (signal.aborted) return;
            applySettings(settings);
            checkButton.disabled = !settings.storage;
            if (!settings.storage) checkStatus.textContent = "No photo storage folder is set. Run openphoto setup first.";
            const storage = $("#storage-path");
            storage.textContent = settings.storage ?? "Not set";
            storage.title = settings.storage ?? "";
            $("#about-version").textContent = `OpenPhoto ${settings.version}`;
            renderAddresses(settings.addresses);
            void showPower();
            if (settings.storage) {
                const status = await api.indexStatus({ signal });
                if (!signal.aborted && status.state === "running") {
                    describeIndex(status);
                    trackIndex();
                }
            }
        } catch (error) {
            if (!ignorable(error, signal) && error.status !== 401) toast("Could not load the settings.");
        }
    })();

    return {
        update(route) {
            showSection(route);
            return true;
        },
        dispose() {
            clearTimeout(indexTimer);
            indexTimer = null;
            main.classList.remove("library-page");
        },
    };
}
