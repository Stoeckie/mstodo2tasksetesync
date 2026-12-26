"""web --downloads-dir: the Apps section lists the .apk files of a folder, and only a session can download them,
by plain file name, streamed, never cached; nothing else in or outside that folder can be fetched."""

import hashlib
import http.client
import json
import os
import re
import tempfile
import threading
import tracemalloc
import unittest
from unittest import mock

from mstodo2etesync import cli, web


class DownloadsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.config = os.path.join(self.dir, "config.toml")
        with open(self.config, "w") as f:
            f.write(f'data_dir = "{self.dir}/data"\n')
        self.apks = os.path.join(self.dir, "apks")
        os.makedirs(self.apks)
        self.write("tasks-family.apk", b"T" * 3000)
        self.write("etesync-2.6.apk", b"E" * 2000)
        self.write("notes.txt", b"not an app")
        self.outside = os.path.join(self.dir, "secret.apk")
        with open(self.outside, "wb") as f:
            f.write(b"secret")
        os.symlink(self.outside, os.path.join(self.apks, "escape.apk"))
        os.makedirs(os.path.join(self.apks, "folder.apk"))
        self.start(self.apks)

    def start(self, downloads_dir):
        self.app = web.App(self.config, log=lambda m: None, downloads_dir=downloads_dir)
        self.server = web.make_server(self.app, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = None

    def write(self, name, data):
        with open(os.path.join(self.apks, name), "wb") as f:
            f.write(data)

    def request(self, path, cookie=True, read=True):
        h = {"Host": f"127.0.0.1:{self.port}"}
        if cookie and self.cookie:
            h["Cookie"] = f"{web.COOKIE}={self.cookie}"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers=h)
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), (r.read() if read else r)

    def enter(self):
        status, headers, _ = self.request(f"/?key={self.app.access_key}", cookie=False)
        self.assertEqual(status, 303)
        self.cookie = re.match(rf"{web.COOKIE}=([^;]+)", headers["Set-Cookie"]).group(1)

    def downloads(self):
        status, _, raw = self.request("/api/state")
        self.assertEqual(status, 200)
        return json.loads(raw)["downloads"]

    # ------------------------------------------------------------ listing

    def test_listing_only_apk_files_inside_the_folder_etesync_first(self):
        self.enter()
        files = self.downloads()
        self.assertEqual([f["name"] for f in files], ["etesync-2.6.apk", "tasks-family.apk"])
        self.assertEqual(files[0]["size"], 2000)
        self.assertEqual(files[0]["sha256"], hashlib.sha256(b"E" * 2000).hexdigest())
        self.assertEqual(files[0]["title"], "etesync-2.6.apk")
        self.assertIsNone(files[0]["description"])

    def test_order_title_and_description_from_downloads_json(self):
        with open(os.path.join(self.apks, "downloads.json"), "w") as f:
            json.dump({"tasks-family.apk": {"title": "Tasks.org (family)", "order": 1,
                                            "description": {"en": "To-do app", "nl": "Takenapp"}},
                       "etesync-2.6.apk": {"title": "EteSync", "order": 2},
                       "escape.apk": {"title": "never listed"}}, f)
        self.enter()
        files = self.downloads()
        self.assertEqual([f["name"] for f in files], ["tasks-family.apk", "etesync-2.6.apk"])
        self.assertEqual(files[0]["title"], "Tasks.org (family)")
        self.assertEqual(files[0]["description"], {"en": "To-do app", "nl": "Takenapp"})

    def test_broken_downloads_json_is_ignored(self):
        with open(os.path.join(self.apks, "downloads.json"), "w") as f:
            f.write("{not json")
        self.enter()
        self.assertEqual([f["name"] for f in self.downloads()], ["etesync-2.6.apk", "tasks-family.apk"])

    def test_a_new_version_with_the_same_name_gets_a_new_checksum(self):
        self.enter()
        first = self.downloads()[0]["sha256"]
        path = os.path.join(self.apks, "etesync-2.6.apk")
        self.write("etesync-2.6.apk", b"F" * 2001)
        os.utime(path, ns=(1, 1))
        self.assertNotEqual(self.downloads()[0]["sha256"], first)
        self.assertEqual(self.downloads()[0]["sha256"], hashlib.sha256(b"F" * 2001).hexdigest())

    def test_without_downloads_dir_nothing_is_offered(self):
        self.server.shutdown()
        self.start(None)
        self.enter()
        self.assertIsNone(self.downloads())
        status, _, _ = self.request("/api/downloads/etesync-2.6.apk")
        self.assertEqual(status, 404)

    def test_page_has_the_section_in_both_languages(self):
        page = web._resource("index.html").decode()
        js = web._resource("app.js").decode()
        self.assertIn('id="apps" hidden', page)
        self.assertIn('"apps.title": "Apps"', js)
        self.assertIn('"apps.title": "Apps installeren"', js)
        self.assertIn("allow installing from this browser once", js)
        self.assertIn("sta installeren vanuit deze browser één keer toe", js)

    # ------------------------------------------------------------ downloading

    def test_download_headers_and_content(self):
        self.enter()
        status, headers, raw = self.request("/api/downloads/tasks-family.apk")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"T" * 3000)
        self.assertEqual(headers["Content-Type"], "application/vnd.android.package-archive")
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="tasks-family.apk"')
        self.assertEqual(headers["Content-Length"], "3000")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_windows_installer(self):
        self.write("tasks-windows.exe", b"W" * 1500)
        self.write("notes.txt", b"x")
        self.write("script.bat", b"x")
        self.enter()
        names = [f["name"] for f in self.downloads()]
        self.assertIn("tasks-windows.exe", names)
        self.assertNotIn("notes.txt", names)
        self.assertNotIn("script.bat", names)
        status, headers, raw = self.request("/api/downloads/tasks-windows.exe")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"W" * 1500)
        self.assertEqual(headers["Content-Type"], "application/vnd.microsoft.portable-executable")
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="tasks-windows.exe"')
        self.assertEqual(self.request("/api/downloads/script.bat")[0], 404)

    def test_no_session_is_refused(self):
        status, _, raw = self.request("/api/downloads/tasks-family.apk")
        self.assertEqual(status, 401)
        self.assertNotIn(b"TTTT", raw)
        self.cookie = "made-up"
        status, _, _ = self.request("/api/downloads/tasks-family.apk")
        self.assertEqual(status, 401)

    def test_refused_names(self):
        self.enter()
        sub = os.path.join(self.apks, "sub")
        os.makedirs(sub)
        with open(os.path.join(sub, "inner.apk"), "wb") as f:
            f.write(b"inner")
        for name in ["../secret.apk", "..%2Fsecret.apk", "%2E%2E%2Fsecret.apk", "sub/inner.apk", "sub%2Finner.apk",
                     "%2F" + self.outside.lstrip("/").replace("/", "%2F"), "/" + self.outside.lstrip("/"),
                     "missing.apk", "notes.txt", "downloads.json", "escape.apk", "folder.apk", ".apk",
                     "etesync-2.6.apk%00", "etesync-2.6.APK", "", "..", "etesync-2.6.apk/", "..%5Csecret.apk"]:
            status, _, raw = self.request("/api/downloads/" + name)
            self.assertEqual(status, 404, name)
            self.assertNotIn(b"secret", raw.replace(b"no such file", b""), name)
            self.assertNotIn(b"inner", raw, name)

    def test_symlink_inside_the_folder_is_allowed(self):
        os.symlink(os.path.join(self.apks, "etesync-2.6.apk"), os.path.join(self.apks, "etesync-latest.apk"))
        self.enter()
        self.assertIn("etesync-latest.apk", [f["name"] for f in self.downloads()])
        status, _, raw = self.request("/api/downloads/etesync-latest.apk")
        self.assertEqual((status, raw), (200, b"E" * 2000))

    def test_download_file_checks(self):
        self.assertIsNone(self.app.download_file("escape.apk"))
        self.assertIsNone(self.app.download_file(self.outside))
        self.assertIsNone(self.app.download_file("../secret.apk"))
        self.assertEqual(self.app.download_file("etesync-2.6.apk"),
                         os.path.join(os.path.realpath(self.apks), "etesync-2.6.apk"))

    def test_large_file_is_streamed(self):
        size = 64 * 1024 * 1024 + 123
        with open(os.path.join(self.apks, "etesync-big.apk"), "wb") as f:
            f.truncate(size)  # sparse: cheap on disk
        self.enter()
        sizes = []
        real_open = open

        def spy_open(path, mode="r", *a, **kw):
            f = real_open(path, mode, *a, **kw)
            if str(path).endswith("etesync-big.apk") and "b" in mode:
                orig = f.read

                def read(n=-1):
                    sizes.append(n)
                    return orig(n)
                return mock.Mock(wraps=f, read=read, fileno=f.fileno, __enter__=lambda s: s,
                                 __exit__=lambda s, *e: f.close())
            return f
        with mock.patch("builtins.open", spy_open):
            tracemalloc.start()
            status, headers, r = self.request("/api/downloads/etesync-big.apk", read=False)
            got = 0
            h = hashlib.sha256()
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                got += len(chunk)
                h.update(chunk)
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Length"], str(size))
        self.assertEqual(got, size)
        self.assertEqual(h.hexdigest(), hashlib.sha256(bytes(size)).hexdigest())
        self.assertTrue(sizes and all(0 < n <= 1 << 20 for n in sizes), sizes[:5])
        self.assertLess(peak, 16 * 1024 * 1024)


class DownloadsConfigTest(unittest.TestCase):
    def test_config_key_and_option(self):
        d = tempfile.mkdtemp()
        cfg = os.path.join(d, "config.toml")
        with open(cfg, "w") as f:
            f.write(f'downloads_dir = "{d}"\n')
        self.assertEqual(cli.load_config(cfg, explicit=True)["downloads_dir"], d)
        with open(cfg, "w") as f:
            f.write("downloads_dir = 3\n")
        with self.assertRaises(SystemExit):
            cli.load_config(cfg, explicit=True)
        args = cli.parser().parse_args(["web", "--downloads-dir", d])
        self.assertEqual(args.downloads_dir, d)

    def test_serve_refuses_a_missing_folder(self):
        d = tempfile.mkdtemp()
        with self.assertRaises(SystemExit):
            web.serve(os.path.join(d, "c.toml"), port=0, downloads_dir=os.path.join(d, "nope"))

    def test_cli_passes_the_config_value(self):
        d = tempfile.mkdtemp()
        cfg = os.path.join(d, "config.toml")
        with open(cfg, "w") as f:
            f.write(f'downloads_dir = "{d}"\n')
        with mock.patch.object(web, "serve", return_value=0) as serve:
            cli.main(["--config", cfg, "web"])
        self.assertEqual(serve.call_args.kwargs["downloads_dir"], d)


if __name__ == "__main__":
    unittest.main()
