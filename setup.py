# All the metadata lives in pyproject.toml. This shim only exists so that
# older tools that still run `python setup.py ...` keep working.
from setuptools import setup

setup()
