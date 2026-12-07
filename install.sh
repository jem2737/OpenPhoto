#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if [[ $(uname -s) != Linux ]]; then
    printf 'OpenPhoto setup requires Linux.\n' >&2
    exit 1
fi

device=${OPENPHOTO_INSTALL_DEVICE:-auto}
case "$device" in
    auto|cpu) ;;
    *) printf 'OPENPHOTO_INSTALL_DEVICE must be auto or cpu.\n' >&2; exit 1 ;;
esac
python_cmd=${OPENPHOTO_INSTALL_PYTHON:-python3}
if [[ ! -x .venv/bin/python ]]; then
    if ! "$python_cmd" -c 'import sys; raise SystemExit(sys.version_info[:2] not in ((3, 11), (3, 12)))'; then
        printf 'OpenPhoto requires Python 3.11 or 3.12. Set OPENPHOTO_INSTALL_PYTHON to its executable.\n' >&2
        exit 1
    fi
    if ! "$python_cmd" -m venv .venv; then
        printf 'Could not create .venv. Install the venv package for your Python and retry.\n' >&2
        exit 1
    fi
fi
venv_python=$PWD/.venv/bin/python
if ! "$venv_python" -c 'import sys; raise SystemExit(sys.version_info[:2] not in ((3, 11), (3, 12)))'; then
    printf 'The existing .venv must use Python 3.11 or 3.12.\n' >&2
    exit 1
fi

config_home=${XDG_CONFIG_HOME:-}
if [[ $config_home != /* ]]; then
    config_home=$HOME/.config
fi
if [[ -f $config_home/openphoto/config.toml ]] &&
   "$venv_python" -I -c 'from importlib.metadata import version; version("openphoto")' >/dev/null 2>&1; then
    printf 'OpenPhoto is installed. Use openphoto setup --update to apply package updates.\n'
    exec "$venv_python" -I -m openphoto setup
fi

if [[ $device == auto && $(uname -m) == aarch64 && -f /etc/nv_tegra_release ]]; then
    "$venv_python" -m pip install --extra-index-url https://download.pytorch.org/whl/cu132 -c constraints-jetson.txt .
elif [[ $device == auto ]] && command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then
    "$venv_python" -m pip install .
else
    "$venv_python" -m pip install torch --index-url https://download.pytorch.org/whl/cpu
    "$venv_python" -m pip install .
fi

exec "$venv_python" -I -m openphoto setup
