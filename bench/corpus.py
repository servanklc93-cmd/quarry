"""A corpus that is on every Unix machine: the manual pages."""

import gzip
import os
import re
import sys


def man_pages(limit=None):
    """Yields (url, title, text)."""
    seen = set()
    for root in ("/usr/share/man", "/opt/homebrew/share/man", "/usr/local/share/man"):
        for folder, dirs, files in os.walk(root):
            dirs.sort()
            if not re.search(r"/man\d\w*$", folder):
                continue
            for name in sorted(files):
                if name in seen:
                    continue
                seen.add(name)
                path = os.path.join(folder, name)
                try:
                    with (gzip.open if name.endswith(".gz") else open)(path, "rb") as f:
                        raw = f.read().decode("utf-8", "replace")
                except OSError:
                    continue
                text = re.sub(r'^[.\']\\?".*$|^\.\w+ ?|\\f.|\\[&|^]', "", raw, flags=re.M)
                text = text.replace("\\-", "-")
                yield f"http://man.example/{name}", name.split(".")[0], text
                if limit and len(seen) >= limit:
                    return


if __name__ == "__main__":
    print(sum(1 for _ in man_pages()), "pages", file=sys.stderr)
