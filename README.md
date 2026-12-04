# OpenPhoto

OpenPhoto is a self-hosted photo-search backend. It indexes photos where they are
on disk and lets you search by text or find similar photos. It provides a
versioned HTTP API at `/api/v1` so you can build your own front end. OpenPhoto
ships without a front end.

Tested on a Jetson Orin Nano. Other Linux machines should work but are untested.

## Requirements

- Linux and Python 3.11 or 3.12.
- Python's `sqlite3` module with extension loading enabled for sqlite-vec.
- Internet access when the model first loads. Once the model is cached, set
  `HF_HUB_OFFLINE=1` to use the cache without contacting Hugging Face.

Clone the repository before following either set of install instructions.

```bash
git clone https://github.com/jem2737/OpenPhoto.git
cd OpenPhoto
```

On Debian and Ubuntu, install the `python3-venv` package to use `python3 -m venv`.

## Install on a Linux PC

Create and activate a virtual environment from the OpenPhoto checkout.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install .
```

On x86_64, installing PyTorch from PyPI downloads several GB of CUDA libraries.
On a CPU-only machine, first run
`pip install torch --index-url https://download.pytorch.org/whl/cpu` in the
activated environment, then run `pip install .`.

## Install on a Jetson

From the OpenPhoto checkout, use the CUDA 13.2 PyTorch wheel and the pinned
versions in `constraints-jetson.txt`.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --extra-index-url https://download.pytorch.org/whl/cu132 -c constraints-jetson.txt .
```

PyTorch may warn about compute capability 8.7 (`sm_87`) on an Orin. The wheel's
`sm_80` kernels can run on that GPU. OpenPhoto's default embedder filters this
warning.

## Quick start

Replace `/path/to/photos` with the path to your photo directory.

```bash
openphoto index --photos /path/to/photos
export OPENPHOTO_ROOTS=/path/to/photos
openphoto serve
```

Open `http://127.0.0.1:8000/api/v1/docs` to try the API. The browser needs
internet access to load the Swagger UI JavaScript and CSS from a CDN. The schema
is at `/api/v1/openapi.json`. See the [API reference](docs/API.md) for request and
response details.

Don't run `openphoto index` while the server is running. To index through the API,
set `OPENPHOTO_ROOTS` before starting the server, then call `POST /api/v1/index`
with the photo folder and poll `GET /api/v1/index/status`.

You can also use `openphoto search "a dog"`, `openphoto similar PATH_OR_ID`, and
`openphoto stats`. If the database file is missing, `stats` prints its path and
exits with status 1. Put `--db PATH` before any command, including `serve`, to
choose a database. You can use `python -m openphoto` in place of `openphoto`.

## Access over a VPN

By default the server listens on `127.0.0.1:8000`. To serve VPN clients,
generate a key and launch the server on all IPv4 interfaces.

```bash
export OPENPHOTO_API_KEY="$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")"
openphoto serve --host 0.0.0.0
```

Keep the key for your client. From another machine, use the server's VPN address
and port 8000. In Swagger UI, open `/api/v1/docs` on that address and use
**Authorize** to enter the key. In your own client, send
`Authorization: Bearer <key>` on requests to protected endpoints.

Always set a key behind a reverse proxy on the same machine, where every client
can appear local to OpenPhoto (see [Authentication](docs/API.md#authentication)).

## Settings

| Variable | Default | What it controls |
|---|---|---|
| `OPENPHOTO_DB` | `$XDG_DATA_HOME/openphoto/openphoto.db` if `XDG_DATA_HOME` is absolute, otherwise `~/.local/share/openphoto/openphoto.db` | Database file. `--db` takes precedence for all commands. |
| `OPENPHOTO_PHOTOS` | Unset | Directory used by `index` when `--photos` is omitted. |
| `OPENPHOTO_ROOTS` | Unset | Colon-separated allowed directories for indexing and folder browsing. HTTP indexing and browsing a specific folder require a root. When unset, the CLI can index any readable directory. When set, roots also restrict original and thumbnail downloads. |
| `OPENPHOTO_MODEL` | `google/siglip2-base-patch16-224` | Model name stored in the database. |
| `OPENPHOTO_EMBED_DIM` | `768` | Embedding dimension stored in the database. |
| `OPENPHOTO_LABEL_THRESHOLD` | Unset (store all) | Minimum cosine similarity for storing photo label scores. |
| `OPENPHOTO_BATCH_SIZE` | `8` | Images per model batch. Use an integer of at least 1. |
| `OPENPHOTO_DEVICE` | `auto` | Auto uses CUDA when available and CPU otherwise. Set `cuda` or `cpu` to choose explicitly. |
| `OPENPHOTO_PRECISION` | `auto` | Uses `fp16` on CUDA and `fp32` on CPU. Set `fp16` to require CUDA or `fp32` for full precision. |
| `OPENPHOTO_DECODE_THREADS` | `auto` | Threads for image decoding. Auto uses up to two CPU cores. You can set an integer of at least 1. |
| `OPENPHOTO_FAST_JPEG_DECODE` | `on` | Decode JPEGs at reduced size. Accepts `on`, `off`, `1`, `0`, `true`, or `false`. |
| `OPENPHOTO_HOST` | `127.0.0.1` | Listen address for `serve`. `--host` overrides it. |
| `OPENPHOTO_PORT` | `8000` | Listen port for `serve` (1–65535). `--port` overrides it. |
| `OPENPHOTO_API_KEY` | Unset (loopback clients only) | Shared Bearer key. Required to bind to a network address. Use at least 16 printable ASCII characters with no spaces. |
| `OPENPHOTO_ALLOWED_HOSTS` | Unset | Comma-separated hostnames to allow in addition to loopback names. When a key is set and this setting is blank, the server accepts any Host header. |
| `OPENPHOTO_CORS_ORIGINS` | Unset | Comma-separated exact browser origins allowed to make cross-origin calls. |
| `OPENPHOTO_WARM_UP` | Unset | Set to `1` to load the model in the background at startup. |
| `OPENPHOTO_THUMB_CACHE` | `~/.cache/openphoto/thumbs` | Cache directory for 256 px and 1600 px thumbnails. After `~` expansion, the path must be absolute. |

## Upgrading from an earlier checkout

The database now defaults to `~/.local/share/openphoto/openphoto.db` when
`XDG_DATA_HOME` is unset. Set `OPENPHOTO_DB` to keep using an old file.
`openphoto index` prints the resolved database path before indexing and marks
new databases with `(new)`.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
