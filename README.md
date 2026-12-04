# Feishu Agent Bridge

把发给你的飞书私聊和群内 @本人变成带编号的任务。桥接可以在终端、邮箱或支持 HTTPS webhook 的 Bot 中提醒你。你再选择智能体和项目。回信默认以你的飞书身份发送，也可以给指定群配置应用机器人作为发送方。

```text
飞书私聊 / 群内 @我 → 本机轮询 → 任务编号 → 终端 / 邮件 / webhook
机主的处理指令     → run      → 本地智能体 → 最终回答
机主指定收件人     → send     → 飞书回执
```

Python 3.11+，运行时仅使用标准库。通知渠道和执行器独立配置，可以搭配使用。例如，邮件提醒配合 Claude Code，或者自己的 Bot 配合 Codex。飞书收件使用官方 `lark-cli` 的个人身份查询。

## 先试一遍

```sh
git clone https://github.com/qsjkc/feishu-agent-bridge.git
cd feishu-agent-bridge
python -m venv .venv
```

激活环境：Windows PowerShell 运行 `.\.venv\Scripts\Activate.ps1`；macOS / Linux 运行 `source .venv/bin/activate`。随后运行：

```sh
python -m pip install .
feishu-agent-bridge demo
```

`demo` 在临时目录模拟飞书来信，启动真实的本地 Python 示例智能体，展示回复预览与模拟回执。无需飞书账号、模型订阅或 API Key，也不会发出邮件和飞书消息。也可用 `python -m feishu_agent_bridge` 代替命令名。

## 接入自己的账号

1. 安装官方 `lark-cli`，为**本人身份**完成授权。用将来运行监听的同一操作系统用户和 CLI 配置完成这一步。[飞书接入与权限](docs/feishu-setup.md)
2. 运行 `feishu-agent-bridge init` 生成 `bridge.toml`。选择 `default_agent`，安装对应本地 CLI 并登录。终端通知默认开启，其他渠道按需添加。[配置样例](src/feishu_agent_bridge/default.toml)
3. 在配置文件所在目录启动监听：

```sh
feishu-agent-bridge doctor
feishu-agent-bridge watch
```

在有效时段内，第一次轮询绑定账号并从当前时间开始。让同事发一条新的私聊或在群内直接 @你，然后打开第二个终端运行 `feishu-agent-bridge list`。看到任务编号后就可以处理：

```sh
feishu-agent-bridge run F_YOUR_TASK --agent claude --instruction "起草一句简短回复"
feishu-agent-bridge status F_YOUR_TASK
feishu-agent-bridge send F_YOUR_TASK --to original --result YOUR_OPERATION_ID
```

将 `F_YOUR_TASK` 替换成收到的完整 `F-…` 编号。`run` 返回操作 `id` 和模型最终回答。最后一条命令只预览；确认要发送这份回答时，在同一条命令末尾加 `--confirm`。`original` 是来信所属会话，也可明确给出飞书用户 `ou_…` 或群 `oc_…`。需要处理代码时给 `run` 加 `--project` 和本机项目路径。多套配置并行使用时，在子命令之前传 `--config`。

要让指定群由机器人发消息，在 `[feishu.bot_chats]` 中填写群 ID 和应用 ID。预览的 `identity` 显示发送身份，机器人预览还会显示 `bot_app_id`。同事仍然私聊你、在群里 @你，收件设置沿用原配置。[指定群的机器人发信配置](docs/feishu-setup.md#指定群使用机器人发信)

## 自定义智能体和通知

| 配置类型 | 选项 |
| --- | --- |
| 本地 CLI 执行器 | Codex CLI、Claude Code、Gemini CLI、Cursor Agent CLI、Grok Build CLI、Antigravity CLI |
| 自定义执行器 | 用 `custom` 调用你自己的可执行文件，可用 stdin 或独立 argv 参数传入请求，读取纯文本或 JSON 指定字段 |
| 通知 | 控制台、带可选 Bearer 认证的 HTTPS webhook、SMTP 邮件（SSL 或 STARTTLS）；支持同时启用多个渠道 |
| 手机指令 | 将本机 CLI 接入你自己已验证机主身份的 Bot 工具，或在支持本机命令的助手里使用指令模板 |

下面定义了名为 `myagent` 的执行器。其他地方只需引用这个别名：

```toml
[agents.myagent]
kind = "custom"
executable = "my-assistant"
args = ["reply", "--json"]
input = "stdin"
output = "json"
result_path = "answer.text"
timeout_seconds = 120
```

使用 `feishu-agent-bridge run F_YOUR_TASK --agent myagent --instruction "你好"` 即可调用它。内置预设也能更换可执行文件和默认模型；实际可用模型由本地 CLI、登录账号及订阅决定。[智能体配置](docs/agents.md) · [通知渠道配置](docs/notifications.md) · [可复制的手机 Bot 指令模板](docs/bot-instructions.md)

Webhook 会将事件推给你配置的服务。手机里的回复要回到电脑，需要该 Bot 自身有**已授权的本机命令工具**，或由你在受控环境中接入同一 CLI。本项目提供接收后的本机操作入口和模板；没有监听公网端口。收到飞书正文只会产生提醒。

## 开关与轮询时间

```sh
feishu-agent-bridge off
feishu-agent-bridge on
feishu-agent-bridge status
feishu-agent-bridge control
```

`control` 打开本机图形开关，需要 Python 的 Tk 组件；无桌面环境可直接用 `on/off`。开关跨重启保留。默认每天北京时间 **10:00 开始、21:00 停止**，每 60 秒检查一次。恢复时跳过暂停或夜间的来信。轮询在当前有效时段内做五分钟重叠查询，并按消息 ID 去重。在电脑长时间休眠或服务端索引延迟超过这个范围时，提醒可能延迟或遗漏。时区、时段和间隔可在 `bridge.toml` 修改，修改后重启 `watch`。全天轮询可设 `00:00` 到 `24:00`。

## 部署与核查

- 监听是前台进程，可交给 Windows 任务计划程序、systemd 用户服务或 launchd。使用同一登录用户，传入配置文件绝对路径，并保持电脑联网。每个飞书用户配独立 `state_dir`。
- 默认状态保存在配置文件旁的 `.bridge-state/`，包含飞书短摘要、模型最终答复和投递记录。用 `status F-…` 查看各渠道记录。通知所用的密钥设置在本机环境变量中，示例只存变量名。
- 需要给网页或手机接入时，由入口验证操作者并限定项目、收件人和动作。本地智能体以启动用户的权限运行。对外发信要求明确的收件人和正文，桥接可以引用同一任务已成功的完整模型答复。
- 相同任务和参数会返回已有操作记录。模型操作需要明确重跑时才加 `--new-attempt`。中断的运行可能停在 `started`。发信回执不确定时记录 `unknown` 并停止自动重发，应先检查目标会话。
- 自动化测试：`python -m unittest discover -s tests -v`。测试用本地子进程和模拟服务覆盖协议、时间边界、重复请求、错误与回执。正式接入时，还需在自己的飞书租户、模型账号、邮箱和手机上验证实际送达。
- Windows 和 Linux 均已跑通上述 35 项测试和离线演示。另在 Windows 临时目录用真实账号验证了 Antigravity CLI 和 Grok Build 中文社区版的问候与最终答复提取。Codex、Claude Code、Gemini CLI 和 Cursor Agent 的验证使用本地模拟子进程。
- 若要在自己的 GitHub 仓库持续运行测试，可将 [GitHub Actions 模板](examples/github-actions.yml) 放到 `.github/workflows/test.yml`。模板覆盖 Windows、Ubuntu 和两个 Python 版本。

本项目为独立社区工具，以 [MIT 许可证](LICENSE) 发布。
