let context = null;

export function setViewerContext(next) {
    context = next;
}

export function getViewerContext() {
    return context;
}
