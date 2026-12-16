#!/bin/sh
root_dir=`dirname $0`
cd "$root_dir" || exit 1
rm -rf build dist kvmagent.egg-info

# UtilityUTNest installs directly in the guest, outside the regular UT virtualenv.
if [ "$PWD" = "$HOME/.zguest/zstack-utility/kvmagent" ] && [ -z "${VIRTUAL_ENV:-}" ]; then
    export PIP_NO_INDEX=1
    export PIP_FIND_LINKS="$PWD/../zstackbuild/pypi_source/pypi $PWD/../kvmagent/kvmagent/test/unittest_tools/unittest_pypi_source/pypi"
fi

python setup.py sdist
pip uninstall -y kvmagent
pip install  dist/*.tar.gz --force-reinstall
