# OpenPhoto API

## Starting the server

```bash
export OPENPHOTO_ROOTS=/path/to/photos
openphoto serve
```

The command starts one Uvicorn worker on `127.0.0.1:8000` by default. Open
`http://127.0.0.1:8000/api/v1/docs` for Swagger UI or fetch `/api/v1/openapi.json`
for the schema. The viewing browser needs internet access because Swagger UI loads
its JavaScript and CSS from a CDN.

Use `--host` and `--port` to override `OPENPHOTO_HOST` and `OPENPHOTO_PORT`.
To listen on all IPv4 interfaces, set `OPENPHOTO_API_KEY` and run
`openphoto serve --host 0.0.0.0`. Connect using the server's LAN or VPN address.

Index through `POST /api/v1/index` while the server is running. Run
`openphoto index` only while the server is stopped.

## Authentication

Set `OPENPHOTO_API_KEY` before starting the server to require a shared key. After
trimming surrounding whitespace, the key must be at least 16 printable ASCII
characters with no spaces. `openphoto serve` refuses invalid keys.

Send `Authorization: Bearer <key>` on API calls. The Bearer scheme is
case-insensitive. A missing or invalid key returns 401 `unauthorized` with
`WWW-Authenticate: Bearer`. The exceptions are `GET /api/v1/health`,
`GET /api/v1/docs`, `GET /api/v1/openapi.json`, and CORS preflights.
Use **Authorize** in Swagger UI to send the key with requests from the page.

With the key unset or blank, only loopback clients can connect. All other clients
receive 403 `remote_access_disabled`, including on the health, docs, and schema
paths. Always set a key behind a reverse proxy. A proxy on the same machine can
make every client appear local to OpenPhoto.

Without a key, the `Host` header must match `127.0.0.1`, `localhost`, `[::1]`,
or an entry in `OPENPHOTO_ALLOWED_HOSTS`. With a key, this check runs only if
`OPENPHOTO_ALLOWED_HOSTS` is non-blank. Supply a comma-separated list of exact
hostnames without ports.

## Versioning

Changes within `/api/v1` are additive only. They may add endpoints, optional
inputs, or response fields. Removals, renames, and changes to what a field means
require `/api/v2`. Front ends must ignore response fields they do not recognize.

## CORS

If your front end runs on another origin, set `OPENPHOTO_CORS_ORIGINS` to a
comma-separated list of exact origins, such as
`http://localhost:3000,https://photos.example.org`. Include the scheme, hostname,
and port if applicable. Leave off paths and trailing slashes. Wildcards are
ignored. Allowed origins can use GET and POST with `Authorization`,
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
| `Hit` | `id`, `path` (absolute string), `score` (cosine similarity as a float), `taken_at` (timestamp string or `None`), `width` and `height` (integers or `None`). |
| `IndexSummary` | `folder` (absolute string), `added`, `updated`, `unchanged`, `failed` (scan failures), `with_metadata` (new or changed photos with Takeout metadata), `duplicates` (new or changed duplicate photos), `embedded`, `failed_embed`, `failed_paths` (absolute paths that failed during scanning), `failed_embed_paths` (up to 200 absolute paths that failed embedding), `failed_embed_total` (full count, also reported as `failed_embed`), `seconds` (elapsed wall time). |
| `IndexStatus` | `state` (`idle`, `running`, `done`, `failed`, or `cancelled`), `phase` (`scanning` or `embedding`), latest `progress` (`Progress`), final `summary` (`IndexSummary`) or `error` (string), `started_at` and `finished_at` (ISO 8601 UTC strings). Fields other than `state` are `None` until available. |
| `Progress` | `done` (photos attempted, including failures), `total` (pending photos at the start of embedding), `failed` (photos whose embedding failed so far). |
| `Stats` | `db` (configured database path as a string), `model`, `embedding_dim`, `photos`, `embedded`, `pending`, `duplicates`, `with_metadata`, `labels`, `labels_with_embeddings`. |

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
| `GET /api/v1/photos/{id}` | Integer photo ID | Photo detail | 404, 422 |
| `GET /api/v1/photos/{id}/file` | Integer photo ID, optional `download=1` | Original bytes with Range support | 404, 422 |
| `GET /api/v1/photos/{id}/thumb` | Integer photo ID, optional integer `size` | EXIF-oriented JPEG or 304 | 404, 422 |
| `GET /api/v1/folders` | Optional directory `path` | `path`, `parent`, `folders`, `roots_configured` | 400, 403, 422 |

`model` is `not_loaded`, `loading`, or `ready`. A cold search or warm-up sets it to `loading` while the embedder is being created. `POST /api/v1/warm-up` returns immediately and starts one background load when needed. Repeated calls during or after a successful load return the current state. `OPENPHOTO_WARM_UP=1` schedules the same background load at startup.

For search and similar, `limit` defaults to 60 and accepts 1–200. `offset` defaults to 0 and must be non-negative. Their sum must be at most 1000. `k` is an alias used when `limit` is absent. Each page returns an array of `Hit` objects, a `has_more` flag determined by fetching one extra result, and elapsed search time in whole milliseconds. Similar results exclude the reference photo.

Stats add `taken_min` and `taken_max` for the earliest and latest `taken_at` values, excluding duplicates and ignoring nulls. Both are null when no dates qualify. Stats and index status share `last_index`, the most recent successful background index summary with `finished_at`. It persists across restarts and is null until a job completes successfully.

Photo detail includes `id`, `path`, `filename`, `folder`, `size`, `mtime`, `width`, `height`, `taken_at`, `added_at`, `embedded` (boolean), `embedded_at`, `sha256`, and `duplicate_of` (ID or null). `filename` and `folder` are the basename and parent of `path`. `copies` is a sorted array of up to 50 direct duplicate paths. `takeout` is null or an object with `title`, `description`, `taken_at`, `created_at`, `latitude`, `longitude`, `altitude`, and `device_type`. ISO 8601 timestamp strings are returned as stored.

Thumbnails default to 256 px and clamp to 64–2048 px. They fit the requested square without upscaling. The server caches sizes 256 and 1600 on disk by photo ID, size, and file modification time in nanoseconds. `OPENPHOTO_THUMB_CACHE` sets the directory and defaults to `~/.cache/openphoto/thumbs`. The directory must be absolute after `~` expansion. Writes are atomic and remove older cache files for the same ID and size. If writing fails, the server still serves the JPEG. Other sizes use a per-worker 32 MiB memory LRU. Responses include `Cache-Control: private, max-age=86400` and `ETag: "<id>-<size>-<mtime_ns>"`. A matching `If-None-Match` returns 304 with an empty body. For originals, `download=1` sets `Content-Disposition: attachment` with the original basename, using encoded `filename*` when needed.

Poll `GET /api/v1/index/status` for `state`, `phase`, `folder`, `scanned`, `progress`, `summary`, `error`, `started_at`, `finished_at`, and `last_index`. The in-memory status starts at `idle` with null job fields. `scanned` counts candidate image files checked, grows during scanning, and retains its final count until the next job. `progress` is null until there is embedding progress, then contains `done`, `total`, and `failed`. HTTP summaries cap `failed_paths` and `failed_embed_paths` at 200 each. The full counts are `failed_total` for scan failures and `failed_embed_total` for embedding failures. Completed summaries persist both lists and counts in `last_index`. Records saved before embedding paths were collected may only have the `failed_embed` count.

Set `OPENPHOTO_ROOTS=/path/to/photos:/path/to/more-photos` before starting the server on Unix. Indexing and browsing a specific path require a configured root. An outside path, a path starting with `~`, or an attempt without configured roots returns 403 without disclosing paths. Invalid directories inside roots return 400. Without `path`, `GET /api/v1/folders` returns the configured roots and null `path` and `parent`. With `path`, it returns the resolved directory and its resolved parent if that parent is within the roots, or null otherwise. Each `folders` entry has `name` and `path` and the list is sorted by name. Every response has `roots_configured`, which is false when the root list is empty.

### HTTP errors

Errors have the shape `{"error": "<code>", "message": "<text>"}`. Framework Range errors and Host-header rejection can return plain responses.

| Status | Code |
|---|---|
| 400 | `invalid_folder` |
| 401 | `unauthorized` for a missing or invalid Bearer key. Includes `WWW-Authenticate: Bearer`. |
| 403 | `folder_not_allowed` for restricted folders, `remote_access_disabled` for non-loopback clients when no key is configured |
| 404 | `photo_not_found` for missing rows or files or original and thumbnail paths outside the roots, `not_found` for unknown routes |
| 405 | `method_not_allowed` |
| 409 | `not_embedded` for a reference photo without an embedding, `index_busy` for a second index request during a job |
| 422 | `invalid_request` for invalid inputs, `unreadable_image` for thumbnail decode failure |
| Other 4xx | `invalid_request` |
| 500 | `schema_mismatch`, `internal` |

Validation reports the first failing field and message. If startup finds an incompatible database, API requests return `schema_mismatch` with repair instructions. Other server failures return `internal server error` and log details on the server.
