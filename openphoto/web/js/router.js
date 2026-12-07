const simpleRoutes = new Set(["photos", "search", "albums", "favorites", "trash", "settings"]);
const pathParams = { photo: "id", album: "id", settings: "section" };
const routeId = /^[1-9]\d{0,15}$/;

function validId(value) {
    return routeId.test(value) && Number.isSafeInteger(Number(value));
}

function defaultRoute() {
    return { name: "photos", params: { view: "all" } };
}

export function parseHash(hash) {
    const match = /^#\/([^/?]+)(?:\/([^/?]+))?(?:\?(.*))?$/.exec(hash);
    if (!match) return defaultRoute();
    const [, name, segment, query] = match;
    const pathParam = Object.hasOwn(pathParams, name) ? pathParams[name] : null;
    if (segment ? !pathParam : !simpleRoutes.has(name)) return defaultRoute();

    let path = {};
    if (segment) {
        try {
            const value = decodeURIComponent(segment);
            if (pathParam === "id" && !validId(value)) return defaultRoute();
            path = { [pathParam]: value };
        } catch {
            return defaultRoute();
        }
    }
    const params = { ...Object.fromEntries(new URLSearchParams(query)), ...path };
    if (params.similar !== undefined && !validId(params.similar)) delete params.similar;
    if (name === "photos") params.view ||= "all";
    return { name, params };
}

export function formatRoute(name, params = {}) {
    const query = { ...params };
    let path = name;
    if (Object.hasOwn(pathParams, name) && query[pathParams[name]] != null) {
        path += `/${encodeURIComponent(query[pathParams[name]])}`;
        delete query[pathParams[name]];
    } else if (!simpleRoutes.has(name)) {
        return "#/photos?view=all";
    }
    if (name === "photos") query.view ||= "all";
    const search = new URLSearchParams(Object.entries(query).filter(([, value]) => value != null)).toString();
    return `#/${path}${search ? `?${search}` : ""}`;
}

let onRoute;

function dispatch() {
    const route = parseHash(location.hash);
    const canonical = formatRoute(route.name, route.params);
    if (location.hash !== canonical) history.replaceState(history.state, "", canonical);
    onRoute?.(route);
}

export function go(name, params = {}, { replace = false } = {}) {
    const hash = formatRoute(name, params);
    if (location.hash === hash) return;
    if (replace) {
        history.replaceState(history.state, "", hash);
        dispatch();
    } else {
        location.hash = hash;
    }
}

export function start(callback) {
    onRoute = callback;
    window.addEventListener("hashchange", dispatch);
    dispatch();
}
