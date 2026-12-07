# OpenPhoto v1.1

OpenPhoto is a self-hosted photo library with natural-language search. Use the
built-in web interface to search and browse photos, upload files, make albums,
mark favorites, and recover photos from Trash. OpenPhoto runs on your Linux
machine and stores its catalog in SQLite.

## Install

Use a Linux machine with a systemd user session, Python 3.11 or 3.12 with
`venv` and SQLite extension loading, and internet access for the dependencies
and the first model download. On Debian or Ubuntu, install the `venv` package
for your Python version if it is missing.

```bash
git clone https://github.com/jem2737/OpenPhoto.git
cd OpenPhoto
./install.sh
```

The installer creates `.venv` and chooses the PyTorch build for your machine.
It uses the pinned CUDA 13.2 dependencies on Jetson, the default PyTorch
distribution when it detects a desktop NVIDIA GPU, and CPU wheels otherwise.
Set `OPENPHOTO_INSTALL_PYTHON` to your Python 3.11 or 3.12 executable if
`python3` points to a different version. Use `OPENPHOTO_INSTALL_DEVICE=cpu ./install.sh`
to select CPU-only wheels explicitly on a fresh installation.

## Set up your library

The installer opens the terminal wizard. Choose a photo storage folder, and
optionally choose an existing folder to import. Import copies the originals
into OpenPhoto's storage and leaves the source files in place. The default
storage folder is `/srv/openphoto/photos`. The wizard may ask for `sudo` if
it needs to create the folder or enable service startup at boot.

Choose **This machine only**, **Home network**, **Home network + Tailscale**,
or **Selected interfaces only**. For network access, use an address printed
by the wizard from a device on an allowed network. Choose **Use the built-in
web interface** to browse the library from your browser.

The wizard starts the service and prints the browser address and access key.
Open that address and enter the key. Keep the key private. You can retrieve it
on the server with `.venv/bin/openphoto key`.

## Run and update OpenPhoto

Run these commands from your checkout.

| Command | What it does |
|---|---|
| `.venv/bin/openphoto status` | Show the service addresses, model state, and indexing progress. |
| `.venv/bin/openphoto start` | Start the user service. |
| `.venv/bin/openphoto stop` | Stop the user service. |
| `.venv/bin/openphoto restart` | Restart the user service. |
| `.venv/bin/openphoto logs` | Follow the user service journal. |
| `.venv/bin/openphoto setup` | Reopen the wizard to change the existing setup. |

To update a library already managed by the wizard, pull the new code and run
`openphoto setup --update`. It stops the service, reinstalls the package,
applies any required database upgrade, and restarts the service.

```bash
git pull --ff-only
.venv/bin/openphoto setup --update
```

For a library created before the wizard, keep a backup of the existing
database before setting up. The first setup archives a database at the
default location and starts a new catalog.

For command-line search, run `.venv/bin/openphoto search "dog on a beach"`.
The CLI also offers `similar`, `stats`, and `--help`. Use the web interface
or HTTP API to index while the service is running. Stop the service before
using the standalone `index` or `import` commands.

## Use the API or a custom front end

The web interface uses the same public API available to other clients at
`/api/v1`. Open `/api/v1/docs` on your server for Swagger UI, or use
`/api/v1/openapi.json` for the schema. Send `Authorization: Bearer <key>`
to protected endpoints. Swagger UI has an **Authorize** button for this.

To use a custom browser front end, rerun setup, decline the built-in
interface, and enter the front end's exact origin, including the scheme
and port if applicable. The wizard saves the CORS settings. If you use a
reverse proxy, configure HTTPS and enforce allowed client networks at
the proxy. See the [API reference](docs/API.md) for authentication,
network access, CORS, and standalone server options.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
