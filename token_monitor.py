#!/usr/bin/env python3
"""Near real-time token usage monitor for the OpenCode Go provider.

Uses only the Python standard library. It polls OpenCode's local HTTP API
(authenticated with the password from ~/.config/opencode/service.json), filters
sessions to the `opencode-go` provider by default, and shows live token counts,
a tokens/second chart, and per-model breakdowns.
"""

import base64
import csv
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

APP_TITLE = "OpenCode Go - Live Token Usage"
CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".config", "opencode")
SERVICE_JSON = os.path.join(CONFIG_DIR, "service.json")
FALLBACK_URL = "http://127.0.0.1:28894"
PROVIDER = "opencode-go"


# --------------------------------------------------------------------------
# API helpers
# --------------------------------------------------------------------------
def read_password():
    try:
        with open(SERVICE_JSON, "r", encoding="utf-8") as fh:
            return json.load(fh).get("password", "")
    except Exception:
        return ""


def discover_base_url():
    """Find the local OpenCode server URL. Prefers an explicit env override."""
    env_url = os.environ.get("OPENCODE_BASE_URL")
    if env_url:
        return env_url.rstrip("/")

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            ["opencode", "api", "get", "/api/info"],
            capture_output=True, text=True, timeout=12, creationflags=flags,
        )
        raw = proc.stdout
        start, end = raw.find("{"), raw.rfind("}")
        if proc.returncode == 0 and start >= 0 and end > start:
            info = json.loads(raw[start:end + 1])
            urls = info.get("urls", [])
            for url in urls:
                if url.startswith("http://127.0.0.1") or url.startswith("http://localhost"):
                    return url.rstrip("/")
            for url in urls:
                if url.startswith("http://"):
                    return url.rstrip("/")
    except Exception:
        pass
    return FALLBACK_URL


def api_get(base_url, password, path, params=None):
    url = base_url + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {}
    if password:
        token = base64.b64encode(("opencode:" + password).encode()).decode()
        headers["Authorization"] = "Basic " + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def blank_tokens():
    return {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}


def add_tokens(dst, src):
    src = src or {}
    for key in ("input", "output", "reasoning"):
        dst[key] += int(src.get(key, 0) or 0)
    cache = src.get("cache") or {}
    dst["cache"]["read"] += int(cache.get("read", 0) or 0)
    dst["cache"]["write"] += int(cache.get("write", 0) or 0)


def session_tokens(session):
    result = blank_tokens()
    add_tokens(result, session.get("tokens"))
    return result


def fmt_count(number):
    number = int(number or 0)
    if number >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}K"
    return str(number)


def fmt_cost(value):
    return f"${float(value or 0):,.4f}"


def build_snapshot(settings):
    """Fetch one consistent snapshot of live usage from the OpenCode API."""
    base = settings["base_url"]
    password = settings["password"]

    sessions = api_get(base, password, "/api/session", {"limit": 100}).get("data", [])
    active = api_get(base, password, "/api/session/active").get("data", {})
    active_ids = set(active.keys()) if isinstance(active, dict) else set()

    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    stats = None
    try:
        stats = api_get(base, password, "/api/experimental/session/stats", {
            "from": int(midnight.timestamp() * 1000),
            "to": int(time.time() * 1000),
        }).get("data")
    except Exception:
        stats = None

    provider = settings["provider"]
    if provider != "All providers":
        sessions = [
            session for session in sessions
            if (session.get("model") or {}).get("providerID") == provider
        ]

    models = (stats or {}).get("models", [])
    if provider != "All providers":
        models = [
            model for model in models
            if (model.get("model") or {}).get("providerID") == provider
        ]

    today_tokens = blank_tokens()
    for model in models:
        add_tokens(today_tokens, model.get("tokens"))
    today_cost = sum(float(m.get("cost", 0) or 0) for m in models)

    live_total = blank_tokens()
    for session in sessions:
        add_tokens(live_total, session.get("tokens"))

    active_count = sum(1 for s in sessions if s.get("id") in active_ids)

    return {
        "time": time.time(),
        "sessions": sessions,
        "active_ids": active_ids,
        "models": models,
        "today_tokens": today_tokens,
        "today_cost": today_cost,
        "live_total": (
            live_total["input"] + live_total["output"] + live_total["reasoning"]
            + live_total["cache"]["read"] + live_total["cache"]["write"]
        ),
        "active_count": active_count,
        "session_count": (stats or {}).get("sessions"),
    }


class Poller(threading.Thread):
    def __init__(self, out_queue, settings, stop_event):
        super().__init__(daemon=True)
        self.out_queue = out_queue
        self.settings = settings
        self.stop_event = stop_event

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.out_queue.put(build_snapshot(self.settings))
            except Exception as exc:
                self.out_queue.put({
                    "error": f"{type(exc).__name__}: {exc}",
                    "time": time.time(),
                })
                # Credentials or port may have changed on a service restart.
                self.settings["password"] = read_password()
                self.settings["base_url"] = discover_base_url()
            self.stop_event.wait(float(self.settings["interval"]))


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("1200x760")
        root.minsize(920, 620)

        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self.settings = {
            "base_url": discover_base_url(),
            "password": read_password(),
            "provider": PROVIDER,
            "interval": 1.0,
            "active_only": False,
        }

        self.history = deque(maxlen=120)
        self.prev_total = None
        self.prev_time = None
        self.current_rate = 0.0
        self.latest = None

        self.status = tk.StringVar(value="Connecting...")
        self.conn = tk.StringVar(value="CONNECTING")
        self.build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        threading.Thread(target=self._start_poller, daemon=True).start()
        self.root.after(120, self.drain)

    def _start_poller(self):
        self.poller = Poller(self.queue, self.settings, self.stop_event)
        self.poller.start()

    # ---------------- layout ----------------
    def build_ui(self):
        style = ttk.Style()
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Card.TLabelframe.Label", foreground="#8b949e", font=("Segoe UI", 9))
        style.configure("Big.TLabel", font=("Consolas", 19, "bold"), foreground="#58a6ff")
        style.configure("Green.TLabel", foreground="#3fb950", font=("Segoe UI", 9, "bold"))
        style.configure("Red.TLabel", foreground="#f85149", font=("Segoe UI", 9, "bold"))
        style.configure("Treeview", rowheight=22)

        root = self.root
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=1)

        # Top bar
        top = ttk.Frame(root, padding=(12, 10, 12, 4))
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="OpenCode Go - Token Usage", font=("Segoe UI", 16, "bold")).grid(
            row=0, column=0, sticky="w")
        self.conn_label = ttk.Label(top, textvariable=self.conn, style="Green.TLabel")
        self.conn_label.grid(row=0, column=1, sticky="w", padx=(14, 0))

        controls = ttk.Frame(top)
        controls.grid(row=0, column=2, sticky="e")
        controls.columnconfigure(7, weight=0)

        ttk.Label(controls, text="Provider:").grid(row=0, column=0, padx=(0, 4))
        self.provider_var = tk.StringVar(value=PROVIDER)
        provider_box = ttk.Combobox(controls, textvariable=self.provider_var, state="readonly",
                                    values=[PROVIDER, "All providers"], width=16)
        provider_box.grid(row=0, column=1, padx=(0, 12))
        provider_box.bind("<<ComboboxSelected>>", self.on_setting_change)

        ttk.Label(controls, text="Refresh:").grid(row=0, column=2, padx=(0, 4))
        self.interval_var = tk.StringVar(value="1 s")
        interval_box = ttk.Combobox(controls, textvariable=self.interval_var, state="readonly",
                                    values=["0.5 s", "1 s", "2 s", "5 s"], width=7)
        interval_box.grid(row=0, column=3, padx=(0, 12))
        interval_box.bind("<<ComboboxSelected>>", self.on_setting_change)

        self.active_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(controls, text="Active only", variable=self.active_var,
                        command=self.on_setting_change).grid(row=0, column=4, padx=(0, 12))
        ttk.Button(controls, text="Refresh now", command=self.refresh_now).grid(row=0, column=5, padx=(0, 6))
        ttk.Button(controls, text="Export CSV", command=self.export_csv).grid(row=0, column=6, padx=(0, 6))
        ttk.Button(controls, text="Copy summary", command=self.copy_summary).grid(row=0, column=7)

        # Cards
        cards = ttk.Frame(root, padding=(12, 4))
        cards.grid(row=1, column=0, sticky="ew")
        for col in range(6):
            cards.columnconfigure(col, weight=1)
        self.cards = {}
        for index, (key, label) in enumerate([
            ("input", "Input tokens (today)"),
            ("output", "Output tokens (today)"),
            ("reasoning", "Reasoning tokens (today)"),
            ("cache", "Cache read / write (today)"),
            ("cost", "Est. cost (today)"),
            ("active", "Active sessions"),
        ]):
            frame = ttk.LabelFrame(cards, text=label, padding=8, style="Card.TLabelframe")
            frame.grid(row=0, column=index, sticky="nsew", padx=4, pady=4)
            value = ttk.Label(frame, text="-", style="Big.TLabel")
            value.pack(anchor="w")
            self.cards[key] = value

        # Chart
        chart_frame = ttk.LabelFrame(root, text="Live token rate (tokens / second)", padding=(8, 4))
        chart_frame.grid(row=2, column=0, sticky="ew", padx=12, pady=4)
        self.chart = tk.Canvas(chart_frame, height=140, bg="#0d1117", highlightthickness=0)
        self.chart.pack(fill="x", expand=True)
        self.chart.bind("<Configure>", lambda _event: self.draw_chart())

        # Tabs
        tabs = ttk.Notebook(root)
        tabs.grid(row=3, column=0, sticky="nsew", padx=12, pady=(4, 4))
        root.rowconfigure(3, weight=1)

        session_tab = ttk.Frame(tabs, padding=6)
        model_tab = ttk.Frame(tabs, padding=6)
        tabs.add(session_tab, text="Sessions")
        tabs.add(model_tab, text="By model")
        session_tab.columnconfigure(0, weight=1)
        session_tab.rowconfigure(0, weight=1)
        model_tab.columnconfigure(0, weight=1)
        model_tab.rowconfigure(0, weight=1)

        self.session_tree = self.make_tree(session_tab, [
            ("title", "Session", 260), ("model", "Model", 130), ("provider", "Provider", 100),
            ("input", "In", 85), ("output", "Out", 85), ("reasoning", "Reason", 85),
            ("cache", "Cache R", 85), ("cost", "Cost", 80), ("state", "State", 90),
            ("updated", "Updated", 85),
        ])
        self.model_tree = self.make_tree(model_tab, [
            ("model", "Model", 200), ("provider", "Provider", 120), ("steps", "Steps", 80),
            ("input", "In", 100), ("output", "Out", 100), ("reasoning", "Reason", 100),
            ("cache", "Cache R", 100), ("cost", "Cost", 100),
        ])

        # Status bar
        bar = ttk.Frame(root, padding=(12, 4, 12, 8))
        bar.grid(row=4, column=0, sticky="ew")
        ttk.Label(bar, textvariable=self.status, foreground="#8b949e").pack(side="left")
        ttk.Label(bar, text=self.settings["base_url"], foreground="#6e7681").pack(side="right")

    def make_tree(self, parent, columns):
        frame = ttk.Frame(parent)
        frame.grid(row=0, column=0, sticky="nsew")
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", height=16)
        for key, label, width in columns:
            tree.heading(key, text=label)
            tree.column(key, width=width, anchor="w", stretch=(key == "title"))
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        tree.tag_configure("active", foreground="#58a6ff")
        return tree

    # ---------------- events ----------------
    def on_setting_change(self, *_args):
        self.settings["provider"] = self.provider_var.get()
        self.settings["interval"] = float(self.interval_var.get().split()[0])
        self.settings["active_only"] = bool(self.active_var.get())
        self.refresh_now()

    def refresh_now(self):
        self.status.set("Refreshing...")

    def on_close(self):
        self.stop_event.set()
        self.root.destroy()

    def drain(self):
        try:
            while True:
                self.handle(self.queue.get_nowait())
        except queue.Empty:
            pass
        self.root.after(120, self.drain)

    def handle(self, item):
        if "error" in item:
            self.conn.set("OFFLINE")
            self.conn_label.config(style="Red.TLabel")
            self.status.set("Error: " + str(item["error"])[:180])
            return

        self.latest = item
        self.conn.set("LIVE")
        self.conn_label.config(style="Green.TLabel")

        tokens = item["today_tokens"]
        self.cards["input"].config(text=fmt_count(tokens["input"]))
        self.cards["output"].config(text=fmt_count(tokens["output"]))
        self.cards["reasoning"].config(text=fmt_count(tokens["reasoning"]))
        self.cards["cache"].config(text=f"{fmt_count(tokens['cache']['read'])} / {fmt_count(tokens['cache']['write'])}")
        self.cards["cost"].config(text=fmt_cost(item["today_cost"]))
        self.cards["active"].config(text=str(item["active_count"]))

        now, total = item["time"], item["live_total"]
        if self.prev_total is not None and now > self.prev_time:
            self.current_rate = max(0.0, (total - self.prev_total) / (now - self.prev_time))
        else:
            self.current_rate = 0.0
        self.prev_total, self.prev_time = total, now
        self.history.append(self.current_rate)
        self.draw_chart()

        self.update_session_tree(item)
        self.update_model_tree(item)

        stamp = datetime.fromtimestamp(now).strftime("%H:%M:%S")
        count = item["session_count"]
        suffix = f" | today: {count} sessions" if count is not None else ""
        self.status.set(f"Updated {stamp} | {len(item['sessions'])} sessions in view"
                        f" | {self.current_rate:,.0f} tok/s{suffix}")

    def update_session_tree(self, item):
        for row in self.session_tree.get_children():
            self.session_tree.delete(row)
        rows = item["sessions"]
        if self.settings["active_only"]:
            rows = [s for s in rows if s.get("id") in item["active_ids"]]
        for session in sorted(rows, key=lambda s: (s.get("time") or {}).get("updated", 0), reverse=True):
            tokens = session_tokens(session)
            model = session.get("model") or {}
            title = (session.get("title") or "Untitled").replace("\n", " ")[:44]
            state = "running" if session.get("id") in item["active_ids"] else \
                    (session.get("outcome") or "-")
            updated = (session.get("time") or {}).get("updated")
            updated_text = datetime.fromtimestamp(updated / 1000).strftime("%H:%M:%S") if updated else "-"
            values = (
                title,
                model.get("id", "-"),
                model.get("providerID", "-"),
                fmt_count(tokens["input"]),
                fmt_count(tokens["output"]),
                fmt_count(tokens["reasoning"]),
                fmt_count(tokens["cache"]["read"]),
                fmt_cost(session.get("cost")),
                state,
                updated_text,
            )
            tags = ("active",) if state == "running" else ()
            self.session_tree.insert("", "end", values=values, tags=tags)

    def update_model_tree(self, item):
        for row in self.model_tree.get_children():
            self.model_tree.delete(row)
        for entry in sorted(item["models"], key=lambda m: sum(
                (m.get("tokens") or {}).get(k, 0) for k in ("input", "output", "reasoning")), reverse=True):
            model = entry.get("model") or {}
            tokens = blank_tokens()
            add_tokens(tokens, entry.get("tokens"))
            self.model_tree.insert("", "end", values=(
                model.get("id", "-"),
                model.get("providerID", "-"),
                entry.get("steps", 0),
                fmt_count(tokens["input"]),
                fmt_count(tokens["output"]),
                fmt_count(tokens["reasoning"]),
                fmt_count(tokens["cache"]["read"]),
                fmt_cost(entry.get("cost")),
            ))

    def draw_chart(self):
        canvas = self.chart
        canvas.delete("all")
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 40 or height < 40:
            return
        pad = 30
        values = list(self.history)
        peak = max(values + [1])
        for step in range(1, 4):
            y = height - pad - (height - 2 * pad) * step / 4
            canvas.create_line(pad, y, width - pad, y, fill="#21262d")
            canvas.create_text(pad - 5, y, text=fmt_count(peak * step / 4), anchor="e",
                               fill="#6e7681", font=("Consolas", 8))
        if values:
            slot = (width - 2 * pad) / len(values)
            bar_width = max(2, slot - 2)
            for index, value in enumerate(values):
                x = pad + index * slot
                bar_height = (value / peak) * (height - 2 * pad)
                canvas.create_rectangle(x, height - pad - bar_height, x + bar_width, height - pad,
                                        fill="#58a6ff", outline="")
        canvas.create_text(width - 10, 10, text=f"{self.current_rate:,.0f} tok/s",
                           anchor="ne", fill="#58a6ff", font=("Consolas", 12, "bold"))

    # ---------------- actions ----------------
    def export_csv(self):
        if not self.latest:
            messagebox.showinfo("Export", "No data yet.")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")],
            initialfile="opencode-go-token-usage.csv")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["session_id", "title", "model", "provider", "input", "output",
                                 "reasoning", "cache_read", "cache_write", "cost", "outcome"])
                for session in self.latest["sessions"]:
                    tokens = session_tokens(session)
                    model = session.get("model") or {}
                    writer.writerow([
                        session.get("id", ""), session.get("title", ""),
                        model.get("id", ""), model.get("providerID", ""),
                        tokens["input"], tokens["output"], tokens["reasoning"],
                        tokens["cache"]["read"], tokens["cache"]["write"],
                        session.get("cost", 0), session.get("outcome", ""),
                    ])
            self.status.set("Exported " + path)
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc))

    def copy_summary(self):
        if not self.latest:
            messagebox.showinfo("Copy", "No data yet.")
            return
        t = self.latest["today_tokens"]
        text = (
            f"OpenCode Go token usage ({datetime.now():%Y-%m-%d})\n"
            f"Input: {t['input']:,} | Output: {t['output']:,} | Reasoning: {t['reasoning']:,}\n"
            f"Cache read: {t['cache']['read']:,} | Cache write: {t['cache']['write']:,}\n"
            f"Cost: {fmt_cost(self.latest['today_cost'])} | Active sessions: {self.latest['active_count']}"
        )
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status.set("Summary copied to clipboard")


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
