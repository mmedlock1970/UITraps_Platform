"""On Railway's production environment, local-testing switches are forced off at startup."""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _env_after_import(railway_env: str) -> str:
    env = dict(os.environ, RAILWAY_ENVIRONMENT_NAME=railway_env, DEV_MODE="true",
               ALLOW_MODEL_OVERRIDE="true", ALLOW_TWOPASS="true")
    code = ("import os, app; print(os.environ['DEV_MODE'], os.environ['ALLOW_MODEL_OVERRIDE'], "
            "os.environ['ALLOW_TWOPASS'])")
    out = subprocess.run([sys.executable, "-c", code], cwd=HERE, env=env, capture_output=True, text=True, timeout=120)
    return out.stdout.strip().splitlines()[-1]


def test_switches_forced_off_on_production():
    assert _env_after_import("production") == "false false false"


def test_switches_left_alone_elsewhere():
    assert _env_after_import("staging") == "true true true"
