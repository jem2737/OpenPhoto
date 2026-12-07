import * as api from "../api.js";
import { dateRange } from "../dates.js";
import { newAlbumDialog } from "../dialogs.js";
import { cloneTemplate, h } from "../dom.js";
import { photoCountLabel } from "../grid.js";
import { formatRoute, go } from "../router.js";
import { lazyImage, unlazyImage } from "../thumbs.js";

const number = new Intl.NumberFormat();

export function render(main, { params, signal, thumbCache }) {
    const sort = ["recent", "name", "newest"].includes(params.sort) ? params.sort : "recent";
    const page = cloneTemplate("albums-template").firstElementChild;
    const grid = page.querySelector(".album-grid");
    const status = page.querySelector("[role=status]");
    const empty = page.querySelector("#albums-empty");
    const images = [];
    main.classList.add("library-page");
    main.append(page);
    main.scrollTop = 0;

    for (const button of page.querySelectorAll("[data-sort]")) {
        const active = button.dataset.sort === sort;
        button.classList.toggle("on", active);
        button.setAttribute("aria-pressed", active);
        button.addEventListener("click", () => go("albums", { sort: button.dataset.sort }));
    }
    for (const button of page.querySelectorAll("[data-new-album]")) {
        button.addEventListener("click", async () => {
            const album = await newAlbumDialog();
            if (album && !signal.aborted) go("album", { id: album.id });
        });
    }

    async function load() {
        status.textContent = "Loading albums…";
        grid.setAttribute("aria-busy", "true");
        try {
            const albums = await api.albums(sort, { signal });
            if (signal.aborted) return;
            page.querySelector("#album-total").textContent = `${number.format(albums.length)} ${albums.length === 1 ? "album" : "albums"}`;
            for (const album of albums) {
                const cover = album.cover_id ? h("img", { alt: "" }) : cloneTemplate("empty-cover-template").firstElementChild;
                cover.classList.add("album-cover");
                const name = h("strong");
                name.textContent = album.name;
                const range = dateRange(album.date_from, album.date_to);
                const subtitle = [photoCountLabel(album.count), range].filter(Boolean).join(" · ");
                const caption = h("span", { class: "album-caption" }, name, h("small", {}, subtitle));
                const link = h("a", { class: "album-card-link", href: formatRoute("album", { id: album.id }) }, cover, caption);
                grid.append(h("article", { class: "album-card" }, link));
                if (album.cover_id) {
                    images.push(cover);
                    lazyImage(cover, album.cover_id, 256, thumbCache);
                }
            }
            grid.hidden = albums.length === 0;
            empty.hidden = albums.length > 0;
            status.hidden = true;
        } catch (error) {
            if (!signal.aborted && error.status !== 401) {
                status.textContent = error.message;
                status.append(" ", h("button", { type: "button", class: "text-btn", onClick: load }, "Retry"));
            }
        } finally {
            grid.removeAttribute("aria-busy");
        }
    }

    void load();
    return () => {
        for (const image of images) unlazyImage(image);
        main.classList.remove("library-page");
    };
}
