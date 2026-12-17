#!/usr/bin/env python3
"""A small, dependency-free server status dashboard."""

import json
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


STARTED_AT = time.monotonic()
CPU_LOCK = threading.Lock()
CPU_PERCENT = None

PAGE = """<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="30">
  <title>サーバー状態</title>
  <style>
    :root { color-scheme: light dark; font-family: system-ui, sans-serif; }
    body { max-width: 760px; margin: 3rem auto; padding: 0 1rem; }
    h1 { margin-bottom: .25rem; }
    #updated { color: #777; margin-top: 0; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 1rem; }
    .card { border: 1px solid #8885; border-radius: 12px; padding: 1rem; }
    .label { color: #777; margin: 0; }
    .value { font-size: 1.6rem; font-weight: 650; margin: .4rem 0; }
    .ok { color: #16803c; }
    .bar { height: 8px; background: #8883; border-radius: 8px; overflow: hidden; }
    .bar span { display: block; height: 100%; background: #3984e8; width: 0; }
  </style>
</head>
<body>
  <h1>サーバー状態</h1>
  <p id="updated">読み込み中...</p>
  <main class="grid">
    <section class="card"><p class="label">アプリケーション</p>
      <p class="value ok" id="app">確認中...</p><div id="uptime"></div></section>
    <section class="card"><p class="label">CPU使用率</p>
      <p class="value" id="cpu">--</p><div class="bar"><span id="cpu-bar"></span></div></section>
    <section class="card"><p class="label">メモリ使用量</p>
      <p class="value" id="memory">--</p><div class="bar"><span id="memory-bar"></span></div></section>
    <section class="card"><p class="label">ディスク使用量（/）</p>
      <p class="value" id="disk">--</p><div class="bar"><span id="disk-bar"></span></div></section>
  </main>
  <script>
    const formatBytes = n => n == null ? "取得できません" :
      n >= 1024 ** 3 ? (n / 1024 ** 3).toFixed(1) + " GB" :
      (n / 1024 ** 2).toFixed(0) + " MB";
    const setUsage = (id, usage, total) => {
      document.getElementById(id).textContent =
        usage == null || total == null ? "取得できません" :
        `${formatBytes(usage)} / ${formatBytes(total)} (${(usage / total * 100).toFixed(1)}%)`;
      document.getElementById(id + "-bar").style.width =
        usage == null || !total ? "0" : `${Math.min(100, usage / total * 100)}%`;
    };
    async function refresh() {
      try {
        const response = await fetch("/api/status", { cache: "no-store" });
        if (!response.ok) throw new Error("status request failed");
        const status = await response.json();
        document.getElementById("app").textContent = status.application.status === "ok" ? "稼働中" : "異常";
        document.getElementById("uptime").textContent = `稼働時間: ${status.application.uptime}`;
        document.getElementById("cpu").textContent =
          status.cpu.percent == null ? "取得できません" : `${status.cpu.percent.toFixed(1)}%`;
        document.getElementById("cpu-bar").style.width =
          status.cpu.percent == null ? "0" : `${status.cpu.percent}%`;
        setUsage("memory", status.memory.used_bytes, status.memory.total_bytes);
        setUsage("disk", status.disk.used_bytes, status.disk.total_bytes);
        document.getElementById("updated").textContent =
          `最終更新: ${new Date(status.timestamp).toLocaleTimeString()}`;
      } catch {
        document.getElementById("app").textContent = "状態を取得できません";
      }
    }
    refresh();
    setInterval(refresh, 5000);
  </script>
</body>
</html>
"""


def _read_cpu_times():
    with open("/proc/stat", encoding="ascii") as stat_file:
        fields = stat_file.readline().split()[1:]
    values = [int(value) for value in fields]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values[:8]), idle


def _sample_cpu():
    global CPU_PERCENT
    try:
        previous = _read_cpu_times()
        while True:
            time.sleep(1)
            current = _read_cpu_times()
            total_delta = current[0] - previous[0]
            idle_delta = current[1] - previous[1]
            with CPU_LOCK:
                CPU_PERCENT = (
                    round((1 - idle_delta / total_delta) * 100, 1)
                    if total_delta > 0
                    else None
                )
            previous = current
    except (OSError, ValueError, IndexError):
        return


def _memory_usage():
    try:
        values = {}
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                key, raw_value = line.split(":", 1)
                values[key] = int(raw_value.split()[0]) * 1024
        total = values["MemTotal"]
        available = values.get("MemAvailable", values.get("MemFree", 0))
        used = total - available

        # Prefer the container's cgroup limit when one is configured.
        for limit_path, usage_path in (
            ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
            (
                "/sys/fs/cgroup/memory/memory.limit_in_bytes",
                "/sys/fs/cgroup/memory/memory.usage_in_bytes",
            ),
        ):
            try:
                with open(limit_path, encoding="ascii") as limit_file:
                    raw_limit = limit_file.read().strip()
                if raw_limit == "max":
                    continue
                limit = int(raw_limit)
                with open(usage_path, encoding="ascii") as usage_file:
                    container_used = int(usage_file.read().strip())
                if 0 < limit < total:
                    return {"used_bytes": container_used, "total_bytes": limit}
            except (OSError, ValueError):
                continue
        return {"used_bytes": used, "total_bytes": total}
    except (OSError, ValueError, KeyError, IndexError):
        return {"used_bytes": None, "total_bytes": None}


def _format_uptime(seconds):
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        return f"{days}日 {hours}時間"
    if hours:
        return f"{hours}時間 {minutes}分"
    if minutes:
        return f"{minutes}分 {seconds}秒"
    return f"{seconds}秒"


def get_status():
    disk = shutil.disk_usage("/")
    with CPU_LOCK:
        cpu_percent = CPU_PERCENT
    memory = _memory_usage()
    return {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "application": {
            "status": "ok",
            "uptime": _format_uptime(time.monotonic() - STARTED_AT),
        },
        "cpu": {"percent": cpu_percent},
        "memory": memory,
        "disk": {"used_bytes": disk.used, "total_bytes": disk.total},
    }


class StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/healthz", "/readyz"):
            self._send(200, "ok\n", "text/plain; charset=utf-8")
        elif self.path == "/api/status":
            self._send(
                200,
                json.dumps(get_status(), ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        elif self.path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        else:
            self._send(404, "not found\n", "text/plain; charset=utf-8")

    def _send(self, status, body, content_type):
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format_string, *args):
        print(
            f'{self.log_date_time_string()} {self.client_address[0]} '
            f'{format_string % args}',
            flush=True,
        )


def main():
    threading.Thread(target=_sample_cpu, daemon=True).start()
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), StatusHandler)
    print(f"Server status dashboard listening on 0.0.0.0:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
