"""Asset-free startup and HTTP coverage for the portable player's Portal link."""

import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid


HERE = Path(__file__).resolve().parent
WORKSPACE = Path(os.environ.get("NFLBLITZ_TEST_WORKSPACE", HERE / ".checks")).resolve()
NGINX = shutil.which("nginx")


class PortalRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = WORKSPACE / ("portal-" + uuid.uuid4().hex)
        self.directory.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.directory)
        common = (HERE / "runtime-common.sh").read_text()
        # Rebase only the private paths for these tests; never use the host's /tmp or nginx directories.
        (self.directory / "runtime-common.sh").write_text(
            common + "\nruntime_directory() { printf '%s\\n' runtime; }\n")
        self.environment = {**os.environ, "LC_ALL": "C"}
        self.environment.pop("PORTAL_URL", None)

    def shell(self, command, portal, base="/nflblitz"):
        env = {**self.environment, "BASE_URL": base}
        if portal is not None:
            env["PORTAL_URL"] = portal
        return subprocess.run(["/bin/sh", "-eu", "-c", command], cwd=self.directory, env=env,
                              text=True, capture_output=True, timeout=5)

    def stage_entrypoint(self, template):
        entrypoint = (HERE / "entrypoint.sh").read_text()
        (self.directory / "entrypoint.sh").write_text(entrypoint.replace(
            "/opt/nflblitz/deploy/runtime-common.sh", "./runtime-common.sh").replace(
            "/etc/nginx/nginx.conf", template))

    def test_invalid_destinations_fail_entrypoint_before_writing_runtime_config(self):
        self.stage_entrypoint("./missing-nginx-template.conf")
        for portal in ("portal", "//other.invalid", "/\\other.invalid", "javascript:void(0)",
                       "data:text/plain,portal", "https:///other.invalid", "https://?q=1",
                       "http://host.invalid:oops", "http://host.invalid:65536",
                       "https://user@host.invalid/", "/space here", "/line\nbreak", "/line\rbreak"):
            with self.subTest(portal=portal):
                result = self.shell("/bin/sh ./entrypoint.sh", portal)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("Invalid PORTAL_URL", result.stderr)
                self.assertFalse((self.directory / "runtime").exists())

    def test_json_is_data_and_keeps_url_syntax(self):
        for portal in (None, "", '/catalog?term="a%2Fb"&empty=#arcade',
                       "HTTP://[2001:db8::1]:8080/portal?game=$blitz#Arcade",
                       "https://portal.example.invalid/path;p?q=a%26b&next=%2Farcade#menu"):
            with self.subTest(portal=portal):
                result = self.shell(". ./runtime-common.sh; portal_config_json", portal)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual({"portalUrl": portal or "/"}, json.loads(result.stdout))

    @unittest.skipUnless(NGINX, "Install nginx for the asset-free entrypoint probe.")
    def test_entrypoint_writes_and_refreshes_private_portal_config(self):
        runtime = self.directory / "runtime"
        runtime.mkdir(mode=0o700)
        if stat.S_IMODE(runtime.stat().st_mode) != 0o700:
            self.skipTest("The entrypoint requires a workspace that preserves 0700 directory permissions.")
        self.stage_entrypoint("./nginx.template")
        (self.directory / "nginx.template").write_text(
            (HERE / "nginx.conf").read_text().replace("root /opt/nflblitz/www;", "root www;"))
        for portal in ("/catalog?from=blitz#arcade", None):
            with self.subTest(portal=portal):
                result = self.shell('nginx() { command nginx -p "$PWD/" "$@"; }; '
                                    'set -- -p "$PWD/" -t -q; . ./entrypoint.sh', portal)
                self.assertEqual(0, result.returncode, result.stderr)
                config = runtime / "runtime-config.json"
                self.assertEqual(0o600, stat.S_IMODE(config.stat().st_mode))
                self.assertEqual({"portalUrl": portal or "/"}, json.loads(config.read_bytes()))

    @unittest.skipUnless(NGINX, "Install nginx for the asset-free HTTP probe.")
    def test_real_nginx_serves_uncached_config_only_beneath_the_game_mount(self):
        (self.directory / "runtime").mkdir()
        (self.directory / "www").mkdir()
        static = HERE.parent / "wwwroot"
        shutil.copyfile(static / "index.html", self.directory / "www/index.html")
        template = (HERE / "nginx.conf").read_text()
        for base, portal in (("/", None), ("/nflblitz", ""), ("/nflblitz", "/catalog?next=%2F#arcade"),
                             ("/games/blitz", 'https://portal.example.invalid/games?q="$arcade"#play')):
            with self.subTest(base=base, portal=portal):
                with socket.socket() as reservation:
                    reservation.bind(("127.0.0.1", 0))
                    port = reservation.getsockname()[1]
                (self.directory / "nginx.template").write_text(template.replace(
                    "listen 8080;", f"listen 127.0.0.1:{port};").replace("root /opt/nflblitz/www;", "root www;"))
                result = self.shell(". ./runtime-common.sh; portal_config_json > runtime/runtime-config.json; "
                                    "render_nginx_config nginx.template runtime/nginx.conf", portal, base)
                self.assertEqual(0, result.returncode, result.stderr)
                relative_prefix = base.rstrip("/") + "/"
                origin = f"http://127.0.0.1:{port}"
                with subprocess.Popen([NGINX, "-p", str(self.directory) + "/", "-c", "runtime/nginx.conf",
                                       "-g", "daemon off;"], cwd=self.directory,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as server:
                    try:
                        for _ in range(50):
                            try:
                                with urlopen(origin + relative_prefix, timeout=1) as page:
                                    self.assertIn(b'<a id="game-portal" href="/">Portal</a>', page.read())
                                break
                            except URLError:
                                if server.poll() is not None:
                                    self.fail(server.stderr.read())
                                time.sleep(0.02)
                        else:
                            self.fail("Asset-free nginx fixture did not become ready.")
                        config_url = origin + relative_prefix + "runtime-config.json"
                        with urlopen(config_url, timeout=1) as response:
                            self.assertEqual("application/json", response.headers.get_content_type())
                            self.assertEqual("no-store", response.headers["Cache-Control"])
                            self.assertEqual("same-origin", response.headers["Cross-Origin-Resource-Policy"])
                            self.assertEqual({"portalUrl": portal or "/"}, json.load(response))
                        with urlopen(Request(config_url, method="HEAD"), timeout=1) as response:
                            self.assertEqual(b"", response.read())
                        forbidden = [(Request(config_url, method="POST"), 403)]
                        if relative_prefix != "/":
                            forbidden.append((origin + "/runtime-config.json", 404))
                        for request, status in forbidden:
                            with self.assertRaises(HTTPError) as caught:
                                urlopen(request, timeout=1)
                            with caught.exception as response:
                                self.assertEqual(status, response.status)
                    finally:
                        if server.poll() is None:
                            server.terminate()
                            try:
                                server.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                server.kill()


if __name__ == "__main__":
    unittest.main()
