# SPDX-License-Identifier: LGPL-2.1-or-later
"""Keep what the tests write out of the user's own data folder."""

import os
import tempfile

import pytest

from cad2freecad import install


@pytest.fixture(scope="session", autouse=True)
def _own_data_folder():
    if "CADMPEG" not in os.environ and os.path.isfile(install.program()):
        os.environ["CADMPEG"] = install.program()
    if "CAD2FREECAD_DATA" in os.environ:
        yield
        return
    with tempfile.TemporaryDirectory(dir=os.path.expanduser("~"), prefix=".cad2freecad-test-") as d:
        os.environ["CAD2FREECAD_DATA"] = d
        yield
        del os.environ["CAD2FREECAD_DATA"]
