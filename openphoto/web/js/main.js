import * as api from "./api.js";
import { checkAccess, forgetKey, KEY_STORAGE, renderSignIn, storedKey } from "./auth.js";
import { mountChrome, refreshCounts, setActive, unmountChrome } from "./chrome.js";
import { dismissDialogs } from "./dialogs.js";
import { clear } from "./dom.js";
import { formatRoute, go, start } from "./router.js";
import { ThumbCache } from "./thumbs.js";
import { getViewerContext, setViewerContext } from "./viewer-context.js";
import * as photos from "./screens/photos.js";
import * as search from "./screens/search.js";
import * as viewer from "./screens/viewer.js";
import { mountUpload, unmountUpload } from "./screens/upload.js";
import * as albums from "./screens/albums.js";
import * as album from "./screens/album.js";
import * as favorites from "./screens/favorites.js";
import * as trash from "./screens/trash.js";
import * as settings from "./screens/settings.js";

const screens = { photos, search, albums, album, favorites, trash, settings };
const root = document.getElementById("app");
let session;
let screen;
let overlay;

const thumbCache = new ThumbCache({
    load(key) {
        const [id, size] = key.split(":");
        const signal = session?.signal;
        if (!signal) throw new DOMException("No active session", "AbortError");
        return api.thumbnail(id, size, { signal });
    },
});

function disposeScreen() {
    screen?.controller.abort();
    screen?.dispose?.();
    screen = null;
}

function setShellInert(inert) {
    for (const element of root.querySelectorAll(":scope > :is(main, .topbar, .sidebar)")) {
        element.inert = inert;
    }
}

function closeViewer() {
    if (!overlay) return;
    overlay.controller.abort();
    dismissDialogs();
    overlay.dispose();
    overlay = null;
    setViewerContext(null);
    setShellInert(false);
}

function renderRoute(route) {
    if (!session) return;
    if (route.name === "photo") {
        if (!overlay) {
            const controller = new AbortController();
            const returnRoute = screen?.route ?? { name: "photos", params: { view: "all" } };
            const opener = document.activeElement;
            const context = getViewerContext();
            const fromGrid = Boolean(context && screen);
            let returning = false;
            dismissDialogs();
            setShellInert(true);
            screen?.setCovered?.(true);
            const view = viewer.render(root, {
                signal: controller.signal,
                thumbCache,
                context,
                returnHash: formatRoute(returnRoute.name, returnRoute.params),
                back() {
                    if (returning) return;
                    returning = true;
                    if (fromGrid) history.back();
                    else go(returnRoute.name, returnRoute.params, { replace: true });
                },
            });
            overlay = { ...view, controller, opener };
        }
        overlay.show(Number(route.params.id));
        void refreshCounts({ signal: overlay.controller.signal });
        return;
    }

    const opener = overlay?.opener;
    closeViewer();
    if (screen) {
        const hash = formatRoute(route.name, route.params);
        if (hash === formatRoute(screen.route.name, screen.route.params)) {
            screen.setCovered?.(false);
            opener?.focus({ preventScroll: true });
            return;
        }
        if (screen.update?.(route)) {
            screen.route = route;
            screen.setCovered?.(false);
            return;
        }
    }
    showScreen(route);
}

function showScreen(route) {
    disposeScreen();
    dismissDialogs();
    const controller = new AbortController();
    const { signal } = controller;
    const main = document.getElementById("main");
    clear(main);
    setActive(route.name);
    root.querySelector(".search input").value = route.name === "search" ? route.params.q ?? "" : "";
    const view = screens[route.name].render(main, { ...route, signal, thumbCache });
    screen = { controller, route, ...(typeof view === "function" ? { dispose: view } : view) };
    // Recheck access when navigating, even while screens are still heading-only.
    void refreshCounts({ signal });
}

// After an upload, reload Photos or the album the photos went into.
window.addEventListener("app:library-changed", (event) => {
    if (!session || overlay || !screen || document.querySelector("#app dialog[open]")) return;
    const { name, params } = screen.route;
    if (name === "photos" || (name === "album" && Number(params.id) === event.detail?.albumId)) {
        showScreen(screen.route);
    }
});

function showSignIn({ reason, offline } = {}) {
    unmountUpload();
    closeViewer();
    disposeScreen();
    dismissDialogs();
    unmountChrome();
    session?.abort();
    session = null;
    clear(root);
    thumbCache.clear();
    root.classList.remove("sidebar-closed");
    renderSignIn(root, { reason, offline, onDone: showApp });
    if (reason === "changed") root.querySelector("#sign-in-key").focus();
}

function signOut(reason = null, failedKey = null) {
    api.onUnauthorized(null);
    forgetKey(failedKey);
    showSignIn({ reason });
}

// A 401 for the key in use. If another tab already stored a newer key, switch to it.
function handleUnauthorized(sentKey) {
    const newer = storedKey();
    if (newer && newer !== sentKey) {
        api.useKey(newer);
        if (session && screen && !overlay) showScreen(screen.route);
        return;
    }
    signOut("changed", sentKey);
}

window.addEventListener("storage", (event) => {
    if (session && event.storageArea === localStorage && event.key === KEY_STORAGE && event.newValue === storedKey()) {
        if (event.newValue) api.useKey(event.newValue);
    }
});

function showApp({ localMode }) {
    session = new AbortController();
    api.onUnauthorized(handleUnauthorized);
    mountChrome({ localMode });
    mountUpload();
    start(renderRoute);
}

root.addEventListener("openphoto:signout", () => signOut(null, storedKey()));

let key = storedKey();
let access = await checkAccess(key);
const latestKey = storedKey();
if (latestKey && latestKey !== key) {
    key = latestKey;
    access = await checkAccess(key);
}
if (access === "ok") {
    showApp({ localMode: !key });
} else if (access === "wrong_key" && key) {
    signOut("changed", key);
} else {
    showSignIn({ offline: access === "offline" });
}
