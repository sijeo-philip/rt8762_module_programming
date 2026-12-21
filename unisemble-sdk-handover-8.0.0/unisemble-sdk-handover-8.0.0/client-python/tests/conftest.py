import os
import sys

# Ensure the src layout is importable when running pytest directly.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
