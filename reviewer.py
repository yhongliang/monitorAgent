"""Optional report from an OpenAI-compatible chat completions service."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_chat_url(value, section):
    url = urllib.parse.urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError(f"{section}.url 必须是不含凭证、查询参数或片段的 HTTPS 地址")
    if not url.path.endswith("/chat/completions"):
        raise ValueError(f"{section}.url 必须指向 /chat/completions")


def validate_review(config, section="reviewer"):
    if not isinstance(config, dict) or set(config) != {"url", "model", "api_key_env"}:
        raise ValueError(f"{section} 需要 url、model 和 api_key_env")
    if not all(isinstance(value, str) and value.strip() for value in config.values()):
        raise ValueError(f"{section} 的三个配置值必须是非空字符串")
    validate_chat_url(config["url"], section)


def review(config, event):
    key = os.environ.get(config["api_key_env"])
    if not key:
        return "未设置第三方模型密钥，已跳过分析"
    body = {
        "model": config["model"],
        "messages": [
            {"role": "system", "content": "用一句中文解释监测状态和次日检查重点。"
                                          "只依据提供的结构化状态，不猜测项目内容。"},
            {"role": "user", "content": json.dumps(event, ensure_ascii=False)},
        ],
    }
    try:
        request = urllib.request.Request(
            config["url"], data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
            result = json.loads(response.read(256_000))
        message = result["choices"][0]["message"]["content"]
        return "".join(c for c in message if c.isprintable())[:600]
    except urllib.error.HTTPError as error:
        return f"第三方模型分析失败（HTTP {error.code}）"
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return "第三方模型分析失败"
