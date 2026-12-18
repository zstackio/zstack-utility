import ast
import os
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


@pytest.mark.parametrize('root_name', ['zstack', 'zstacktest', "custom site's root"])
def test_upgrade_copies_tools_to_real_tomcat_directory(tmp_path, root_name):
    root = tmp_path / root_name
    home = root / 'apache-tomcat/webapps/zstack'
    tools = root / 'apache-tomcat-9.0.123/webapps/zstack/WEB-INF/classes/tools'
    tools.mkdir(parents=True)
    (root / 'apache-tomcat').symlink_to('apache-tomcat-9.0.123')

    source = Path(__file__).resolve().parents[3] / 'zstackctl/zstackctl/ctl.py'
    functions = [node for node in ast.walk(ast.parse(source.read_text()))
                 if isinstance(node, ast.FunctionDef) and node.name in ('copy_tools', 'shell_quote')]
    shell = Mock()
    namespace = dict(os=os, info=Mock(), shell=shell,
                     ctl=SimpleNamespace(zstack_home=str(home), BASEARCH='x86_64', ZS_RELEASE='h84r'))
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), namespace)
    with patch('os.path.exists', return_value=True):
        namespace['copy_tools']()

    shell.assert_called_once()
    assert shlex.split(shell.call_args.args[0])[:5] == [
        'rsync', '-a', '--ignore-existing', '/opt/zstack-dvd/x86_64/h84r/tools/*', str(tools)]
