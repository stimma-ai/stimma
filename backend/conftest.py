"""Run before every test directory's own conftest (tests/ and agent/tests/).

Before any app module is imported: a test run never reads or writes the
person's real data or cache directory. Code that reaches app_dirs without a
fixture of its own (token refreshes saving cloud_auth.json, install ids saved
to config.yaml, memory files) lands in a throwaway directory instead. A test
that needs a particular directory still sets its own.
"""

import os
import tempfile

for _var, _prefix in (("STIMMA_DATA_DIR", "stimma-test-data-"),
                      ("STIMMA_CACHE_DIR", "stimma-test-cache-")):
    if not os.environ.get(_var):
        os.environ[_var] = tempfile.mkdtemp(prefix=_prefix)
