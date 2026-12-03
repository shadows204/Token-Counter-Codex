# Token Counter for Codex

Token Counter 是一个面向 macOS 上 Codex 桌面端的本地用量插件。它让你从应用里查看每轮对话用了多少 Token，也能把多条会话放到同一张总览里比较。

## 功能

- **用量总览**汇总本机可读取的 Codex 会话。未归档和已归档分别统计，每条会话单独展示。可按用量或最近活动排序，也可按会话名称搜索。
- **会话占比**用分段色条显示每条会话占总用量的比例。颜色与下方卡片对应，可悬停或点选查看准确数值。
- **逐轮侧栏**显示会话累计、当前或最近一轮，以及可展开的历史轮次。明细包含输入、缓存输入、输出和推理 Token。
- **外观与语言**支持七种界面语言、四套主题预设、29 个 RGB 颜色项和独立的卡片磨砂开关。

## 界面展示

下图均使用示例会话和模拟用量。

### 用量总览

![紫红色用量总览，显示会话占比条以及未归档和已归档卡片](docs/images/overview.jpg)

### 逐轮用量

![逐轮用量侧栏，展开历史轮次可查看四种 Token 计数](docs/images/conversation.jpg)

### 自定义外观

![主题颜色编辑器，显示深海蓝预设、磨砂卡片和 RGB 色块](docs/images/appearance.jpg)

## 安装

需要 **macOS、Codex 桌面端、Codex CLI 和 Python 3**。安装前可用 `codex --version` 检查终端能否找到 Codex CLI。

1. 从 [GitHub Releases](https://github.com/shadows204/Token-Counter-Codex/releases/latest) 下载 `Token-Counter-Codex-0.1.14-macOS.zip` 并解压。
2. 在终端进入解压后的 `Token-Counter-Codex` 目录，执行安装命令。

   ```sh
   /usr/bin/python3 install.py
   ```

3. 安装器会注册本地插件来源 `token-counter-local` 并安装 Token Counter。在 Codex 的 **Plugins** 中确认它已启用。如果当前窗口仍显示旧版，结束手头工作后重新打开 Codex。

也可克隆仓库后从源码运行相同的安装命令。如果 CLI 不在 `PATH` 中，可通过 `TOKEN_COUNTER_CODEX` 指定其可执行文件的完整路径。

## 使用

- **打开总览**。在左侧主栏选择带紫粉色柱状图图标的 **Token Counter 总览**。需要固定入口时，在主栏的 **⋯ → Customize sidebar** 中选择 **Pin to sidebar**。也可以从逐轮侧栏顶部切换到总览。
- **查看逐轮用量**。在 Codex 会话的插件内容标签中打开 **Token Counter(Codex)**。客户端提供当前会话 ID 时会自动绑定，也可以从最近会话中选择，或粘贴会话链接。已绑定的侧栏在打开时约每 2.5 秒刷新一次。
- **调整外观**。在 **Plugins → Token Counter(Codex) → Settings → 外观** 中选择预设、开启卡片磨砂，或打开 **自定义颜色**。调整颜色时可实时预览。切换预设会保留已经保存的自定义配色。
- **切换语言**。在同一设置区选择简体中文、繁體中文、English、日本語、Deutsch、Español 或 한국어。已打开的面板可刷新或重新打开以应用更改。

## 数据范围

插件读取本机 Codex 的用量日志和会话索引。索引提供会话标题、归档状态和可用的累计值。插件不发送网络请求，不把会话正文传给面板，也不会修改会话和归档。

- 会话累计值优先取最后一条有效用量快照。总览会在日志不可用时尝试采用索引中保留的累计值，并隐藏没有可用统计的会话。
- 单轮用量以累计快照的差值计算。缓存输入计入输入，推理输出计入输出。两项明细不会再次加到总数里。
- 统计范围限于本机可读取的 Codex 用户会话。普通 ChatGPT 对话、子代理独立日志、以及其他设备上未同步到本机的记录不在统计范围内。这里的 Token 数不能直接换算为订阅额度或账单。

## 自定义与开发

`themes.json` 定义主题预设和颜色字段，`locales.json` 保存界面文案，`panel.html` 实现面板，`server.py` 负责读取数据和提供插件接口。改动后可重新运行 `install.py`，发布新版时应同步更新插件版本。

在源码目录运行以下命令即可启动仅供本机访问的浏览器预览。总览位于 `/overview`，主题编辑器位于 `/theme`。可通过 `--codex-home` 指向独立的示例数据目录。

```sh
/usr/bin/python3 server.py --web
```

运行 `/usr/bin/python3 -B -m unittest -v` 可检查统计、配置保存和本机预览接口。可从 Codex 的 **Plugins** 页面卸载插件。

## 特别鸣谢

@[CriteL](https://github.com/CriteL), 提供创意基础.

## AI 声明与许可证

本插件由 AI（OpenAI Codex）完成。源码按 [MIT 许可证](LICENSE) 发布，允许在保留版权声明和许可证的前提下修改、使用和二次分发。
