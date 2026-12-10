# Development environment: create .venv if needed, install requirements, activate it.
#
#     source scripts/dev.sh          # activates .venv in your current shell
#     bash scripts/dev.sh            # only prepares .venv (cannot activate for you)
#
# Re-running is cheap: packages are installed again only when requirements-dev.txt changes.

_dev_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_dev_venv="$_dev_root/.venv"
_dev_req="$_dev_root/requirements-dev.txt"
_dev_stamp="$_dev_venv/.requirements.sha256"

_dev_main() {
    local py
    for py in python3 python; do
        command -v "$py" >/dev/null 2>&1 && break
        py=""
    done
    if [ -z "$py" ]; then
        echo "dev: Python 3.10+ was not found on PATH." >&2
        return 1
    fi
    if [ ! -x "$_dev_venv/bin/python" ]; then
        echo "dev: creating .venv with $("$py" --version 2>&1)"
        "$py" -m venv "$_dev_venv" || return 1
    fi
    local want have
    want="$(sha256sum "$_dev_req" | cut -d' ' -f1)"
    have="$(cat "$_dev_stamp" 2>/dev/null || true)"
    if [ "$want" != "$have" ]; then
        echo "dev: installing requirements-dev.txt"
        "$_dev_venv/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade pip || return 1
        "$_dev_venv/bin/python" -m pip install --disable-pip-version-check -r "$_dev_req" || return 1
        echo "$want" > "$_dev_stamp"
    fi
}

_dev_sourced=0
[ "${BASH_SOURCE[0]}" != "$0" ] && _dev_sourced=1

_dev_rc=0
if _dev_main; then
    if [ "$_dev_sourced" = 1 ]; then
        # shellcheck disable=SC1091
        . "$_dev_venv/bin/activate"
        echo "dev: .venv active ($(python --version 2>&1)). Try: python -m pytest -q"
    else
        echo "dev: .venv is ready. Activate it with: source scripts/dev.sh"
    fi
else
    _dev_rc=1
fi

unset -f _dev_main
unset _dev_root _dev_venv _dev_req _dev_stamp
if [ "$_dev_sourced" = 1 ]; then
    unset _dev_sourced
    _dev_code=$_dev_rc; unset _dev_rc
    return "$_dev_code"
fi
exit "$_dev_rc"
