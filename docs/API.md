# OpenPhoto API

## Starting the server

```bash
export OPENPHOTO_ROOTS=/path/to/photos
openphoto serve
```

The command starts one Uvicorn worker on `127.0.0.1:8000` by default. Open
`http://127.0.0.1:8000/api/v1/docs` for Swagger UI or fetch `/api/v1/openapi.json`
for the schema. The docs page loads Swagger UI from jsDelivr at a pinned version
with integrity checks. The viewing browser needs internet access.

Use `--host` and `--port` to override `OPENPHOTO_HOST` and `OPENPHOTO_PORT`.
To listen on all IPv4 interfaces, set `OPENPHOTO_API_KEY` and run
`openphoto serve --host 0.0.0.0`. Connect using the server's LAN or VPN address.

Index through `POST /api/v1/index` while the server is running. Run
`openphoto index` only while the server is stopped.

## Built-in web UI

`openphoto serve` serves the built-in UI at `/`. The page loads without an
access key. When the server requires one, you enter it in the browser, which keeps
it in its local storage (`openphoto.key`) until you choose "Sign out of this
device" or a request returns 401. The UI uses only the public `/api/v1` endpoints
listed in this document and adds none of its own. Set `OPENPHOTO_WEB_UI=off` or set
`web_ui = false` in the settings file to disable the UI.

Pages are served with a strict Content-Security-Policy and contain no inline
scripts or styles. The UI also works over plain HTTP, where browsers do not offer
a secure context: sharing becomes "Download to share", copying selects the text so
you can press Ctrl+C, and the SHA-256 for upload checks uses a bundled
implementation. Use `#/settings` for the settings screen (sections at
`#/settings/library`, `search`, `trash`, `access`, `power` and `about`).

## Authentication

Set `OPENPHOTO_API_KEY` before starting the server to require a shared key. After
trimming surrounding whitespace, the key must be at least 16 printable ASCII
characters with no spaces. `openphoto serve` refuses invalid keys.

`openphoto serve` also reads the key from the key file in the settings folder when
`OPENPHOTO_API_KEY` is unset. `POST /api/v1/key` replaces a key that came from the key
file; see [Activity, power, settings and the access key](#activity-power-settings-and-the-access-key).

Send `Authorization: Bearer <key>` on API calls. The Bearer scheme is
case-insensitive. A missing or invalid key returns 401 `unauthorized` with
`WWW-Authenticate: Bearer`. The exceptions are `GET /api/v1/health`,
`GET /api/v1/docs`, `GET /api/v1/docs/init.js`, `GET /api/v1/openapi.json`, and CORS preflights.
Use **Authorize** in Swagger UI to send the key with requests from the page.

With the key unset or blank, only loopback clients can connect. All other clients
receive 403 `remote_access_disabled`, including on the health, docs, and schema
paths. Always set a key behind a reverse proxy. A proxy on the same machine can
make every client appear local to OpenPhoto.

Without a key, the `Host` header must match `127.0.0.1`, `localhost`, `[::1]`,
or an entry in `OPENPHOTO_ALLOWED_HOSTS`. With a key, this check runs only if
`OPENPHOTO_ALLOWED_HOSTS` is non-blank. Supply a comma-separated list of exact
hostnames without ports.

`openphoto setup` can limit access to selected networks. Set
`OPENPHOTO_ALLOW_CLIENTS` to a comma-separated list of IP networks for the same
behavior with `openphoto serve`. When configured, requests from other networks
receive 403 `client_not_allowed`, including requests for health, docs, the web UI,
and CORS preflights. Loopback remains available for local service commands.
The allowlist checks the direct connection's address when using `openphoto serve`.
If you run a reverse proxy, enforce client network restrictions at the proxy too.

## Versioning

Changes within `/api/v1` are additive only. They may add endpoints, optional
inputs, or response fields. Removals, renames, and changes to what a field means
require `/api/v2`. Front ends must ignore response fields they do not recognize.

## CORS

If your front end runs on another origin, set `OPENPHOTO_CORS_ORIGINS` to a
comma-separated list of exact origins, such as
`http://localhost:3000,https://photos.example.org`. Include the scheme, hostname,
and port if applicable. Leave off paths and trailing slashes. Wildcards are
ignored. Allowed origins can use GET, POST, PUT, PATCH, and DELETE with `Authorization`,
`Content-Type`, and `If-None-Match` headers. Browser code can read the `ETag`
and `Content-Disposition` response headers. CORS preflight requests do not need
a key.

A 403 `remote_access_disabled` response carries no CORS headers, so a browser on
another machine reports a generic CORS error. Set `OPENPHOTO_API_KEY` on the
server and send it with the actual request.

## Loading images with a key

Fetch the image with the Bearer header and give the resulting blob URL to the
image element. The same pattern works for original files.

```javascript
async function loadThumbnail(baseUrl, id, key, img) {
  const response = await fetch(`${baseUrl}/api/v1/photos/${id}/thumb`, {
    headers: { Authorization: `Bearer ${key}` },
  });
  if (!response.ok) throw new Error(`Thumbnail request failed (${response.status})`);
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  img.src = url;
  return () => URL.revokeObjectURL(url);
}
```

Pass the server origin as `baseUrl` and call the returned function when the
image is replaced or removed.

## Python API

```python
import json
from dataclasses import asdict
from pathlib import Path

from openphoto import OpenPhoto
from openphoto.database.config import Config

with OpenPhoto(Config(db_path=Path("openphoto.db"))) as app:
    summary = app.index("/photos", on_progress=lambda event: print(event.done, event.total))
    hits = app.search("a dog", k=5)
    print(json.dumps({"index": asdict(summary), "hits": [asdict(hit) for hit in hits]}))
```

Import `OpenPhoto`, `ModelHost`, the result types and the API exceptions from `openphoto`. `Config` comes from `openphoto.database.config`. Importing `openphoto` leaves PyTorch unloaded. The service reports diagnostics through Python logging. The example prints progress and results from the caller.

### Methods

| Method | Arguments and result | API errors |
|---|---|---|
| `OpenPhoto(config=None, embedder_factory=None, *, model=None)` | Creates a service for one database file. Uses `Config()` by default and opens the database immediately to create or validate the schema. The optional factory receives the configured model name. To share a `ModelHost` across libraries, pass it as `model` with matching model name and embedding dimension. | `SchemaMismatch` for an incompatible schema, model or dimension. `InvalidArgument` for `:memory:`, a mismatched `ModelHost`, or passing both `model` and `embedder_factory`. `ConfigError` for invalid environment settings that are checked by `Config`. |
| `index(folder, on_progress=None, *, on_scan=None, on_scan_progress=None)` | Scans a folder given as a string or `Path`, then attempts embeddings for pending photos within the configured roots (or all pending photos if unrestricted). Blocks and returns `IndexSummary`. Callbacks run in the indexing thread. | `InvalidFolder`, `FolderNotAllowed`, `IndexBusy`, `InvalidArgument` for an invalid batch size. |
| `start_index(folder, *, require_roots=False)` | Validates the folder and claims the index lock before starting a background thread. Returns `None`. | `InvalidFolder`, `FolderNotAllowed`, `IndexBusy`. With `require_roots=True`, a root must be configured and `~`-prefixed paths are refused. Job failures after launch appear in `index_status()`. |
| `index_status()` | Returns a snapshot of the latest background job as an `IndexStatus`. | — |
| `search(text, k=10)` | Embeds a non-blank string once and returns up to `k` ranked `Hit` objects, best first. | `InvalidArgument` for blank text or `k` outside the supported range. |
| `similar(ref, k=10)` | Looks up a stored embedding by integer ID, numeric string ID, or photo path (`str` or `Path`). Returns up to `k` ranked `Hit` objects, excluding the source photo. | `PhotoNotFound`, `NotEmbedded`, `InvalidArgument` for invalid `k`. |
| `stats(*, include_index=False)` | Returns `Stats` for the database. With `include_index=True`, returns `LibraryStats` with the date range and `last_index` fields described below. | — |
| `get_photo(photo_id, *, detail=False)` | Returns the photo's database fields as a dictionary, given an integer ID. With `detail=True`, returns the photo detail described below. | `PhotoNotFound`, `InvalidArgument`. |
| `list_photos(cursor=None, limit=100, month=None)` | Returns a page of library photos in newest-first order. | `InvalidArgument`. |
| `timeline()` | Returns year and month counts, cover IDs, and the total number of library photos. | — |
| `list_favorites(cursor=None, limit=100)` | Returns a newest-first page of favorited library photos. | `InvalidArgument`. |
| `set_favorite(photo_id, on)` | Sets or clears the favorite for the photo's SHA-256 and returns `{"id", "favorite"}`. | `PhotoNotFound`, `PhotoInTrash` when setting a favorite. |
| `trash_photos(ids)` | Moves the photos and their copies to trash. Returns `{"trashed": <count>}`. | `PhotoNotFound`. |
| `restore_photos(ids)` | Restores the photos and their copies from trash. Returns `{"restored": <count>}`. | `PhotoNotFound`. |
| `list_trash(cursor=None, limit=100)` | Returns a page of trashed photos, most recently trashed first. | `InvalidArgument`. |
| `delete_from_trash(ids, thumb_cache=None)` | Permanently deletes the selected trashed photos and returns deletion counts. | `NotInTrash`. |
| `empty_trash(thumb_cache=None)` | Permanently deletes every eligible trashed photo and returns deletion counts. | — |
| `create_album(name, description="")` | Creates and returns an album. | `InvalidArgument`. |
| `list_albums(sort="recent")` | Returns an array of album objects. | `InvalidArgument`. |
| `get_album(album_id)` | Returns one album. | `AlbumNotFound`. |
| `update_album(album_id, changes)` | Updates `name`, `description`, or `cover_id` and returns the album. | `AlbumNotFound`, `InvalidArgument`. |
| `delete_album(album_id)` | Deletes the album and its memberships. Returns `None`. | `AlbumNotFound`. |
| `album_photos(album_id, *, sort="oldest", cursor=None, limit=100)` | Returns a page of album photos. | `AlbumNotFound`, `InvalidArgument`. |
| `add_to_album(album_id, ids)` | Returns the number of new SHA-256 memberships. | `AlbumNotFound`, `PhotoNotFound`, `PhotoInTrash`. |
| `remove_from_album(album_id, ids)` | Returns the number of SHA-256 memberships removed. | `AlbumNotFound`, `PhotoNotFound`. |
| `photo_file(photo_id)` | Returns the indexed photo's resolved file path as a `Path`. | `PhotoNotFound` if the row or file is missing, the indexed path now resolves elsewhere, or the path is outside the configured roots. `InvalidArgument` for a non-integer ID. |
| `list_folders(path, *, require_roots=False)` | Accepts a string or `Path`. Returns sorted, unique, resolved paths for readable immediate subdirectories that pass the root check. Symlinked children appear as their targets. | `InvalidFolder`, `FolderNotAllowed`. With `require_roots=True`, a root must be configured and `~`-prefixed paths are refused. |
| `model_loaded` | Boolean property reporting whether the embedder has loaded. | — |
| `model_state` | Returns `not_loaded`, `loading`, or `ready`. | — |
| `warm_up()` | Loads the configured embedder on demand and returns `None`. | `ConfigError` for invalid device or precision settings checked by the default embedder. |
| `start_warm_up()` | Schedules a background load if needed and returns the current model state. | — |
| `close()` | Closes the service to new calls and waits for background indexing to finish. If the service owns its model, it also waits for warm-up and releases the embedder. Close a shared `ModelHost` separately once its libraries are closed. An active scan checks for cancellation between files. A model batch already in flight can finish. Committed rows are kept. Repeat calls are safe. A context manager calls `close()` on exit. | — |

The supported integer range for `k` is 1–4096. All API exceptions inherit `OpenPhotoError`. `InvalidArgument` also inherits `ValueError`, and `ConfigError` inherits `InvalidArgument`. `PhotoNotFound` and `NotEmbedded` also inherit `LookupError`. `InvalidFolder` inherits `NotADirectoryError` and `FolderNotAllowed` inherits `PermissionError`. `SchemaMismatch` and `ServiceClosed` also inherit `RuntimeError`.

Operations after `close()` raise `ServiceClosed`. Finish active synchronous calls before closing. Database operations can also raise SQLite and filesystem errors, and model or callback exceptions propagate to the caller of a synchronous operation.

### Configuration and concurrency

`Config` reads the existing `OPENPHOTO_*` settings, including `OPENPHOTO_DB`, `OPENPHOTO_MODEL`, `OPENPHOTO_EMBED_DIM`, and the batch, device, precision and decoding settings. Constructor arguments override environment defaults. To restrict folder selection, pass a list of roots as `Config(allowed_roots=[...])` or set `OPENPHOTO_ROOTS` to directories separated by `os.pathsep` (`:` on Unix and `;` on Windows). Blank entries are ignored. An empty list permits the Python API and CLI to index any readable directory. The service expands `~` in configured roots and in paths passed to the default Python methods. With roots configured, containment is checked before directory validation. The scanner skips images whose resolved targets are outside every allowed root and reports their discovered paths in `failed_paths`.

Previously scanned rows outside the allowed roots remain pending and still count toward `stats().pending`.

The default embedder loads on the first search, `warm_up()`, or index with pending work. `similar()` and `stats()` use stored data. A custom `embedder_factory(model_name)` should return an object with `embed_text(texts)` returning one vector per text and `embed_images(paths)` returning a mapping from successful input paths to vectors.

One index runs at a time per model host. By default, each service owns its model host. Each database operation opens a connection in its calling thread. SQLite WAL lets readers see committed rows while index batches are written. Searches and index batches share the service's embedder, with one model call at a time.

### Results and progress

The result types below are dataclasses. A single result serializes with `json.dumps(asdict(result))`. For a list of hits, apply `asdict` to each item.

| Type | Fields |
|---|---|
| `Hit` | `id`, `path` (absolute string), `score` (cosine similarity as a float), `taken_at` (timestamp string or `None`), `width` and `height` (integers or `None`), `favorite` (boolean). |
| `IndexSummary` | `folder` (absolute string), `added`, `updated`, `unchanged`, `failed` (scan failures), `with_metadata` (new or changed photos with Takeout metadata), `duplicates` (new or changed duplicate photos), `in_trash` (new or changed paths skipped because their content is in trash), `removed` (missing rows and their embeddings removed within the indexed folder), `prune_skipped` (true if pruning was skipped), `embedded`, `failed_embed`, `failed_paths` (absolute paths that failed during scanning), `failed_embed_paths` (up to 200 absolute paths that failed embedding), `failed_embed_total` (full count, also reported as `failed_embed`), `seconds` (elapsed wall time). |
| `IndexStatus` | `state` (`idle`, `running`, `done`, `failed`, or `cancelled`), `phase` (`scanning` or `embedding`), latest `progress` (`Progress`), final `summary` (`IndexSummary`) or `error` (string), `started_at` and `finished_at` (ISO 8601 UTC strings). Fields other than `state` are `None` until available. |
| `Progress` | `done` (photos attempted, including failures), `total` (pending photos at the start of embedding), `failed` (photos whose embedding failed so far). |
| `Stats` | `db` (configured database path as a string), `model`, `embedding_dim`, `photos`, `embedded`, `pending`, `duplicates`, `with_metadata`, `labels`, `labels_with_embeddings`, `favorites`, `albums`, `trash`, `library_bytes`, `library_photos`, `library_embedded`. |

For hits, `taken_at` is the local time the photo was taken. It includes a UTC offset (for example, `2024-07-04T12:30:00-07:00`) when the photo records one. Takeout dates are UTC (`+00:00`).

`on_scan_progress` receives the running count of candidate image files checked. `on_scan` receives a partial `IndexSummary` once per completed scan, before embedding begins, including when there are no pending photos. Embedding counts and `seconds` are still zero in that snapshot. With pending work, `on_progress` receives `Progress(0, total, 0)` before the first batch and a new event after each batch commits. The callbacks run synchronously, so keep them brief. Photos skipped by the embedder remain pending for a later index.

## HTTP API

The endpoints below return JSON except for original files and thumbnails. The Errors column lists endpoint-specific status codes. Authentication and client access errors are listed in [HTTP errors](#http-errors).

| Endpoint | Input | Output | Errors |
|---|---|---|---|
| `GET /api/v1/health` | — | `{"ok": true, "model": "<state>"}` | — |
| `POST /api/v1/warm-up` | — | 202 with `{"model": "<state>"}` | — |
| `GET /api/v1/stats` | — | `Stats` with `taken_min`, `taken_max`, and `last_index` | — |
| `GET /api/v1/search` | Non-blank `q`, paging | `query`, `hits`, `offset`, `limit`, `has_more`, `took_ms` | 422 |
| `GET /api/v1/similar` | Integer photo ID `ref`, paging | `ref`, `hits`, `offset`, `limit`, `has_more`, `took_ms` | 404, 409, 422 |
| `POST /api/v1/index` | JSON body `{"folder": "/path"}` | 202 with the current index status described below | 400, 403, 409, 422 |
| `GET /api/v1/index/status` | — | Current index status described below | — |
| `GET /api/v1/photos` | `cursor`, `limit`, optional `month=YYYY-MM` | `photos`, `next_cursor` | 422 |
| `GET /api/v1/timeline` | — | `years`, `months`, `total` | — |
| `GET /api/v1/favorites` | `cursor`, `limit` | `photos`, `next_cursor` | 422 |
| `POST /api/v1/photos/trash` | JSON body `{"ids": [...]}` | `{"trashed": <count>}` | 404, 422 |
| `POST /api/v1/photos/restore` | JSON body `{"ids": [...]}` | `{"restored": <count>}` | 404, 422 |
| `GET /api/v1/trash` | `cursor`, `limit` | `photos`, `next_cursor` | 422 |
| `POST /api/v1/trash/delete` | JSON body `{"ids": [...]}` | Deletion counts | 409, 422 |
| `POST /api/v1/trash/empty` | No body or `{}` | Deletion counts | 422 |
| `GET /api/v1/photos/{id}` | Integer photo ID | Photo detail | 404, 422 |
| `PUT /api/v1/photos/{id}/favorite` | Integer photo ID | `{"id": <id>, "favorite": true}` | 404, 409, 422 |
| `DELETE /api/v1/photos/{id}/favorite` | Integer photo ID | `{"id": <id>, "favorite": false}` | 404, 422 |
| `GET /api/v1/photos/{id}/file` | Integer photo ID, optional `download=1` | Original bytes with Range support | 404, 422 |
| `GET /api/v1/photos/{id}/thumb` | Integer photo ID, optional integer `size` | EXIF-oriented JPEG or 304 | 404, 422 |
| `GET /api/v1/albums` | `sort=recent`, `name`, or `newest` | Array of albums | 422 |
| `POST /api/v1/albums` | JSON object with `name` and optional `description` | 201 with the album | 422 |
| `GET /api/v1/albums/{album_id}` | Album ID | Album | 404, 422 |
| `PATCH /api/v1/albums/{album_id}` | Album ID, JSON object with `name`, `description`, or `cover_id` | Updated album | 404, 422 |
| `DELETE /api/v1/albums/{album_id}` | Album ID | 204 with an empty body | 404, 422 |
| `GET /api/v1/albums/{album_id}/photos` | Album ID, `sort=oldest`, `newest`, or `added`, `cursor`, `limit` | `photos`, `next_cursor` | 404, 422 |
| `POST /api/v1/albums/{album_id}/photos` | Album ID, JSON body `{"ids": [...]}` | `{"added": <count>}` | 404, 409, 422 |
| `DELETE /api/v1/albums/{album_id}/photos` | Album ID, JSON body `{"ids": [...]}` | `{"removed": <count>}` | 404, 422 |
| `POST /api/v1/uploads` | Raw file body with query parameters `name`, `last_modified`, `album_id`, `batch`, `relative_path` | `{"status": "added" / "duplicate" / "restored", "id": <id>}` | 404, 409, 413, 422, 507 |
| `POST /api/v1/uploads/check` | JSON body `{"sha256": [...]}` with 1–1000 lowercase hex SHA-256 hashes | `{"known": [...], "in_trash": [...]}` | 422 |
| `GET /api/v1/folders` | Optional directory `path` | `path`, `parent`, `folders`, `roots_configured` | 400, 403, 422 |
| `GET /api/v1/activity` | — | `job`, `uploads`, `recent` | — |
| `GET /api/v1/power` | — | `{"available": true, "watts": <W>, "rail": "VDD_IN"}` or `{"available": false}` | — |
| `GET /api/v1/settings` | — | Settings described below | — |
| `PATCH /api/v1/settings` | JSON object with any of `warm_up`, `trash_days`, `show_power` | Settings described below | 409, 422 |
| `POST /api/v1/key` | — | `{"key": "<new key>"}` with `Cache-Control: no-store` | 409 |

`model` is `not_loaded`, `loading`, or `ready`. A cold search or warm-up sets it to `loading` while the embedder is being created. `POST /api/v1/warm-up` returns immediately and starts one background load when needed. Repeated calls during or after a successful load return the current state. `OPENPHOTO_WARM_UP=1` schedules the same background load at startup.

For search and similar, `limit` defaults to 60 and accepts 1–200. `offset` defaults to 0 and must be non-negative. Their sum must be at most 1000. `k` is an alias used when `limit` is absent. Each page returns an array of `Hit` objects, a `has_more` flag determined by fetching one extra result, and elapsed search time in whole milliseconds. Both exclude trashed photos. Similar results also exclude the reference photo.

### Paging

Photo, favorite and album photo pages use an opaque `cursor` and a `limit` from 1 to 500 (default 100). Pass the returned `next_cursor` unchanged to continue. It is `null` on the last page. Photo and favorite items are ordered by `sort_date` descending, then `id` descending. Pass `month=YYYY-MM` to start the photos list in that month and continue into older months. Use either `month` or `cursor` in a request.

Each item has `id`, `sort_date`, `date_estimated`, `width`, `height`, and `favorite`. `sort_date` is the first 19 characters of `taken_at`, or the file's UTC modification time in `YYYY-MM-DDTHH:MM:SS` form with `date_estimated: true` when `taken_at` is missing. Photos, favorites and the timeline exclude duplicates and trashed photos. Setting or clearing a favorite through any copy affects every copy with the same SHA-256.

Timeline `years` entries contain a numeric `year`, `count`, and `cover_id`. `months` entries contain a `month` in `YYYY-MM` form, `count`, and `cover_id`. Both arrays are newest first. The cover is the newest photo in the period. `total` counts all library photos.

Stats add `taken_min` and `taken_max` for the earliest and latest `taken_at` values, excluding duplicates and ignoring nulls. Both are null when no dates qualify. `library_photos` counts the photos shown in the timeline, excluding duplicates and trashed photos. `library_embedded` counts library photos with an embedding, and `library_bytes` sums the stored sizes in bytes of all library photos. All three are zero for an empty library. `favorites` counts favorited library photos. `albums` and `trash` count their respective records. Stats and index status share `last_index`, the most recent successful background index summary with `finished_at`. It persists across restarts and is null until a job completes successfully.

Photo detail includes `id`, `path`, `filename`, `folder`, `size`, `mtime`, `width`, `height`, `taken_at`, `added_at`, `embedded` (boolean), `embedded_at`, `sha256`, and `duplicate_of` (ID or null). `filename` and `folder` are the basename and parent of `path`. `copies` is a sorted array of up to 50 direct duplicate paths. `takeout` is null or an object with `title`, `description`, `taken_at`, `created_at`, `latitude`, `longitude`, `altitude`, and `device_type`. Photo detail also includes `favorite` (boolean), `albums` (objects with `id` and `name`), and `trashed_at` (timestamp or null). ISO 8601 timestamp strings are returned as stored. Detail, file, and thumbnail routes also serve trashed photos.

In photo detail, `taken_at` is the local time the photo was taken. It includes a UTC offset (for example, `2024-07-04T12:30:00-07:00`) when the photo records one. Takeout dates are UTC (`+00:00`).

Thumbnails default to 256 px and clamp to 64–2048 px. They fit the requested square without upscaling. The server caches sizes 256 and 1600 on disk by photo ID, size, and file modification time in nanoseconds. `OPENPHOTO_THUMB_CACHE` sets the directory and defaults to `~/.cache/openphoto/thumbs`. The directory must be absolute after `~` expansion. Writes are atomic and remove older cache files for the same ID and size. If writing fails, the server still serves the JPEG. Other sizes use a per-worker 32 MiB memory LRU. Responses include `Cache-Control: private, max-age=86400` and `ETag: "<id>-<size>-<mtime_ns>"`. A matching `If-None-Match` returns 304 with an empty body. For originals, `download=1` sets `Content-Disposition: attachment` with the original basename, using encoded `filename*` when needed.

Poll `GET /api/v1/index/status` for `state`, `phase`, `folder`, `scanned`, `progress`, `summary`, `error`, `started_at`, `finished_at`, and `last_index`. The in-memory status starts at `idle` with null job fields. `scanned` counts candidate image files checked, grows during scanning, and retains its final count until the next job. `progress` is null until there is embedding progress, then contains `done`, `total`, and `failed`. HTTP summaries cap `failed_paths` and `failed_embed_paths` at 200 each. The full counts are `failed_total` for scan failures and `failed_embed_total` for embedding failures. Completed summaries persist both lists and counts in `last_index`. Records saved before embedding paths were collected may only have the `failed_embed` count.

Set `OPENPHOTO_ROOTS=/path/to/photos:/path/to/more-photos` before starting the server on Unix. Indexing and browsing a specific path require a configured root. An outside path, a path starting with `~`, or an attempt without configured roots returns 403 without disclosing paths. Invalid directories inside roots return 400. Without `path`, `GET /api/v1/folders` returns the configured roots and null `path` and `parent`. With `path`, it returns the resolved directory and its resolved parent if that parent is within the roots, or null otherwise. Each `folders` entry has `name` and `path` and the list is sorted by name. Every response has `roots_configured`, which is false when the root list is empty.

After a complete scan, indexing prunes missing rows in the scanned folder before embedding. If more than half of the folder's known paths are missing, indexing keeps those rows and reports `prune_skipped: true`. Pruning preserves favorites, album memberships, and trash status by SHA-256.

### Albums

An album has `id`, `name`, `description`, `count`, `cover_id`, `date_from`, `date_to`, `created_at`, and `updated_at`. `count` and the date range use visible library photos. `date_from` and `date_to` are the earliest and latest `sort_date`, or `null` for an empty album. `cover_id` is the selected visible cover, the newest visible photo if the selected cover is unavailable, or `null` for an empty album.

Albums default to `sort=recent` (`updated_at` descending, then ID descending). `name` sorts case-insensitively, then by ascending ID. `newest` sorts by descending `date_to` with null dates last, then by descending ID. Album photo pages return the same photo items as `/photos`. Their default `oldest` sort uses ascending `sort_date` and ID, `newest` uses descending `sort_date` and ID, and `added` uses descending membership time and ID. Keep `sort` the same when continuing with a cursor.

Album names are trimmed to 1–200 characters. Descriptions default to an empty string and allow up to 2,000 characters. Control characters below U+0020 are invalid, except line breaks (`\n`) in descriptions. A PATCH with `cover_id: null` clears the selected cover. Omit `cover_id` to keep the selection. An explicitly selected cover must belong to the album.

Album IDs are positive integers. Membership requests take 1–1,000 integer photo IDs and act on their SHA-256 hashes, so multiple copies count as one membership. Both add and remove reject the whole request if a photo ID is unknown. Adding a trashed photo also rejects the whole request. Removing the selected cover clears the selection. Deleting an album leaves its photos available in the library.

### Trash

Trash and restore take 1–1,000 integer photo IDs and affect all copies with the same SHA-256. The counts report hashes whose trash status changed. An unknown ID rejects the whole request. Trashed photos keep their favorite and album memberships and remain available through their detail, original, and thumbnail endpoints. Restoring a photo brings it back into the library and those views. During indexing, new or changed paths with a trashed SHA-256 are skipped and counted in `in_trash`, even if pruning has removed every photo row for that hash.

`GET /api/v1/trash` uses the same paging parameters as the library. It sorts by `trashed_at` descending, then ID descending. Each item has `id`, `trashed_at`, `days_left`, `sort_date`, `date_estimated`, `width`, and `height`. The representative is the lowest-ID original for the hash, or the lowest-ID copy if there is no original. Entries without photo rows are omitted. `days_left` rounds up the remaining days of retention and is zero once retention has elapsed. A missing timezone is treated as UTC. Invalid timestamps have `days_left: null` and are kept by the automatic purge. `OPENPHOTO_TRASH_DAYS` accepts 7, 14, 30, or 60 and defaults to 30.

Permanent deletion reports `deleted` (fully removed photos, counted by SHA-256), `files_deleted` (files removed), `refused` (entries kept because storage is unconfigured or a path is outside it), `failed` (entries kept after a filesystem or database error), `changed` (entries kept when a file fails the type, size, or modification-time check or its inode or device changes between checks), and `orphaned` (trash entries removed after all their photo rows were gone). Every ID sent to `/trash/delete` must be in trash before deletion begins. `/trash/empty` applies to every trash entry. A missing file is treated as already removed, so a retry can finish an interrupted deletion.

The server checks for expired trash at startup and then hourly, reading `OPENPHOTO_TRASH_DAYS` each time. A photo becomes eligible when it reaches the configured age. The server rechecks trash status and age before removing a file. Files outside `OPENPHOTO_STORAGE` are never deleted. If any copy resolves outside that folder, all copies stay in trash. The automatic purge skips runs without configured storage. Permanent deletion of existing photo records also removes the embeddings, favorite, album memberships, and cover selections. For orphaned entries, permanent deletion removes only the trash marker and preserves the favorite, memberships, and cover selections for future scans. Trash operations with all-zero counts produce no activity row.

### Uploads

Send one photo per request as the raw body. The required `name` supplies the original file name.
Optional `last_modified` is an integer in milliseconds since the Unix epoch (0–4102444800000).
Use `album_id` to add the photo to an existing album, including when the server returns
`duplicate` or `restored`. Use `batch` to group activity for a set of uploads. It accepts
1–64 letters, digits, underscores or hyphens. The server accepts and ignores `relative_path`
(up to 1024 characters).

New photos land in `<storage>/YYYY/MM/<name>` by date taken, or in `<storage>/undated/`
if the photo has no date. A name clash adds ` (2)`, ` (3)` and so on before the extension.
The server restores a trashed hash using its existing photo. If all photo rows for the hash
are gone, the server clears the trash entry and adds the uploaded file. New photos are
queued for background embedding. The job shares index status, so
`GET /api/v1/index/status` shows it with `phase: "embedding"` and
`POST /api/v1/index` can return 409 `index_busy` while uploads are being embedded.
`OPENPHOTO_UPLOAD_MAX_MB` sets the per-file limit and defaults to 200.

```js
const query = new URLSearchParams({
  name: file.name,
  last_modified: String(file.lastModified),
});
const response = await fetch(`/api/v1/uploads?${query}`, {
  method: "POST",
  headers: { Authorization: `Bearer ${accessKey}` },
  body: file,
});
```

### Activity, power, settings and the access key

`GET /api/v1/activity` returns `job`, the current index status (as from `GET /api/v1/index/status`) while a job is running and `null` otherwise. The job can be a folder scan or the background embedding after uploads. `uploads` is the current upload group, with its counts and `last_at` (ISO 8601 UTC), or `null` when no upload arrived in the last 10 minutes. `recent` lists the last 20 activity rows, newest first. Each row has `id`, `at`, `kind`, `summary`, and `detail` (an object of counts, or `null`). `kind` is `index`, `upload`, `import`, `trash_emptied`, `trash_purged`, `key_replaced`, or `db_upgraded`. A background folder scan adds one `index` row when it ends: `Indexed a folder: N new, M changed, K removed` with the counts in `detail`, `Indexing failed`, or `Indexing stopped`. Activity rows never contain folder paths, file names, or the access key.

`GET /api/v1/power` reports the board's input power in watts from the Jetson INA3221 sensor's `VDD_IN` rail, rounded to two decimals. On other hardware, or when the sensor cannot be read, it returns `{"available": false}`.

`GET /api/v1/settings` returns the settings the web UI may change: `warm_up` (load the model at server start, default `false`), `trash_days` (7, 14, 30, or 60, default 30), and `show_power` (default `true`). `locked` lists those of them that an environment variable overrides. It also returns read-only `storage` (the photo storage folder or `null`), `version`, `host`, `port`, `addresses`, and `upload_max_mb`. `host` and `port` reflect the address used by `openphoto serve`, including command-line overrides. `addresses` lists the URLs the server can be reached at, worked out on each request from the machine's network interfaces (Ethernet, Wi-Fi, and any VPN such as Tailscale or WireGuard): when `host` is `0.0.0.0` or `::`, one `http://<address>:<port>` per IPv4 address of every interface that is up (IPv6 addresses in brackets after them), then `http://localhost:<port>`; otherwise just `http://<host>:<port>`. Loopback, link-local and container-bridge interfaces are left out, and the list falls back to the `localhost` entry if the interfaces cannot be read.

`PATCH /api/v1/settings` accepts a JSON object with any of `warm_up` (boolean), `trash_days` (7, 14, 30, or 60), and `show_power` (boolean). Other fields, `null`, and other values return 422 and change nothing. The server writes the change to the settings file (`config.toml` in `$XDG_CONFIG_HOME/openphoto`, or `~/.config/openphoto`, mode 0600) and applies it at once, so a new `trash_days` affects `days_left` and the next purge. `warm_up` takes effect at the next start. Environment variables win over the settings file, so a setting whose variable (`OPENPHOTO_WARM_UP`, `OPENPHOTO_TRASH_DAYS`, or `OPENPHOTO_SHOW_POWER`) was set outside the settings file when the server started is locked, even when it holds the file's value: changing it returns 409 `setting_locked`. Change it where the variable is set. A variable that is not set is never locked. The response has the same shape as `GET /api/v1/settings`. If the settings file cannot be saved, the request returns 500 `settings_write_failed`.

If the settings file is malformed or unreadable, both methods return 500 `settings_unreadable` with the message `the settings file could not be read; fix or remove it and restart OpenPhoto`. The file is left untouched.

At start, `openphoto serve` records which `OPENPHOTO_*` variables it filled from `config.toml` or the key file in the internal variable `OPENPHOTO_FROM_FILE` (names, comma-separated and sorted). It always overwrites any value set outside. A successful settings change or key replacement adds the variable it set. Do not set `OPENPHOTO_FROM_FILE` yourself.

`POST /api/v1/key` replaces the access key. It creates a new random key, saves it to the key file (`key` next to `config.toml`, mode 0600), and returns it once with `Cache-Control: no-store`. The old key stops working immediately; store the new one and send it from then on. The server adds a `key_replaced` activity row, which does not contain the key. Only a key loaded from the key file can be replaced. If `OPENPHOTO_API_KEY` was set outside the key file when the server started, the request returns 409 `key_managed_elsewhere`, even when it holds the same key as the file. A server started without a key accepts only local clients and returns 409 `key_not_configured`; set up a key and restart to allow other machines. If another replacement finished first, the request returns 409 `key_changed`; sign in with the new key. If the key file cannot be read back or written, the request returns 500 `settings_write_failed` and the old key keeps working. If the new key reached the key file but a later step failed, the server uses the new key and returns it as usual.

### HTTP errors

Errors have the shape `{"error": "<code>", "message": "<text>"}`. Framework Range errors and Host-header rejection can return plain responses.

| Status | Code |
|---|---|
| 400 | `invalid_folder` |
| 401 | `unauthorized` for a missing or invalid Bearer key. Includes `WWW-Authenticate: Bearer`. |
| 403 | `folder_not_allowed` for restricted folders, `remote_access_disabled` for non-loopback clients when no key is configured |
| 404 | `photo_not_found` for missing rows or files or original and thumbnail paths outside the roots, `album_not_found` for missing albums, `not_found` for unknown routes |
| 405 | `method_not_allowed` |
| 409 | `not_embedded` for a reference photo without an embedding, `index_busy` for a second index request during a job, `photo_in_trash` when favoriting a trashed photo or adding one to an album, `not_in_trash` when a selected ID is outside trash, `storage_not_configured` for operations that require a photo storage folder, `setting_locked` for a setting that an environment variable overrides, `key_not_configured` for a key change on a server without a key, `key_managed_elsewhere` for a key change when the key comes from `OPENPHOTO_API_KEY`, `key_changed` when another key change finished first. Trash deletion reports `refused` when storage is unconfigured. |
| 413 | `file_too_large` for uploads that exceed the configured per-file limit |
| 422 | `invalid_request` for invalid inputs, `unreadable_image` for thumbnail decode failure, `unsupported_file` for an unsupported extension or unreadable photo in an upload |
| Other 4xx | `invalid_request` |
| 500 | `schema_mismatch`, `settings_unreadable` when the settings file cannot be loaded, `settings_write_failed` when the settings file cannot be saved or the key file cannot be saved or read back, `internal` |
| 507 | `not_enough_space` when the photo storage folder is out of space |

Validation reports the first failing field and message. If startup finds an incompatible database, API requests return `schema_mismatch` with repair instructions. Other server failures return `internal server error` and log details on the server.
