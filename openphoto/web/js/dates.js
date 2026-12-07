const MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
];

export function monthKey(sortDate) {
    return sortDate.slice(0, 7);
}

export function yearOf(sortDate) {
    return Number(sortDate.slice(0, 4));
}

export function monthLabel(key) {
    return `${MONTHS[Number(key.slice(5, 7)) - 1]} ${key.slice(0, 4)}`;
}

export function formatTaken(takenAt) {
    if (!takenAt) return "Date unknown";
    const month = MONTHS[Number(takenAt.slice(5, 7)) - 1].slice(0, 3);
    const day = Number(takenAt.slice(8, 10));
    const year = takenAt.slice(0, 4);
    const hour = Number(takenAt.slice(11, 13));
    const minutes = takenAt.slice(14, 16);
    const offset = /(?:Z|[+-]\d{2}:?\d{2})$/.exec(takenAt.slice(19))?.[0];
    const zone = offset === "Z" ? " UTC" : offset
        ? ` UTC${offset[0] === "-" ? "−" : "+"}${offset.slice(1, 3)}:${offset.slice(-2)}`
        : "";
    return `${month} ${day}, ${year}, ${hour % 12 || 12}:${minutes} ${hour < 12 ? "AM" : "PM"}${zone}`;
}

export function dateRange(from, to) {
    if (!from || !to) return "";
    const label = (date) => `${MONTHS[Number(date.slice(5, 7)) - 1].slice(0, 3)} ${Number(date.slice(8, 10))}`;
    const firstYear = from.slice(0, 4);
    const lastYear = to.slice(0, 4);
    if (from.slice(0, 10) === to.slice(0, 10)) return `${label(to)}, ${lastYear}`;
    const start = firstYear === lastYear ? label(from) : `${label(from)}, ${firstYear}`;
    return `${start} – ${label(to)}, ${lastYear}`;
}
