"""U13: the PC agent's keep lists with the REAL Syncthing v2.1.7 (C:\\Users\\princ\\ServerBuild\\_bin\\syncthing.exe).

Two real instances on U13 ports, temp homes inside U13\\_tmp: "S" = the server (GUI 19326+2 = 19328, listen 19329) and
"PC" (GUI 19326, listen 19327). A fake hub on 19339 serves the PC template and answers api/cloud/insync from the REAL
server's REST (/rest/db/completion?device=<PC> "sequence" and needs, /rest/db/file of the entry), as U12's hub does.
The staged agent runs as "agent.ps1 -Once" against the real PC instance.

One ordered scenario (each step needs the one before):
 1 migration: a v1 PC folder with the owner's entries ("Taxes", "Photos [2024]") gets .stkeep FIRST (every entry that is
   on the PC now) and the v2 PC template; once shared, both entries upload; the server-only "Archive" is NOT downloaded
   and the server counts the PC 100 % in sync; nothing on the PC or the server is removed
 2 auto-keep: a new local entry ("New Project") is kept by the agent and uploads
 3 keep from the app (bridge "keep"): "Archive" downloads to the PC
 4 free up space (bridge "free" for "Taxes"): the hub's insync check (real sequences) says yes, the keep line goes,
   Syncthing takes it (the PC's index says ignored), the local copy moves to the (test) Recycle Bin - and the server
   still has Taxes with the same bytes (no delete reached it, nothing in its .stversions)
 5 an entry holding a file that never goes to the server ("Code\\.git\\HEAD": a mandatory rule) is NOT freed up: the
   agent compares the files on disk with Syncthing's index (/rest/db/browse) and refuses; nothing is removed

It also showed two facts the fakes now copy: /rest/db/ignores "expanded" lists patterns case-folded ("(?i)!/taxes",
"(?i)/*"), and /rest/db/browse leaves out every never-indexed (ignored) file.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest

import u10_common as c
import u13_support as s

CODE_ROOT = os.path.dirname(c.HERE)
if CODE_ROOT not in sys.path:
    sys.path.insert(0, CODE_ROOT)
from hub.st import ST, STError, apply_options_xml  # noqa: E402

NO_WINDOW = 0x08000000


def port_free(port):
    so = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        so.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        so.close()


def wait_for(fn, timeout=60.0, interval=0.5):
    end = time.time() + timeout
    while True:
        try:
            v = fn()
        except (STError, OSError, ValueError, KeyError):
            v = None
        if v:
            return v
        if time.time() >= end:
            return v
        time.sleep(interval)


def tree(p):
    out = []
    for r, ds, fs in os.walk(p):
        ds[:] = [d for d in ds if d not in (".stfolder", ".stversions")]
        for f in fs:
            out.append(os.path.relpath(os.path.join(r, f), p).replace("\\", "/"))
    return sorted(out)


class Instance:
    def __init__(self, name, base, gui_port, listen_port, apikey):
        self.name = name
        self.home = os.path.join(base, "st-" + name)
        self.gui = "127.0.0.1:%d" % gui_port
        self.listen = "tcp://127.0.0.1:%d" % listen_port
        self.apikey = apikey
        self.st = ST(self.gui, lambda: self.apikey, timeout=30, listen=self.listen, max_kbps=0)
        self.proc = None
        self.device_id = ""
        self.env = c.isolated_env(base)
        self.env["STNOUPGRADE"] = "1"

    def run(self, *args):
        r = subprocess.run([c.SYNCTHING_EXE, *args], capture_output=True, text=True, timeout=120,
                           creationflags=NO_WINDOW, env=self.env, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout or "") + (r.stderr or "")

    def generate(self):
        os.makedirs(self.home, exist_ok=True)
        rc, out = self.run("generate", "--home=" + self.home, "--no-port-probing")
        if rc != 0:
            raise RuntimeError("generate %s: %s" % (self.name, out[-500:]))
        apply_options_xml(os.path.join(self.home, "config.xml"), self.gui, self.listen, self.apikey, max_kbps=0, pc=True)
        rc, out = self.run("device-id", "--home=" + self.home)
        self.device_id = out.strip().splitlines()[-1].strip()

    def start(self):
        args = [c.SYNCTHING_EXE, "serve", "--home=" + self.home, "--no-browser", "--no-restart", "--no-upgrade",
                "--log-file=" + os.path.join(self.home, "syncthing.log")]
        self.proc = subprocess.Popen(args, creationflags=NO_WINDOW, env=self.env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=self.home)
        if not wait_for(self.st.health, 90):
            raise RuntimeError("Syncthing %s did not come up on %s" % (self.name, self.gui))
        wait_for(self.st.ping, 30)

    def stop(self):
        if self.proc is None:
            return
        try:
            self.st.shutdown()
        except STError:
            pass
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            c.kill_pids([self.proc.pid])
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                pass
        self.proc = None

    def file_info(self, fid, rel):
        try:
            return self.st.get("/rest/db/file", {"folder": fid, "file": rel})
        except STError as e:
            if e.status == 404:
                return None
            raise

    def connected(self, dev):
        cc = (self.st.connections() or {}).get("connections") or {}
        return bool((cc.get(dev) or {}).get("connected"))

    def idle(self, fid):
        st = self.st.db_status(fid)
        return st.get("state") == "idle" and int(st.get("needFiles") or 0) == 0 and int(st.get("needDeletes") or 0) == 0


class RealInsyncHub(s.CloudFakeHub):
    """the fake hub, but api/cloud/insync is answered from the REAL server instance (U12 KEEP-MECHANICS section 4)"""

    def __init__(self, port, server, pc_id):
        self.server = server
        self.pc_id = pc_id
        super().__init__(port)

    def route(self, method, path, q, raw, headers):
        if method == "GET" and path == "/api/cloud/insync":
            self.insync_queries.append(q)
            return 200, self.real_insync(q), None, "application/json", {}
        return super().route(method, path, q, raw, headers)

    def real_insync(self, q):
        folder, rel = q.get("folder", ""), q.get("path", "")
        seq_pc = int(q.get("sequence") or -1)
        comp = self.server.st.completion(folder, self.pc_id)
        fi = self.server.file_info(folder, rel)
        seq_srv = int(comp.get("sequence") or -1)
        need = int(comp.get("needItems") or 0) + int(comp.get("needDeletes") or 0)
        has = bool(fi and not ((fi.get("global") or {}).get("deleted")))
        ok = seq_pc >= 0 and seq_srv >= seq_pc and need == 0 and has
        reason = "" if ok else "the server does not have this PC's latest version of %s yet" % rel
        return {"folder": folder, "path": rel, "device": q.get("device"), "in_sync": ok, "reason": reason,
                "checked": {"sequence_pc": seq_pc, "sequence_server": seq_srv, "need_items": need, "server_has_path": has,
                            "folder_state": "idle"}}


@unittest.skipUnless(os.path.exists(c.SYNCTHING_EXE), "no syncthing.exe in ServerBuild\\_bin")
class TestRealSyncthingKeep(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ports = (s.PORT_RST_PC_GUI, s.PORT_RST_PC_SYNC, s.PORT_RST_SRV_GUI, s.PORT_RST_SRV_SYNC, s.PORT_HUB4)
        busy = [p for p in ports if not port_free(p)]
        if busy:
            raise AssertionError("U13 ports busy: %s" % busy)
        cls.base, cls.home, cfg0, p = s.make_home("realsync", st_port=s.PORT_RST_PC_GUI, hub_port=s.PORT_HUB4,
                                                  files_in_base="PC Home Cloud")
        cls.pcf = p["files"]
        cls.srvf = os.path.join(cls.base, "Server Files")
        cls.PC = Instance("PC", cls.base, s.PORT_RST_PC_GUI, s.PORT_RST_PC_SYNC, c.API_KEY)
        cls.S = Instance("S", cls.base, s.PORT_RST_SRV_GUI, s.PORT_RST_SRV_SYNC, "u13-real-server-key-0123456789ab")
        cls.hub = None
        try:
            cls.PC.generate()
            cls.S.generate()
            cfg = c.read_json(os.path.join(cls.home, "client.json"))
            cfg.update({"device_id": cls.PC.device_id, "server_device_id": cls.S.device_id})
            c.write_json(os.path.join(cls.home, "client.json"), cfg)
            cls.hub = RealInsyncHub(s.PORT_HUB4, cls.S, cls.PC.device_id).start()
            # the server: its own copy of the files folder with a server-only entry
            data = s.fixture("stignore-files.txt")
            server_part = data[:data.find(b"\n// ==== Home Cloud keep section") + 1]
            os.makedirs(os.path.join(cls.srvf, ".stfolder"))
            with open(os.path.join(cls.srvf, ".stignore"), "wb") as fh:
                fh.write(server_part)
            with open(os.path.join(cls.srvf, ".stglobalignore"), "wb") as fh:
                fh.write(s.fixture("stglobalignore.txt"))
            os.makedirs(os.path.join(cls.srvf, "Archive"))
            with open(os.path.join(cls.srvf, "Archive", "old.txt"), "wb") as fh:
                fh.write(b"only on the server\r\n")
            # the PC: a v1 folder (no keep section yet) with the owner's files
            s.write_v1_layout(cls.pcf, "files")
            cls.taxes = os.urandom(300000)
            os.makedirs(os.path.join(cls.pcf, "Taxes"))
            with open(os.path.join(cls.pcf, "Taxes", "report.pdf"), "wb") as fh:
                fh.write(cls.taxes)
            os.makedirs(os.path.join(cls.pcf, "Photos [2024]"))
            with open(os.path.join(cls.pcf, "Photos [2024]", "p.jpg"), "wb") as fh:
                fh.write(b"JPEG" * 1000)
            cls.PC.start()
            cls.S.start()
            cls.S.st.add_device(cls.PC.device_id, "PC", ("dynamic",))
            cls.PC.st.add_device(cls.S.device_id, "S", (cls.S.listen,))
            if not wait_for(lambda: cls.S.connected(cls.PC.device_id), 60):
                raise RuntimeError("the PC did not connect to the server")
            # the PC knows the folder (not shared yet: the agent migrates it first); the server has it shared with the PC
            cls.PC.st.add_folder("files", cls.pcf, "files", "sendreceive", None, devices=[])
            cls.S.st.add_folder("files", cls.srvf, "files", "sendreceive", None, devices=[cls.PC.device_id])
            wait_for(lambda: cls.PC.st.db_status("files").get("state") == "idle", 60)
        except Exception:
            cls.cleanup()
            raise

    @classmethod
    def cleanup(cls):
        for i in (getattr(cls, "PC", None), getattr(cls, "S", None)):
            if i:
                i.stop()
        if getattr(cls, "hub", None):
            cls.hub.stop()

    @classmethod
    def tearDownClass(cls):
        cls.cleanup()

    def once(self, extra=None):
        rc, out, so, se = s.run_once(self.home, self.base, extra, timeout=300)
        self.assertEqual(rc, 0, "stdout=%s stderr=%s" % (so[-3000:], se[-3000:]))
        self.assertEqual(se.strip(), "", se[-3000:])
        return out

    def settle(self, timeout=90):
        self.PC.st.scan("files")
        self.S.st.scan("files")
        ok = wait_for(lambda: self.PC.idle("files") and self.S.idle("files")
                      and int(self.S.st.completion("files", self.PC.device_id).get("needItems") or 0) == 0
                      and int(self.PC.st.completion("files", self.S.device_id).get("needItems") or 0) == 0, timeout)
        self.assertTrue(ok, "Syncthing did not settle")
        time.sleep(1.5)

    def test_keep_lists_with_real_syncthing(self):
        PC, S = self.PC, self.S
        # 1 migration: .stkeep first with every entry on the PC now, then the v2 PC template; then shared
        self.once()
        self.assertEqual(s.read_keep(self.pcf), ["Photos [2024]", "Taxes"])
        self.assertEqual(c.rb(os.path.join(self.pcf, ".stignore")), s.fixture("stignore-files.txt"))
        self.assertLessEqual(os.stat(os.path.join(self.pcf, ".stkeep")).st_mtime_ns, os.stat(os.path.join(self.pcf, ".stignore")).st_mtime_ns)
        PC.st.share("files", S.device_id)
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.srvf, "Taxes", "report.pdf")), 90), tree(self.srvf))
        self.settle()
        self.assertEqual(c.rb(os.path.join(self.srvf, "Taxes", "report.pdf")), self.taxes)
        self.assertTrue(os.path.exists(os.path.join(self.srvf, "Photos [2024]", "p.jpg")))
        self.assertFalse(os.path.exists(os.path.join(self.pcf, "Archive")), "a cloud-only entry was downloaded")
        self.assertEqual(int(S.st.completion("files", PC.device_id).get("completion") or 0), 100)
        self.assertEqual(c.rb(os.path.join(self.srvf, "Archive", "old.txt")), b"only on the server\r\n")
        self.assertFalse(os.path.exists(os.path.join(self.srvf, ".stkeep")), ".stkeep must never reach the server")
        # 2 auto-keep: a new entry on the PC is kept and uploads
        os.makedirs(os.path.join(self.pcf, "New Project"))
        with open(os.path.join(self.pcf, "New Project", "plan.txt"), "wb") as fh:
            fh.write(b"the plan\r\n")
        self.once()
        self.assertEqual(s.read_keep(self.pcf), ["Photos [2024]", "Taxes", "New Project"])
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.srvf, "New Project", "plan.txt")), 90))
        # 3 keep from the app: the server-only entry downloads
        s.write_cmd(self.home, "k-1", "keep", {"folder": "files", "name": "Archive", "keep": True})
        self.once()
        self.assertTrue(s.cmd_result(self.home, "k-1")["ok"])
        self.assertIn("Archive", s.read_keep(self.pcf))
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.pcf, "Archive", "old.txt")), 90), tree(self.pcf))
        self.settle()
        # 4 free up space for Taxes: insync (real sequences) -> keep line goes -> ignored -> Recycle Bin; server keeps it
        s.write_cmd(self.home, "f-1", "free", {"folder": "files", "name": "Taxes"})
        self.once({"HOMECLOUD_TEST_ONCE_WORK_S": "120"})
        r = s.cmd_result(self.home, "f-1")
        self.assertIsNotNone(r, s.agent_log(self.home)[-3000:])
        self.assertTrue(r["ok"], (r, s.agent_log(self.home)[-3000:]))
        self.assertFalse(os.path.exists(os.path.join(self.pcf, "Taxes")))
        self.assertNotIn("Taxes", s.read_keep(self.pcf))
        self.assertTrue(self.hub.insync_queries, "the hub was not asked")
        self.assertEqual(self.hub.insync_queries[-1]["path"], "Taxes")
        recycle = s.env_for(self.base)["HOMECLOUD_TEST_RECYCLE"]
        moved = [f for f in tree(recycle) if f.endswith("report.pdf")]
        self.assertTrue(moved, tree(recycle))
        self.assertEqual(c.rb(os.path.join(recycle, *moved[0].split("/"))), self.taxes)
        info = PC.file_info("files", "Taxes")
        self.assertTrue(info is None or (info.get("local") or {}).get("ignored"), info)
        # the server still has Taxes, unchanged, after everything has settled; no delete reached it
        self.settle()
        time.sleep(3)
        self.assertEqual(c.rb(os.path.join(self.srvf, "Taxes", "report.pdf")), self.taxes)
        self.assertFalse(os.path.exists(os.path.join(self.srvf, ".stversions")))
        g = S.file_info("files", "Taxes/report.pdf")
        self.assertFalse((g.get("global") or {}).get("deleted"), g)
        # every other entry is untouched on both sides
        for rel in ("Photos [2024]/p.jpg", "New Project/plan.txt", "Archive/old.txt"):
            self.assertTrue(os.path.exists(os.path.join(self.pcf, *rel.split("/"))), rel)
            self.assertTrue(os.path.exists(os.path.join(self.srvf, *rel.split("/"))), rel)
        # 5 an entry with a file that never goes to the server (.git is a mandatory rule) is never freed up
        os.makedirs(os.path.join(self.pcf, "Code", ".git"))
        with open(os.path.join(self.pcf, "Code", ".git", "HEAD"), "wb") as fh:
            fh.write(b"ref: refs/heads/main\n")
        with open(os.path.join(self.pcf, "Code", "main.py"), "wb") as fh:
            fh.write(b"print(1)\r\n")
        self.once()
        self.assertIn("Code", s.read_keep(self.pcf))
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.srvf, "Code", "main.py")), 90))
        self.settle()
        s.write_cmd(self.home, "f-2", "free", {"folder": "files", "name": "Code"})
        self.once({"HOMECLOUD_TEST_ONCE_WORK_S": "60"})
        r = s.cmd_result(self.home, "f-2")
        self.assertFalse(r["ok"], r)
        self.assertIn("never sent to the server (for example Code/.git/HEAD)", r["error"])
        self.assertIn("Code", s.read_keep(self.pcf))
        self.assertEqual(c.rb(os.path.join(self.pcf, "Code", ".git", "HEAD")), b"ref: refs/heads/main\n")
        self.assertFalse(os.path.exists(os.path.join(self.srvf, "Code", ".git")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
