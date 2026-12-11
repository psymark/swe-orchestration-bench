import json
import os
import sys

with os.fdopen(int(sys.argv.pop()), "w") as f:
    json.dump({"tests": {"hidden.noop": "pass"}}, f)
