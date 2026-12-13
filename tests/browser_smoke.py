"""Optional: python3 -B tests/browser_smoke.py /path/to/chrome. Uses a throwaway profile."""
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_archive as fixtures
import backup_server as server

# Drive the actual UI against a loopback fixture. No account or browser session is needed.
DRIVER = """
<script>
(async () => {
  async function waitFor(check) {
    for (let i=0;i<150;i++) {
      if (check()) return;
      await new Promise(resolve=>setTimeout(resolve,20));
    }
    throw Error(document.getElementById('status').textContent);
  }
  try {
    await waitFor(()=>!$('go').disabled);
    if ($('scope').value !== 'demo@example.org::personal') throw Error('scope');
    $('q').value='[a+b]';
    $('go').click();
    await waitFor(()=>$('text').querySelector('mark'));
    if ($('text').querySelector('mark').textContent !== '[a+b]' || $('text').querySelector('img')) throw Error('escaping');
    $('mode').value='semantic';
    $('q').value='python';
    $('go').click();
    await waitFor(()=>$('title').textContent==='编程' && $('text').textContent.includes('Python'));
    document.body.dataset.smoke='passed';
  } catch(e) { document.body.dataset.smoke='failed-'+e.message; }
})();
</script>"""


class BrowserFixture(server.BackupHandler):
    def do_GET(self):
        if self.path == "/fixture":
            page = Path(server.__file__).with_name("backup_search.html").read_text(encoding="utf-8")
            output = (page + DRIVER).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)
            return
        super().do_GET()


def run(binary):
    data = fixtures.ArchiveTests()
    data.setUp()
    try:
        data.save(fixtures.conversation(text="[a+b]<img src=x>"))
        data.save(fixtures.conversation(cid="chat-2", text="Python 代码", title="编程"))
        with server.ThreadingHTTPServer(("127.0.0.1", 0), BrowserFixture) as httpd, tempfile.TemporaryDirectory() as d:
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                url = f"http://127.0.0.1:{httpd.server_port}/fixture#scope=demo%40example.org%3A%3Apersonal"
                def browser_dom(address):
                    return subprocess.run([os.fspath(binary), "--headless", "--user-data-dir=" + d, "--no-first-run",
                                           "--disable-background-networking", "--disable-component-update",
                                           "--virtual-time-budget=7000", "--dump-dom", address],
                                          text=True, capture_output=True, timeout=25, check=True).stdout
                search = browser_dom(url)
                if 'data-smoke="passed"' not in search:
                    raise AssertionError(search.partition("<body")[2][:200])
                branches = browser_dom(data.archive.branches.as_uri())
                if branches.count("<option ") != 2 or '<article class="assistant">' not in branches:
                    raise AssertionError("Offline branch selector did not render two paths")
                print("Browser smoke OK: scope, full-text, escaping, highlighting, semantic search, reading, offline branches.")
            finally:
                httpd.shutdown()
    finally:
        data.doCleanups()


if __name__ == "__main__":
    run(sys.argv[1])
