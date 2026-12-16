#!/bin/sh
root_dir=`dirname $0`
cd "$root_dir" || exit 1
rm -rf build dist zstacklib.egg-info

# UtilityUTNest installs directly in the guest, outside the regular UT virtualenv.
if [ "$PWD" = "$HOME/.zguest/zstack-utility/zstacklib" ] && [ -z "${VIRTUAL_ENV:-}" ]; then
    export PIP_NO_INDEX=1
    export PIP_FIND_LINKS="$PWD/../zstackbuild/pypi_source/pypi $PWD/../kvmagent/kvmagent/test/unittest_tools/unittest_pypi_source/pypi"
fi

python setup.py sdist
pip uninstall -y zstacklib
pip install  dist/*.tar.gz
# If you have own pypi server, please use following line.
#pip install  dist/*.tar.gz -i http://10.0.101.1/pypi/
