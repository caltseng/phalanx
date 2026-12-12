import json
import os
import subprocess
import sys
import unittest


class CLIStartupTest(unittest.TestCase):
    def test_inspect_does_not_load_validation_or_subprocess(self):
        result = subprocess.run(
            [sys.executable, "-c", """
import sys
from phalanx.__main__ import main
from phalanx.api_client import APIClient

def fake_call(self, route):
    assert route == "/v1/items/example", route
    return {"id": "example"}

APIClient.call = fake_call
sys.argv = ["phalanx", "inspect", "example"]
main()
for module in ("pydantic", "subprocess", "phalanx.validation"):
    assert module not in sys.modules, module
"""],
            env={**os.environ, "PHALANX_OWNER_TOKEN": "test-owner"},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"id": "example"})
