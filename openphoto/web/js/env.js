export const env = {
    get secure() {
        return window.__openphotoEnv?.secure ?? window.isSecureContext;
    },
    canShare(file) {
        return window.__openphotoEnv?.canShare?.(file) ?? (env.secure && !!navigator.canShare?.({ files: [file] }));
    },
    canCopy() {
        return window.__openphotoEnv?.canCopy?.() ?? (env.secure && typeof navigator.clipboard?.writeText === "function");
    },
    hasSubtle() {
        return window.__openphotoEnv?.hasSubtle?.() ?? (env.secure && !!window.crypto?.subtle);
    },
};
