"""A tiny git repository with a toy web app, for testing tools/fhc-prove.

The app serves an order summary built from seeded, fake data. On the base commit the
total leaves out the last line item (the bug); the change commit fixes it. A unittest
targeted test checks the total. Run directly to build one for a manual demo:

    python3 tests/prove_fixture.py DIR PORT [variant]
"""
import json
import os
import subprocess
import sys

APP = '''import http.server
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HEADING = %(heading)r


def load_seed():
    with open(os.path.join(HERE, "seed.json")) as f:
        return json.load(f)


def total(items):
    return sum(i["cents"] * i["qty"] for i in %(items_expr)s)


def render(items):
    rows = "".join("<tr><td>%%s</td><td>%%d</td><td>$%%.2f</td></tr>" %% (i["name"], i["qty"], i["cents"] / 100)
                   for i in items)
    return ("<!DOCTYPE html><html><head><meta charset=utf-8><title>Orders</title>"
            "<style>body{font:16px sans-serif;margin:40px}table{border-collapse:collapse}"
            "td,th{border:1px solid #bbb;padding:6px 12px}#total{font-size:28px;margin-top:20px}</style>"
            "</head><body><h1>%%s</h1><table><tr><th>item</th><th>qty</th><th>price</th></tr>%%s</table>"
            "<p id=total>Total: $%%.2f</p><button id=more onclick=\\"document.getElementById('note')"
            ".textContent='Seeded demo data only'\\">Details</button><p id=note></p></body></html>"
            %% (HEADING, rows, total(items) / 100))


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = render(load_seed()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1])
    print("serving on", port, flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''

TEST = '''import unittest

import app


class TotalTest(unittest.TestCase):
    def test_total_includes_every_item(self):
        self.assertEqual(app.total(app.load_seed()), 4250)

    def test_render_lists_items(self):
        self.assertIn("Sample widget", app.render(app.load_seed()))


if __name__ == "__main__":
    unittest.main()
'''

SEED = [{"name": "Sample widget", "qty": 2, "cents": 1000},
        {"name": "Demo gadget", "qty": 1, "cents": 1000},
        {"name": "Fake gizmo", "qty": 1, "cents": 1250}]

DEMO_OK = '''module.exports = async ({page, shot, url}) => {
  await page.goto(url);
  await page.waitForSelector('#total');
  await shot('order summary');
  await page.waitForTimeout(700);
  await page.click('#more');
  await page.waitForSelector('#note:not(:empty)');
  await page.waitForTimeout(700);
  await shot('after details');
};
'''

DEMO_CRASH = '''module.exports = async ({page, shot, url}) => {
  await page.goto(url);
  await shot('loaded');
  throw new Error('demo blew up on purpose');
};
'''

BUGGY = "items[:-1]"
FIXED = "items"


def spec(port, demo=True, setup=None, ready_timeout=20):
    s = {"tests": {"targeted": "python3 -m unittest test_app.TotalTest.test_total_includes_every_item",
                   "full": "python3 -m unittest discover -p 'test_*.py'", "timeout": 60}}
    if demo:
        s.update({"setup": setup or "exec python3 app.py %d" % port, "url": "http://127.0.0.1:%d/" % port,
                  "ready_timeout": ready_timeout, "demo": ".fhc/demo.js", "demo_timeout": 30,
                  "viewport": [800, 500]})
    return s


def write(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def git(root, *args, env=None):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=env)


def make(root, port, variant="happy", commit_change=True, env=None):
    """Build the fixture. variant: happy | already-passing | demo-crash | never-ready | no-demo.
    Returns (base_sha, change_ref) where change_ref is None when the change is left uncommitted."""
    os.makedirs(root, exist_ok=True)
    git(root, "init", "-q", "-b", "main", env=env)
    git(root, "config", "user.email", "fixture@example.invalid", env=env)
    git(root, "config", "user.name", "Fixture", env=env)
    base_expr = FIXED if variant == "already-passing" else BUGGY
    write(root, "app.py", APP % {"heading": "Order summary", "items_expr": base_expr})
    write(root, "test_app.py", TEST)
    write(root, "seed.json", json.dumps(SEED, indent=1))
    write(root, ".gitignore", ".fhc/proof/\n__pycache__/\n")
    git(root, "add", "-A", env=env)
    git(root, "commit", "-qm", "base", env=env)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True,
                          check=True, env=env).stdout.strip()

    heading = "Order summary (v2)" if variant == "already-passing" else "Order summary"
    write(root, "app.py", APP % {"heading": heading, "items_expr": FIXED})
    s = spec(port, demo=variant != "no-demo",
             setup='echo $$ > "$FHC_PROVE_OUT/$FHC_PROVE_SIDE.pid"; exec sleep 300' if variant == "never-ready" else None,
             ready_timeout=3 if variant == "never-ready" else 20)
    write(root, ".fhc/proof.json", json.dumps(s, indent=2))
    write(root, ".fhc/demo.js", DEMO_CRASH if variant == "demo-crash" else DEMO_OK)
    if not commit_change:
        return base, None
    git(root, "add", "-A", env=env)
    git(root, "commit", "-qm", "change", env=env)
    return base, "HEAD"


if __name__ == "__main__":
    print(make(sys.argv[1], int(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else "happy"))
