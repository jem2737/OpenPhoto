window.__openphotoErrors = [];
window.addEventListener("error", (event) => {
    window.__openphotoErrors.push(String(event.message || "Unknown error"));
}, true);
window.addEventListener("unhandledrejection", (event) => {
    window.__openphotoErrors.push(String(event.reason));
});
window.addEventListener("securitypolicyviolation", (event) => {
    window.__openphotoErrors.push("CSP " + event.violatedDirective + " " + event.blockedURI);
});
