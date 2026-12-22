"""The unit tests need no broker. This puts the package next to this file on sys.path."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))
