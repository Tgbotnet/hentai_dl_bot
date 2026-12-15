import os
import sys


# Support both `python -m app` and `python -m hentai_dl_bot`.
# When invoked as a package from the repository's parent directory, add this
# repository directory so app.py's existing absolute imports continue to work.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import run


if __name__ == "__main__":
    run()
