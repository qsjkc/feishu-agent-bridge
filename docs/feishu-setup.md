# 接入飞书个人私聊和群内 @

桥接用你授权的飞书账号查询个人私聊和群内点名 @ 你的消息。同事可以继续给你本人发消息。完成收件验证后，可以单独启用以你本人身份发送的权限。

## 在运行监听的电脑上登录

使用将来运行监听的**同一个操作系统用户**打开终端。已安装飞书官方 CLI 的用户可直接运行 `lark-cli --version`。首次安装时，需要本机有 Node.js 和 npm。

```sh
npx @larksuite/cli@latest install
lark-cli --version
```

第一次使用时，运行下面的命令并按终端提示配置飞书应用。已有应用配置时，先用 `lark-cli auth status --json` 确认当前身份，避免切换正在使用的应用。企业管理的应用由管理员在飞书开放平台启用相应**用户身份权限**，按租户要求发布或审批权限变更。[官方 CLI 安装与配置](https://github.com/larksuite/cli/blob/main/README.zh.md#安装与快速开始)

```sh
lark-cli config init
```

## 先授权收件

在本机执行并在浏览器中用目标飞书账号确认。应用可用的权限和账号授予本地凭证的权限都要满足要求。下列命令适用于新建的只读配置。

```sh
lark-cli auth login --scope "search:message im:message.reactions:read im:message:readonly im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user"
lark-cli auth check --scope "search:message im:message.reactions:read im:message:readonly im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user" --json
lark-cli auth status --json
```

| 权限 | 用途 |
| --- | --- |
| `search:message` | 搜索时间窗内的私聊和群内 @。 |
| `im:message.reactions:read` | 已验证的官方 CLI 1.0.100 会在开始搜索时检查此权限，即使桥接已关闭表情补查。 |
| `im:message:readonly` | 读取命中的消息详情。已有 `im:message` 的账号可用该权限覆盖这项读取需求。 |
| `im:message.p2p_msg:get_as_user`、`im:message.group_msg:get_as_user` | 以你的身份读取私聊和相关群聊。 |

`auth check` 全部通过后，在 `auth status` 本地确认 `identities.user.available` 为 `true`。计划任务、后台服务以及手机 Bot 调用的本地命令应使用同一 OS 用户、同一飞书 CLI 配置档案及同一个桥接配置文件。Windows 上以系统服务账户运行、Linux 上改用 `sudo`，都可能切换凭证和状态目录。桥接在首次有效轮询时绑定当前飞书账号。[消息搜索源码](https://github.com/larksuite/cli/blob/v1.0.100/shortcuts/im/im_messages_search.go) · [消息字段说明](https://open.feishu.cn/document/server-docs/im-v1/message/intro)

## 验证个人私聊和群内 @

将下列命令中的 `ABS` 替换为桥接 TOML 配置文件的绝对路径。新安装时运行 `init` 生成模板；已有配置的用户从 `doctor` 开始。默认每 60 秒轮询一次，工作时段为北京时间 10:00 至 21:00。首次绑定以当时为起点。

```sh
feishu-agent-bridge --config "ABS" init
feishu-agent-bridge --config "ABS" doctor
feishu-agent-bridge --config "ABS" watch --once
feishu-agent-bridge --config "ABS" status
```

1. 在有效时段执行上面的命令，检查 `doctor` 返回 `feishu_user_ready: true`，`status` 返回 `enabled: true`、`within_schedule: true`、`account_bound: true`。再运行 `feishu-agent-bridge --config "ABS" watch` 持续监听。只做一次测试时，可在同事发消息后手动再运行 `watch --once`。
2. 首轮绑定完成后，请同事分别给你本人发一条新的测试私聊、在群内用飞书的成员选择器 @ 你。使用不含业务资料的测试文字。
3. 等下一轮轮询。飞书搜索索引有延迟，提醒可能晚于一个周期。在另一终端运行 `feishu-agent-bridge --config "ABS" list` 查看任务，再用 `feishu-agent-bridge --config "ABS" status TASK` 检查其中一条。将 `TASK` 替换为实际任务编号。
4. 用同一群内的普通消息和 @全体 测试过滤，再用自己发出的私聊测试方向。只有来自他人的私聊或明确 @ 你的群消息应形成任务。开启、手动恢复或进入新工作时段后，从当前可提醒时段处理来信。手机通知是否到达，须在收件设备上单独核实。[通知通道配置](notifications.md)

## 需要代发时再开通

只有准备让桥接以本人身份发送时，才在同一应用启用 `im:message.send_as_user` 和 `im:message`，并在本机完成用户授权。下面保留了收件所用的权限。

```sh
lark-cli auth login --scope "search:message im:message.reactions:read im:message:readonly im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user im:message.send_as_user im:message"
lark-cli auth check --scope "im:message.send_as_user im:message" --json
```

用测试任务预览一次回信。去掉 `--confirm` 时只展示收件人和内容。确认 `original` 对应的确是目标会话后，再用第二条命令发出；群内 @ 对应原群聊。在飞书里核对消息及发送身份。[官方 CLI 发送说明](https://github.com/larksuite/cli/blob/main/skills/lark-im/references/lark-im-messages-send.md)

```sh
feishu-agent-bridge --config "ABS" send TASK --to original --text "已收到本次联调消息。"
feishu-agent-bridge --config "ABS" send TASK --to original --text "已收到本次联调消息。" --confirm
```

若返回 `unknown`，先到目标会话核对实际投递结果，避免重复发送。手机端可使用本项目的[Bot 指令模板](bot-instructions.md)继续处理任务。
