export class ThumbCache {
    #max;
    #load;
    #urls = new Map();
    #pending = new Map();
    #visible = new Map();
    #listeners = new Set();

    constructor({ max = 600, load }) {
        if (!Number.isInteger(max) || max < 1) throw new RangeError("max must be a positive integer");
        this.#max = max;
        this.#load = load;
    }

    get size() {
        return this.#urls.size;
    }

    get(key) {
        if (this.#urls.has(key)) {
            const url = this.#urls.get(key);
            this.#urls.delete(key);
            this.#urls.set(key, url);
            return Promise.resolve(url);
        }
        if (this.#pending.has(key)) return this.#pending.get(key);

        const pending = Promise.resolve().then(() => this.#load(key)).then((blob) => {
            if (this.#pending.get(key) !== pending) {
                throw new DOMException("Thumbnail cache was cleared", "AbortError");
            }
            this.#pending.delete(key);
            const url = URL.createObjectURL(blob);
            this.#urls.set(key, url);
            this.trim();
            return url;
        }, (error) => {
            if (this.#pending.get(key) === pending) this.#pending.delete(key);
            throw error;
        });
        this.#pending.set(key, pending);
        return pending;
    }

    setVisible(key, visible) {
        const count = (this.#visible.get(key) ?? 0) + (visible ? 1 : -1);
        if (count > 0) this.#visible.set(key, count);
        else this.#visible.delete(key);
    }

    trim() {
        for (const [key, url] of this.#urls) {
            if (this.size <= this.#max) break;
            if (this.#visible.has(key)) continue;
            this.#urls.delete(key);
            this.#evict(key, url);
        }
    }

    onEvict(fn) {
        this.#listeners.add(fn);
    }

    clear() {
        const urls = [...this.#urls];
        this.#urls.clear();
        this.#pending.clear();
        for (const [key, url] of urls) this.#evict(key, url);
    }

    #evict(key, url) {
        URL.revokeObjectURL(url);
        for (const fn of this.#listeners) fn(key);
    }
}

const bindings = new WeakMap();
const imagesByCache = new WeakMap();

function imagesFor(cache) {
    let images = imagesByCache.get(cache);
    if (images) return images;

    images = new Map();
    imagesByCache.set(cache, images);
    cache.onEvict((key) => {
        const refs = images.get(key);
        images.delete(key);
        if (!refs) return;

        for (const ref of refs) {
            const img = ref.deref();
            if (img) {
                bindings.get(img).ref = null;
                img.removeAttribute("src");
            }
        }
    });
    return images;
}

function forget(binding) {
    if (!binding.ref) return;
    const refs = binding.images.get(binding.key);
    refs.delete(binding.ref);
    if (refs.size === 0) binding.images.delete(binding.key);
    binding.ref = null;
}

function loadImage(img, binding) {
    const { cache, images, key } = binding;
    let refs = images.get(key);
    if (!refs) {
        refs = new Set();
        images.set(key, refs);
    }
    // A cache entry can outlive the view that used it.
    for (const ref of refs) {
        if (!ref.deref()) refs.delete(ref);
    }
    const ref = binding.ref = new WeakRef(img);
    refs.add(ref);
    cache.get(key).then((url) => {
        if (binding.ref === ref) img.src = url;
    }, () => {
        if (binding.ref === ref) forget(binding);
    });
}

const observer = new IntersectionObserver((entries) => {
    const cachesToTrim = new Set();
    for (const { target: img, isIntersecting } of entries) {
        const binding = bindings.get(img);
        if (!binding) continue;
        const visible = isIntersecting && img.isConnected;
        if (binding.visible !== visible) {
            binding.visible = visible;
            binding.cache.setVisible(binding.key, visible);
            if (!visible) cachesToTrim.add(binding.cache);
        }
        if (visible && !binding.ref) loadImage(img, binding);
    }
    // Apply the full batch before eviction in case images sharing a key changed visibility.
    for (const cache of cachesToTrim) cache.trim();
}, { rootMargin: "800px" });

export function lazyImage(img, id, size, cache) {
    const key = `${id}:${size}`;
    const previous = bindings.get(img);
    if (previous?.key === key && previous.cache === cache) return;
    if (previous) unlazyImage(img);
    bindings.set(img, { cache, key, images: imagesFor(cache), ref: null, visible: false });
    observer.observe(img);
}

export function unlazyImage(img) {
    observer.unobserve(img);
    const binding = bindings.get(img);
    if (binding) {
        forget(binding);
        if (binding.visible) {
            binding.cache.setVisible(binding.key, false);
            binding.cache.trim();
        }
    }
    bindings.delete(img);
    img.removeAttribute("src");
}
