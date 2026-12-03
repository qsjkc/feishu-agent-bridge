# 通知通道

每个通道独立接收飞书来信提醒和任务结果。控制台和邮件只显示事件种类与任务编号。控制台通知写入标准错误流（stderr），脚本可从标准输出流（stdout）直接读取 `run` 返回的 JSON。Webhook 可以接收发送人、群名、来信摘要或任务结果。

| 通道 | 配置 |
| --- | --- |
| 控制台 | 设置 `kind` 为 `console`。 |
| Webhook | 设置 `kind` 为 `webhook`。`url_env` 指定保存 HTTPS 地址的环境变量名，`bearer_env` 可选，用于指定保存 Bearer 凭据的环境变量名。 |
| SMTP | 设置 `kind` 为 `smtp`，并填写 `host`、`sender`、`recipient` 和 `password_env`。`username` 默认使用发件邮箱。`tls` 支持 `ssl` 或 `starttls`，默认使用 `ssl`，对应的默认端口分别是 465 和 587。`port` 可以显式指定。 |

## Grok Bot Routine

在 Grok Bot 中创建由 Webhook 触发的例程。从该例程的 Webhook 面板复制 POST 地址和密钥，分别填入运行桥接的进程环境。例如，下面的通道会从 `BRIDGE_WEBHOOK_URL` 与 `BRIDGE_WEBHOOK_BEARER` 读取它们。密钥变量支持纯密钥或面板复制的完整 Bearer 请求头。通用 HTTPS 接收端可以使用相同配置，无认证时省略 `bearer_env`。[Grok Bot 官方触发器文档](https://docs.grok.com/grok-bot/routine-triggers#webhooks)

```json
{"kind":"webhook","url_env":"BRIDGE_WEBHOOK_URL","bearer_env":"BRIDGE_WEBHOOK_BEARER"}
```

请求使用 JSON，保留 `event_type`、`event_id`、`task_id` 和 `kind`。来信可包含 `sender_name`、`chat_name` 和 `preview`，结果可包含 `state`、`summary` 和 `operation_id`。接收端可以按请求头 `Idempotency-Key` 或正文中的 `event_id` 去重。同一个事件多次投递时，这两个值保持一致。HTTP 2xx 表示接收端已接受请求，手机送达和例程完成需分别核实。

## SMTP

以下示例中的邮箱和服务器均为占位符。使用邮箱服务商的 SMTP 凭据设置 `BRIDGE_SMTP_PASSWORD`。地址与端口应与所选 TLS 模式匹配，程序会校验服务器证书，并在加密连接建立后认证。

```json
{
  "kind": "smtp",
  "host": "smtp.example.org",
  "port": 587,
  "tls": "starttls",
  "sender": "agent@example.org",
  "recipient": "owner@example.org",
  "password_env": "BRIDGE_SMTP_PASSWORD"
}
```

SMTP 接受邮件后会返回最终确认。若在提交正文期间连接中断，交付状态不明，此时应先核对收件箱或邮件服务商的投递记录。Webhook 在发送后超时也属于交付状态不明。桥接调用方应暂停该事件在对应通道的自动重发，以免发出重复提醒。Webhook 的 HTTP 408、425、429 和 5xx，以及 SMTP 明确返回的 4xx，可按退避策略重试。
