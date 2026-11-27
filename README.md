# 知喻工具箱

AstrBot 插件：状态卡、发送前清洗、发言节流、群聊总闸和 WebUI 控制台。

## 功能

- **状态卡**：管理员发「查状态」等，直接出运行状态和今日 token 用量；图片渲染失败时自动退回文字卡。
- **发言清洗**：删占位、括号动作、复述和重复句，限长后再发送。
- **发送节流**：群聊每分钟上限 + 单群随机间隔；被 @ 的回复和私聊不计数。
- **群聊总闸**：一键关闭/开启群聊；群聊里的管理口令必须真实 @ 机器人。
- **控制台**：在 AstrBot 面板里查看状态、修改配置、开关群聊。

## 使用

- 常用口令：`查状态`、`群聊上限4`、`聊天间隔10-20`、`关闭聊天间隔`、`关闭群聊`、`开启群聊`。
- 仅管理员可用；非管理员发管理口令会被忽略。
- 群聊里发管理口令必须真实 @ 机器人。

## 安装

- AstrBot 面板 → 插件管理 → 从 GitHub 安装：
  `https://github.com/ningmengcha7055/astrbot_plugin_zhiyu_toolbox`
- 或下载 ZIP 解压到 `data/plugins/` 后重启。
- 支持平台：aiocqhttp；AstrBot 版本：`>=4.27.0`。
- 依赖：Pillow、psutil，已写在 `requirements.txt`。

## 配置

在 AstrBot 插件设置或控制台修改，保存后立即生效。常用项：`admin_ids`、`allow_group`、`clean_enabled`、`send_rate_enabled`、`group_gap_enabled`、`gate3_provider_id`。

## 版本

- 1.11.10：当前版本。状态卡、发言清洗、发送节流、群聊总闸和 WebUI 控制台可用。

## 许可证

MIT，见 `LICENSE`。
