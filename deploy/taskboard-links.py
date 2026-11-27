"""Print an HTML file containing the private task board access links."""
import hashlib
import hmac
from pathlib import Path


secret = Path("/etc/compute-relay-taskboard/secret").read_text().strip().encode("ascii")
site = "https://folio-protocol.arcol.site/tasks/"


def link(role):
    token = hmac.new(secret, f"{role}:".encode(), hashlib.sha256).hexdigest()
    return f"{site}#token={token}"


print(f"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>交给你了 · 访问链接</title>
<style>
body {{ font: 16px/1.6 system-ui,sans-serif; margin: 4rem auto; width: min(88%,42rem); color: #192b2c; }}
a {{ color: #1b6754; }}
</style>
<h1>交给你了 · 访问链接</h1>
<p><a href="{link('owner')}" target="_blank" rel="noreferrer">打开管理任务板</a>，仅你或受信任的 Agent 使用。</p>
<p><a href="{link('invite')}" target="_blank" rel="noreferrer">打开朋友提交页</a>，复制此链接即可邀请朋友。</p>
</html>""")
