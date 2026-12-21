import os
import sys

# Make the reference package importable and the SDK src importable, so tests run
# with a plain `pytest` from unisem-station-src/ with no install.
_HERE = os.path.dirname(__file__)
_REF_PARENT = os.path.abspath(os.path.join(_HERE, "..", ".."))          # unisem-station-src/
_SDK_SRC = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "client-python", "src"))
for p in (_REF_PARENT, _SDK_SRC):
    if p not in sys.path:
        sys.path.insert(0, p)
