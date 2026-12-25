import faulthandler
import socket
import subprocess
import sys
import threading
import time

import pymysql
import requests

from benchbox.platforms.doris import DorisAdapter
from benchbox.platforms.starrocks import stream_load as sr

E = sys.argv[1]
CF = f"docker/{E}/docker-compose.yml"
FE_SQL = 19031 if E == "doris" else 19030
BE_HTTP = 18040
faulthandler.dump_traceback_later(100, repeat=True)
AUTH = ("root", "")
DB = "probe_db"


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True, check=True).stdout.strip()


def cid():
    return sh("docker", "compose", "-f", CF, "ps", "-q", E)


def ip():
    return sh("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", cid())


def sql(q, show=False):
    c = pymysql.connect(host="127.0.0.1", port=FE_SQL, user="root", password="", autocommit=True)
    try:
        cur = c.cursor()
        cur.execute(q)
        rows = cur.fetchall()
        if show:
            print("SQL", q, "->", [d[0] for d in cur.description or []], rows, flush=True)
        return rows
    except Exception as exc:
        if show:
            print("SQL", q, "!!", exc, flush=True)
            return None
        raise
    finally:
        c.close()


def table(name):
    sql(f"CREATE DATABASE IF NOT EXISTS {DB}")
    sql(f"DROP TABLE IF EXISTS {DB}.{name}")
    sql(
        f"CREATE TABLE {DB}.{name} (id INT, v VARCHAR(20)) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES('replication_num'='1')"
    )
    time.sleep(2)


def count(name):
    return sql(f"SELECT COUNT(*) FROM {DB}.{name}")[0][0]


def raw_put(name, body, label=None, extra=None, base=None):
    s = requests.Session()
    headers = {
        "Expect": "100-continue",
        "format": "csv",
        "column_separator": ",",
        "max_filter_ratio": "0",
        **(extra or {}),
    }
    if label:
        headers["label"] = label
    url = f"http://127.0.0.1:{BE_HTTP}/api/{DB}/{name}/_stream_load"
    r = s.put(url, data=body, headers=headers, auth=AUTH, timeout=90, allow_redirects=False)
    print("PUT", name, label, "->", r.status_code, " ".join(r.text.split()), flush=True)
    return r


def state(label):
    try:
        r = requests.get(f"http://{ip()}:8030/api/{DB}/get_load_state", params={"label": label}, auth=AUTH, timeout=20)
        print("get_load_state", label, "->", r.status_code, " ".join(r.text.split()), flush=True)
    except Exception as exc:
        print("get_load_state", label, "!!", exc, flush=True)


def evidence(label, txn=None):
    state(label)
    if E == "doris":
        sql(f"SHOW TRANSACTION FROM {DB} WHERE label = '{label}'", True)
        sql(f"SHOW STREAM LOAD FROM {DB} WHERE Label = '{label}'", True)
    else:
        if txn is not None:
            sql(f"SHOW TRANSACTION FROM {DB} WHERE id = {txn}", True)
        sql(f"SHOW TRANSACTION FROM {DB} WHERE label = '{label}'", True)
        sql(f"SELECT * FROM information_schema.loads WHERE label = '{label}'", True)


class Proxy:
    def __init__(self):
        self.drops = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            client, _ = self.sock.accept()
            server = socket.create_connection(("127.0.0.1", BE_HTTP))
            drop = self.drops > 0
            if drop:
                self.drops -= 1
            threading.Thread(target=self.up, args=(client, server), daemon=True).start()
            threading.Thread(target=self.down, args=(server, client, drop), daemon=True).start()

    def up(self, src, dst):
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass

    def down(self, src, dst, drop):
        try:
            while data := src.recv(65536):
                if drop and not data.startswith(b"HTTP/1.1 100"):
                    time.sleep(1)
                    while b'"Status"' not in data:
                        more = src.recv(65536)
                        if not more:
                            break
                        data += more
                    print("PROXY dropped server answer:", " ".join(data.decode(errors="replace").split()), flush=True)
                    break
                dst.sendall(data)
        except OSError:
            pass
        for s in (dst, src):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Log:
    def __getattr__(self, n):
        return lambda *a, **k: print("LOG", n, a[0] % a[1:] if len(a) > 1 else a[0], flush=True)


def lost_response():
    table("lost")
    proxy = Proxy()
    proxy.drops = 1
    body = b"1,a\n2,b\n3,c\n"
    try:
        if E == "doris":
            adapter = DorisAdapter(
                host="127.0.0.1",
                port=FE_SQL,
                http_port=proxy.port,
                be_http_port=BE_HTTP,
                username="root",
                password="",
                database=DB,
            )
            url = f"http://127.0.0.1:18030/api/{DB}/lost/_stream_load"
            resp = adapter._stream_load_put(url, body, adapter._stream_load_headers(format_name="csv", delimiter=","))
            result = adapter._handle_stream_load_response(resp, context="probe")
            print("LOADER RESULT", result, flush=True)
        else:
            target = sr.StreamLoadTarget("127.0.0.1", proxy.port, DB, "root", "")
            print(
                "LOADER RESULT",
                sr.stream_load(target, "lost", {"column_separator": ",", "format": "CSV"}, lambda: iter([body]), Log()),
            )
    except Exception as exc:
        print("LOADER RAISED", type(exc).__name__, exc, flush=True)
    time.sleep(3)
    print("BEFORE-FIX lost response: table rows =", count("lost"), "(file has 3)", flush=True)


def labels():
    table("lab")
    body = b"1,a\n2,b\n"
    run = f"r{int(time.time())}"
    r = raw_put("lab", body, f"{run}-ok")
    if E == "starrocks":
        sql(
            f"SELECT LABEL, STATE, SINK_ROWS, FILTERED_ROWS, JOB_ID FROM information_schema.loads WHERE label = '{run}-ok'",
            True,
        )
        sql(f"SHOW STREAM LOAD FROM {DB}", True)
        x = requests.get(
            f"http://127.0.0.1:{BE_HTTP}/api/{DB}/get_load_state", params={"label": f"{run}-ok"}, auth=AUTH, timeout=20
        )
        print("get_load_state on BE ->", x.status_code, x.text[:300], flush=True)
    raw_put("lab", body, f"{run}-ok")
    if E == "starrocks":
        time.sleep(20)
        sql(
            f"SELECT LABEL, STATE, SINK_ROWS, FILTERED_ROWS, JOB_ID FROM information_schema.loads WHERE label = '{run}-ok'",
            True,
        )
        sql(f"SELECT LABEL, STATE, SINK_ROWS, JOB_ID FROM _statistics_.loads_history WHERE label = '{run}-ok'", True)
    evidence(f"{run}-ok", r.json().get("TxnId"))
    r = raw_put("lab", b"x,a\n", f"{run}-bad", {"strict_mode": "true"})
    evidence(f"{run}-bad", r.json().get("TxnId"))
    raw_put("lab", body, f"{run}-bad")
    raw_put("lab", body, f"{run}-bad")
    evidence(f"{run}-bad")
    state(f"{run}-never")
    print("labels rows", count("lab"), flush=True)

    table("run")

    def slow():
        for i in range(8):
            yield f"{i},s\n".encode()
            time.sleep(1)

    t = threading.Thread(target=raw_put, args=("run", slow(), f"{run}-slow"))
    t.start()
    time.sleep(3)
    raw_put("run", body, f"{run}-slow")
    evidence(f"{run}-slow")
    t.join()
    print("running rows", count("run"), flush=True)


def wait_up():
    for _ in range(120):
        try:
            table("up")
            if raw_put("up", b"1,a\n").json().get("Status") == "Success":
                return
        except Exception as exc:
            print("waiting", exc, flush=True)
        time.sleep(5)
    raise SystemExit("server never ready")


def debug(action, name="PublishVersionDaemon.stop_publish"):
    r = requests.post(f"http://{ip()}:8030/api/debug_point/{action}/{name}", auth=AUTH, timeout=20)
    print("debug_point", action, r.status_code, r.text, flush=True)


def conf(line, path_glob):
    sh(
        "docker",
        "exec",
        cid(),
        "sh",
        "-c",
        f'f=$(find / -name fe.conf -path "{path_glob}" 2>/dev/null | head -1); echo conf $f; echo "{line}" >> "$f"',
    )
    sh("docker", "restart", cid())
    time.sleep(30)
    wait_up()


def publish_timeout():
    if E == "doris":
        conf("enable_debug_points=true", "*fe/conf*")
    else:
        conf("publish_version_interval_ms=45000", "*fe/conf*")
    table("pt")
    if E == "doris":
        debug("add")
    run = f"p{int(time.time())}"
    body = b"1,a\n2,b\n"
    started = time.time()
    r = raw_put("pt", body, f"{run}-pt", {"timeout": "15"})
    print("took", round(time.time() - started, 1), "rows visible now", count("pt"), flush=True)
    evidence(f"{run}-pt", r.json().get("TxnId"))
    raw_put("pt", body, f"{run}-pt", {"timeout": "15"})
    if E == "doris":
        debug("remove")
    for i in range(30):
        time.sleep(3)
        if count("pt"):
            break
    print("rows visible after", (i + 1) * 3, "s:", count("pt"), flush=True)
    evidence(f"{run}-pt", r.json().get("TxnId"))


wait_up()
print("VERSION", sql("SHOW FRONTENDS"), flush=True)
for step in (lost_response, labels, publish_timeout):
    print("=====", step.__name__, flush=True)
    try:
        step()
    except Exception:
        import traceback

        traceback.print_exc()
