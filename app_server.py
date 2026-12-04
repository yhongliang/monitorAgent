"""Codex App Server JSON-RPC over stdio or a WebSocket on a Unix socket."""

import json
import os
import queue
import subprocess
import threading
import time


class ServerError(Exception):
    pass


class RpcError(ServerError):
    def __init__(self, method, error):
        self.code = error.get("code")
        self.data = error.get("data") or {}
        super().__init__(f"{method}: {error.get('message', 'RPC 请求失败')}")


class ConnectionError(ServerError):
    pass


class AppServer:
    def __init__(self, executable, socket=None, private_env=None, *, experimental_api=False):
        self.command = [executable, "app-server"]
        self.socket = socket
        self.experimental_api = experimental_api
        self.messages = queue.Queue()
        self.request_id = 0
        self.last_completed_turn_id = None
        self.write_lock = threading.Lock()
        self.transport_errors = (OSError, ValueError)
        private_names = {os.path.normcase(name) for name in (
            private_env, "MONITOR_PLANNER_API_KEY", os.environ.get("MONITOR_PLANNER_API_KEY_ENV"),
        ) if name}
        self.env = {key: value for key, value in os.environ.items() if os.path.normcase(key) not in private_names}

    def __enter__(self):
        if self.socket:
            try:
                from websockets.exceptions import WebSocketException
                from websockets.sync.client import unix_connect
            except ImportError as error:
                raise ValueError("共享 socket 模式需要安装 websockets，安装命令见 README") from error
            self.transport_errors += (WebSocketException,)
            try:
                self.websocket = unix_connect(str(self.socket), close_timeout=2, max_size=32 * 1024 * 1024)
            except self.transport_errors as error:
                raise ConnectionError(f"无法连接 App Server socket {self.socket}：{error}") from error
            self.incoming = self.websocket
        else:
            self.process = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                encoding="utf-8", errors="replace", bufsize=1, env=self.env,
            )
            self.incoming = self.process.stdout
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            params = {"clientInfo": {
                "name": "codex_monitor", "title": "Codex Monitor", "version": "0.1.0",
            }}
            if self.experimental_api:
                params["capabilities"] = {"experimentalApi": True}
            self.call("initialize", params)
            self._send({"method": "initialized"})
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        if self.socket:
            self.websocket.close()
            self.reader.join(timeout=1)
            return
        with self.write_lock:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.reader.join(timeout=1)
        self.process.stdout.close()

    def _read(self):
        try:
            for line in self.incoming:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" not in message:
                    if message.get("method") == "turn/completed":
                        params = message.get("params")
                        turn = params.get("turn") if isinstance(params, dict) else None
                        if isinstance(turn, dict):
                            self.last_completed_turn_id = turn.get("id")
                    continue
                if "method" in message:
                    # This unattended client never grants permissions or supplies input.
                    self._send({"id": message["id"], "error": {
                        "code": -32601, "message": "Monitor does not handle interactive requests",
                    }})
                else:
                    self.messages.put(message)
        except (ConnectionError, *self.transport_errors):
            pass
        finally:
            self.messages.put(None)

    def _send(self, message):
        payload = json.dumps(message, ensure_ascii=True)
        try:
            with self.write_lock:
                if self.socket:
                    self.websocket.send(payload)
                else:
                    self.process.stdin.write(payload + "\n")
                    self.process.stdin.flush()
        except self.transport_errors as error:
            raise ConnectionError("Codex App Server 连接已断开") from error

    def call(self, method, params=None):
        self.request_id += 1
        message = {"id": self.request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        deadline = time.monotonic() + 45
        while True:
            try:
                response = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty as error:
                raise ConnectionError(f"{method} 超时") from error
            if response is None:
                raise ConnectionError("Codex App Server 连接已断开")
            if response.get("id") != message["id"]:
                continue
            if "error" in response:
                raise RpcError(method, response["error"])
            return response["result"]
