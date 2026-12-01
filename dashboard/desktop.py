"""Windows Codex Desktop IPC. Use the owning client for the selected conversation.

Based on protocol behavior documented by Codex Auto Resume. See THIRD_PARTY_NOTICES.md.
"""

import json
import os
import struct
import time
import uuid


ENDPOINT = r"\\.\pipe\codex-ipc"
FRAME_LIMIT = 32 * 1024 * 1024


class DesktopError(Exception):
    pass


class DesktopUnavailable(DesktopError):
    pass


class WindowsPipe:
    def __init__(self, timeout):
        if os.name != "nt":
            raise DesktopUnavailable("当前桌面守护连接支持 Windows 原生 Codex")
        import _winapi as api
        self.api = api
        self.timeout = timeout
        try:
            api.WaitNamedPipe(ENDPOINT, int(timeout * 1000))
            self.handle = api.CreateFile(ENDPOINT, api.GENERIC_READ | api.GENERIC_WRITE, 0, api.NULL,
                                         api.OPEN_EXISTING, api.FILE_FLAG_OVERLAPPED, api.NULL)
        except OSError as error:
            raise DesktopUnavailable("无法连接本机 Codex 桌面端") from error

    def complete(self, operation, error, timeout):
        api = self.api
        if error == api.ERROR_IO_PENDING:
            result = api.WaitForMultipleObjects([operation.event], False, max(1, int(timeout * 1000)))
            if result != getattr(api, "WAIT_OBJECT_0", 0):
                operation.cancel()
                raise DesktopUnavailable("Codex 桌面端连接超时")
        count, error = operation.GetOverlappedResult(True)
        if error not in (0, getattr(api, "ERROR_MORE_DATA", 234)) or count <= 0:
            raise DesktopUnavailable("Codex 桌面端连接已断开")
        return count

    def send(self, data):
        remaining = memoryview(data)
        deadline = time.monotonic() + self.timeout
        while remaining:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise DesktopUnavailable("Codex 桌面端写入超时")
            op, err = self.api.WriteFile(self.handle, remaining, overlapped=True)
            remaining = remaining[self.complete(op, err, timeout):]

    def read(self, count, deadline):
        result = bytearray()
        while len(result) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DesktopUnavailable("Codex 桌面端响应超时")
            op, err = self.api.ReadFile(self.handle, min(65536, count - len(result)), overlapped=True)
            length = self.complete(op, err, remaining)
            result.extend(op.getbuffer()[:length])
        return result

    def pending(self):
        return self.api.PeekNamedPipe(self.handle, 0)[0] > 0

    def close(self):
        self.api.CloseHandle(self.handle)


class Desktop:
    def __init__(self, timeout=4, transport=WindowsPipe):
        self.timeout = timeout
        self.transport = transport
        self.client = "initializing-client"
        self.owner = None
        self.thread_id = None
        self.state = None
        self.revision = 0

    def __enter__(self):
        self.pipe = self.transport(self.timeout)
        try:
            reply = self.request("initialize", {"clientType": "monitor-agent"}, 0)
            self.client = reply.get("result", {}).get("clientId")
            if not isinstance(self.client, str) or not self.client:
                raise DesktopError("桌面连接未返回有效身份")
        except Exception:
            self.pipe.close()
            raise
        return self

    def __exit__(self, *_):
        self.pipe.close()

    def send(self, message):
        data = json.dumps(message, ensure_ascii=False).encode("utf-8")
        if len(data) > FRAME_LIMIT:
            raise DesktopError("桌面消息超过大小限制")
        self.pipe.send(struct.pack("<I", len(data)) + data)

    def read(self, deadline):
        length, = struct.unpack("<I", self.pipe.read(4, deadline))
        if not 0 < length <= FRAME_LIMIT:
            raise DesktopError("桌面消息长度异常")
        message = json.loads(self.pipe.read(length, deadline))
        if not isinstance(message, dict):
            raise DesktopError("桌面消息格式异常")
        if message.get("type") == "client-discovery-request" and isinstance(message.get("requestId"), str):
            self.send({"type": "client-discovery-response", "requestId": message["requestId"],
                       "response": {"canHandle": False}})
        if message.get("type") == "broadcast" and message.get("method") == "thread-stream-state-changed":
            params = message.get("params") or {}
            if (params.get("conversationId") == self.thread_id and params.get("hostId") == "local"
                    and message.get("sourceClientId") == self.owner):
                if message.get("version") != 11:
                    raise DesktopError("桌面实时会话协议版本不兼容")
                change = params.get("change") or {}
                self.revision += 1
                self.state = change.get("conversationState") if change.get("type") == "snapshot" else None
        return message

    def request(self, method, params, version, target=None, send=None):
        request_id = str(uuid.uuid4())
        packet = {"type": "request", "requestId": request_id, "sourceClientId": self.client, "method": method,
                  "params": params, "version": version, "timeoutMs": int(self.timeout * 1000)}
        if target:
            packet["targetClientId"] = target
        (send or self.send)(packet)
        deadline = time.monotonic() + self.timeout
        while True:
            reply = self.read(deadline)
            if reply.get("type") != "response" or reply.get("requestId") != request_id:
                continue
            if reply.get("error") == "no-client-found":
                raise DesktopUnavailable("请在 Codex 桌面端打开该会话，让监控读取实时状态")
            if reply.get("resultType") != "success" or reply.get("method") != method:
                raise DesktopError("桌面端拒绝请求或协议不兼容")
            return reply

    def snapshot(self, thread_id):
        self.thread_id = thread_id
        owner = self.request("thread-owner-discovery", {"hostId": "local", "conversationId": thread_id}, 1)
        self.owner = owner.get("handledByClientId")
        if not isinstance(self.owner, str) or not self.owner:
            raise DesktopUnavailable("无法确认原会话的桌面客户端")
        self.state = None
        for following in (False, True):
            self.send({"type": "broadcast", "sourceClientId": self.client, "targetClientIds": [self.owner],
                       "method": "thread-stream-following-changed", "version": 1,
                       "params": {"hostId": "local", "conversationId": thread_id, "following": following}})
        deadline = time.monotonic() + self.timeout
        while self.state is None:
            self.read(deadline)
        if not isinstance(self.state, dict) or self.state.get("id") != thread_id:
            raise DesktopError("桌面返回的会话与已选择的会话不一致")
        return {"ephemeral": False, **self.state}

    def drain(self):
        deadline = time.monotonic() + self.timeout
        for _ in range(128):
            if not self.pipe.pending():
                return
            self.read(deadline)
        raise DesktopUnavailable("桌面会话状态仍在变化")

    def resume(self, thread_id, note, message_id, send):
        args = {"threadId": thread_id, "clientUserMessageId": message_id,
                "input": [{"type": "text", "text": note, "text_elements": []}]}
        reply = self.request("thread-follower-start-turn", {"conversationId": thread_id, "turnStart": {"request": args}},
                             2, self.owner, send=send)
        turn = reply.get("result", {}).get("result", {}).get("turn", {})
        turn_id = turn.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise DesktopError("续跑没有返回可确认的回合 ID")
        return turn_id
