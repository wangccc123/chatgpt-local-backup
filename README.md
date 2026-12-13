# ChatGPT Local Backup（ChatGPT 实时无感本地落盘备份）

[![License: MIT](https://img.shields.io/badge/License-MIT-10a37f.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20(Zero%20Deps)-3776ab.svg)](backup_server.py)
[![Tampermonkey](https://img.shields.io/badge/Userscript-Tampermonkey-00485b.svg)](chatgpt_backup.user.js)
[![v6.6.2](https://img.shields.io/badge/Version-6.6.2-success.svg)](UPGRADE.md)

> **ChatGPT 多账号、多工作空间本地存档，支持 Projects、会话原文、分支阅读、版本快照和附件校验。**
> 浏览器脚本读取当前账号有权访问的会话，由本机 Python 服务按 `backups/<账号>/<空间>/` 分目录保存。使用前请核对适用的服务条款和组织数据政策。

**[v6.6.2 安装、旧库升级和验证指南](UPGRADE.md)** · [本机全文与语义搜索](http://127.0.0.1:18765/search) · [只读 MCP 配置](UPGRADE.md#只读-mcp)

*English Summary: A zero-dependency localhost Python receiver + Tampermonkey userscript that silently backs up your ChatGPT conversations (across multiple accounts, Personal/Team/Business Workspaces, and Projects) — including images, generated artwork, attachments, and Code Interpreter sandbox files — directly onto your hard drive in real time, cleanly isolated into `backups/<account>/<workspace>/` folders as Markdown, raw JSON, and ChatGPT-styled offline HTML.*

---

## 为什么做这个项目？

使用 **ChatGPT Team / Business 空间**（或个人高强度使用）时，常面临两个痛点：
1. **官方导出受限且滞后**：Team 空间经常无法自助导出全量历史，且一旦遭遇风控封禁或空间失效，云端对话、长篇 Prompt 与生成的图片/文档会瞬间遗失。
2. **传统浏览器导出插件的局限**：
   - 手动导出脚本需要人工定期点击、在浏览器内存里打包 ZIP，**突然封号时根本来不及导出**；
   - 只导裸 JSON 的脚本虽然快，但**不下载图片和附件**（OpenAI 签名链接过期或封号后即全部失效）；
   - 存在浏览器 `IndexedDB` 里的插件，一旦清理浏览器数据或重装扩展就会丢失。

脚本先提交会话，再排队下载附件。浏览器页面和本机服务都需要运行。离线查阅已保存的内容无需登录 ChatGPT。

---

## 核心特性

- **v6.6.2 项目文件夹**。项目会话保存到 `html/<项目名>/`，普通会话保留在 `html/`。空间首页可按项目筛选或搜索标题。新版服务启动时会从旧库的已知项目归属整理页面，升级时请同时更新服务和用户脚本。
- **v6.6.1 自动保存状态修正**。复核期间显示 `VERIFYING`，附件待补或回填异常显示 `PARTIAL`。各账号、空间、会话和页面内容的复核次数独立。
- **v6.6.0 原始记录和版本管理**。保存网页接口的会话详情 JSON 原文。打开空间目录里的「全部分支」切换阅读。内容发生变化时保留上一版的正文和已有原文。
- **附件核验**。下载端和接收端核对文件大小及 SHA-256。可在脚本菜单复核磁盘文件，查看损坏、丢失、超限等问题。
- **跨空间搜索和只读 MCP**。搜索本地最新整理版正文、标题和项目。内置关联词和词语共现搜索，可选用本机 Ollama 嵌入模型增强语义匹配。

- **多账号 + 多工作空间自动分目录隔离备份（v6.5.1）**
  - **全自动识别账号与空间**：自动识别当前登录账号（邮箱/用户 ID）以及当前所处的**个人空间**或各个 **Team / Business 工作空间**（优先以页面实时发出的 `ChatGPT-Account-Id` 请求头为准，自动拉取真实空间名称）。
  - **同一账号切空间 / 多账号多开互不串库**：无论在同浏览器切换工作空间，还是用多个浏览器配置文件同时登录不同账号，全部共用本机 `18765` 服务，自动按 `backups/<账号>/<空间>/` 独立存储、独立加锁、独立计时。
  - **多账号/多空间总览门户**：根目录 `backups/index.html` 自动汇总所有已备份账号与空间卡片，每个空间内部也自带独立 `index.html`（含「← 全部账号与空间」返回入口）。
  - **旧库平滑迁移 + 历史混存自动无损拆分**：从旧版单目录升级时，打开原账号空间会自动精准认领并平移历史数据；若旧目录中原本混有多个空间的对话，切换到对应空间同步时会自动将属于该空间的对话及对应图片/附件无损拆分归位，无需重新下载。
- **聊完秒存 + 最近 8 条极速雷达 + 微缩科幻 HUD（v6.4.2–v6.5.1）**
  - **回答结束 2～5 秒自动落盘**：仅检测可见停止按钮防误判、接口请求强制穿透缓存（`cache: 'no-store'`），GPT 流式回复结束几秒内自动纯净落盘，并在标题自动生成后二次复核更新。
  - 活跃时约每 25 秒轻量核对最近 8 条会话。页面启动或切换空间时，若距上次全库检查已满 45 分钟，会尝试同步普通会话、归档会话和项目中的会话。
  - **微缩科幻 HUD 悬浮胶囊**：右下角深空磨砂胶囊（鼠标穿透不挡操作），同步与空间切换时自动浮现并显示当前空间名，完成后变翠绿停留约 2.5 秒自动柔和隐藏。
- **图片和文件下载**
  - 自动下载**用户上传的图片/文档（PDF、Excel、Word、HTML 等）**、**GPT / DALL·E / `image_gen` 新旧版生图结果**（含 `image_asset_pointer` 与 `tool` 消息图片附件）以及 **Python 代码解释器沙盒文件（`sandbox:/mnt/data/...`）**。
  - 根据文件头识别图片格式。单个附件最大 25 MiB，超限时记录原因并暂停重试。普通失败可在下次同步时重试，链接过期或无权访问的文件可能无法补齐。
- **纯净正文提取（彻底剥离思考过程与内部标记）**
  - 自动过滤 `thoughts`、`reasoning_recap`、`analysis` 通道以及工具调用前的思考过渡前导语（Preamble）。
  - 优先提取 OpenAI 原生 `model_dil_v2.fallbackMarkdown` 转换交互组件，并对 `<box>` / `<row>` / `<badge>` / `DIL.useState` / `image_group` 等内部标记做代码段隔离清洗（绝不误伤 ` ```代码块``` ` 内容）。
  - 自动将联网搜索的 `content_references` 引用还原为可点击的来源链接。
- **自适应防限速（HTTP 429 保护）与按空间隔离并发锁**
  - 自动携带原生 `oai-device-id` 与 `ChatGPT-Account-Id` 头；采用**「阶段 1 先落盘正文 → 阶段 2 后台排队补齐附件」**两阶段分离架构。
  - 内置按账号/空间隔离的跨标签页互斥锁与持久化冷却状态：遇 `429` 严格遵循 `Retry-After` 自动退避降速，连续成功后平滑恢复速率。
- **开箱即用的双格式离线阅读体验**
  - **离线网页（总览 `index.html` + 空间 `index.html` + `html/`）**：双击即可在浏览器阅读，**右对齐用户气泡 + 左对齐 GPT 回答**，支持 **🌙 深色 / ☀️ 浅色模式**、**代码彩色语法高亮（`highlight.js`）**、**一键复制代码**、**LaTeX 数学公式渲染（`KaTeX`）**、图片点击放大与实时标题检索。
  - **知识库友好（`markdown/` + `json/`）**：自带 YAML Frontmatter 元数据头，图片与附件使用相对路径 `../assets/...`，拖入 **Obsidian / Typora** 即可直接显示。

---

## 架构与备份目录结构

```mermaid
flowchart LR
    A["ChatGPT 网页端\n(多账号 / Personal / Team / Projects)"] -->|"原生会话 API &\n空间实时识别 (Tampermonkey)"| B["油猴脚本 v6.5\n科幻 HUD & 两阶段队列"]
    B -->|"仅本机回环 HTTP\n127.0.0.1:18765 (携带 Scope)"| C["backup_server.py\n(Python 标准库 · 零依赖)"]
    C --> D["本地硬盘备份总库\nbackups/index.html + <账号>/<空间>/"]
```

落盘后的本地备份文件夹按 **账号 → 工作空间** 两级隔离，每个空间内部完全自包含，随时可直接查看或打包：

```text
backups/
├── index.html                        # 🌐 多账号 / 多空间总览门户（按账号分组，点击进入任意空间）
├── alice@gmail.com/                  # 👤 账号 A
│   ├── personal/                     # 🏠 个人空间
│   │   ├── index.html                # 🔍 该空间离线目录页（支持搜索 + 返回总览）
│   │   ├── html/                     # 普通会话直接保存在此目录
│   │   │   ├── 普通对话.html
│   │   │   ├── 小说创作/             # 该项目的全部已备份会话
│   │   │   │   ├── 角色设定.html
│   │   │   │   └── 剧情大纲.html
│   │   │   └── 编程开发/
│   │   │       └── 开发计划.html
│   │   ├── markdown/                 # 📝 带 YAML 头的纯净 Markdown（Obsidian / Typora 友好）
│   │   ├── assets/                   # 已下载的图片和附件
│   │   ├── asset-integrity.json      # 附件指纹和异常记录
│   │   ├── 附件校验报告.md            # 校验或记录失败时生成
│   │   ├── raw/                      # 会话详情响应原文，含各分支
│   │   ├── branches/                 # 离线分支阅读页
│   │   ├── history/                  # 历史快照及阅读页
│   │   └── json/                     # 当前分支整理版，供阅读和搜索
│   └── 研发团队_a1b2c3d4/             # 🏢 Team / Business 工作空间（名称 + 短 ID 防重名）
│       ├── index.html
│       ├── html/
│       ├── markdown/
│       ├── assets/
│       └── json/
└── bob@outlook.com/                  # 👤 账号 B
    └── personal/
        └── ...
```

---

## 快速开始（3 步搞定）

### 环境要求
- **Python 3.9+**，服务和 MCP 均只用标准库。
- Chrome / Edge 等浏览器 + **[Tampermonkey（篡改猴）](https://www.tampermonkey.net/)** 扩展

> **Chrome / Edge 必看提示**：新版浏览器安装篡改猴后，需进入 `chrome://extensions/` 打开右上角 **「开发者模式」**，并点进篡改猴「详情」开启 **「允许运行用户脚本（Allow User Scripts）」**，否则所有油猴脚本均无法运行。

### 第 1 步：解压完整程序包并在程序目录启动接收服务

```bash
python3 backup_server.py
```

看到如下输出即表示本机服务已就绪：
```text
[ChatGPT 本地备份服务 v6.6.2] 已启动 -> http://127.0.0.1:18765
[ChatGPT 本地备份服务 v6.6.2] 备份根目录 -> .../chatgpt-local-backup/backups
```

#### （推荐）macOS 配置开机后台静默自启
如果你使用 Mac 且希望平时无需开着终端窗口、开机自动在后台静默运行：

```bash
chmod +x install_autostart.sh uninstall_autostart.sh
./install_autostart.sh
```

> **macOS 访达快捷入口技巧**：由于 macOS TCC 权限默认限制 `launchd` 后台进程直接写入 `~/Documents`（文稿），推荐保持默认存储路径，再通过软链接放到「文稿」方便日常双击查看：
> ```bash
> ln -s "$(pwd)/backups" "$HOME/Documents/GPT备份"
> ```
> 如需停止并移除开机自启（已备份文件会完好保留）：
> ```bash
> ./uninstall_autostart.sh
> ```

### 第 2 步：一键安装油猴脚本

保持 `backup_server.py` 运行，直接在浏览器地址栏打开：

```text
http://127.0.0.1:18765/chatgpt_backup.user.js
```

篡改猴会自动弹出安装界面，点击 **「安装」**（后续更新脚本同样只需访问该地址点击「更新」）。

### 第 3 步：打开 ChatGPT 开始同步与日常无感备份

1. 打开并登录 `https://chatgpt.com/`（如使用多个工作空间，可随时在页面切换，脚本会自动识别并隔离目录）。
2. 在篡改猴菜单中选择「查看当前账号/空间与全库备份状态」。如出现跨域提示，请核对目标地址和用途。
3. 点击 **「🛡️ 继续备份：只补当前空间缺少的会话」** 或 **「🔄 同步当前空间新增及已更新的会话」**，右下角即会显示实时落盘进度；日常聊天则会在回答结束 2～5 秒后自动落盘，无需手动点击。
4. 随时打开 `backups/index.html` 总览页即可切换查看全部账号与空间，或直接进入单个空间的 `index.html` 离线检索阅读！

---

## 油猴菜单功能说明

| 菜单项 | 作用说明 |
| :--- | :--- |
| **🛡️ 继续备份：只补当前空间缺少的会话** | 极速扫描当前空间列表，**仅拉取该空间硬盘上尚未保存的会话**并补齐待下载附件（若存在历史混存会自动无损拆分），最省接口额度，适合首次全量落盘与断点续传。 |
| **🔄 同步当前空间新增及已更新的会话** | 比对远端 `update_time` 与项目归属，同步当前空间的新会话以及在其他设备上续聊过的旧会话。 |
| **💾 立即保存当前对话到当前空间** | 手动立即将当前打开的对话及附件写入对应空间的本地目录（平时聊天会自动静默触发，无需手动点）。 |
| **🌿 补录当前空间旧备份的原始 JSON 和分支** | 核对本地文件，只补录已备份、云端仍可见、缺少原文或分支页的会话。 |
| **🔎 校验当前空间附件并查看失败清单** | 重新计算附件 SHA-256，生成报告。有可修复记录时，可选择重新获取附件。 |
| **📊 查看当前账号/空间与全库备份状态** | 查看本机服务连通性、当前识别到的账号与空间名、当前空间目录路径与数量，以及本地总库的空间数与总对话数。 |
| **📦 打包下载当前空间备份 (ZIP)** | 仅将当前所在账号/空间的备份目录打包为 `.zip` 下载，方便按空间归档。 |
| **📦 打包下载全部账号与空间总库 (ZIP)** | 将整个 `backups/`（含所有账号、所有空间与总览页）一次性打包为 `.zip` 下载，方便冷备到网盘或移动硬盘。 |

---

## 自定义配置（环境变量）

`backup_server.py` 支持通过环境变量自定义监听端口与存储路径：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CGPT_BACKUP_DIR` | `./backups` | 本地备份写入路径（例如 `export CGPT_BACKUP_DIR="$HOME/ChatGPT_Backups"`） |
| `CGPT_EMBED_MODEL` | 空 | 可选，配置本机 Ollama 嵌入模型，详见 [升级指南](UPGRADE.md)。 |
| `CGPT_BACKUP_PORT` | `18765` | 本机 HTTP 监听端口（修改后需同步修改 `chatgpt_backup.user.js` 顶部的 `SERVER` 常量） |

---

## 隐私与安全设计

- Python 服务只监听 `127.0.0.1`，备份和 ZIP 均为明文。服务没有独立认证，旧接口允许跨域请求。请保护原始数据、链接和本机访问权限。
- 聊天和附件通过浏览器在线获取。原有 HTML 仍从 CDN 加载代码高亮和公式库，断网时部分效果可能缺失。分支页和搜索页无需外部网页资源。MCP 客户端可以把读取的内容发送给其模型服务。
- **Git 隐私保护**：仓库内置 `.gitignore` 已默认排除 `backups/`、`*.zip`、`*.log`，防止误将私人聊天记录提交到代码仓库。

---

## 常见问题（FAQ）

1. **一个账号有多个工作空间，或者有多个 ChatGPT 账号，怎么分开备份？需要重启服务吗？**
   - **完全自动，无需重启本机服务。** 你在网页里切换空间，或在不同浏览器配置文件登录其他账号时，油猴脚本会自动读取当前账号邮箱与实时 `ChatGPT-Account-Id`，把数据分别落盘到 `backups/<账号>/<空间>/` 下，并自动更新根目录 `backups/index.html` 总览页。
2. **从旧版（v6.4.x 及以前）升级后，之前备份在根目录（甚至混了多个空间）的对话怎么迁移和拆分？**
   - **无需手动挪文件，也不会重复下载。** 升级到 `v6.5.1` 后：
     - 打开原账号/空间刷新页面，服务端会自动核对会话 ID，将旧根目录里的历史对话与附件瞬间平移到对应子目录；
     - 如果升级前旧根目录里已经混入了多个空间的对话，只需切到另一个空间刷新并点一次 **「🛡️ 继续备份：只补当前空间缺少的会话」**，服务端会自动把属于该空间的对话和对应图片/附件无损拆分到独立目录中。
3. **聊完一句后多久会自动备份？需要手动点吗？**
   - **不需要手动点。** GPT 回答结束约 **2～5 秒** 内会自动静默落盘，右下角浮现青色 `VAULT // SYNCING` 并在完成后变翠绿 `VAULT // SAVED` 自动隐藏；同时活跃期还有最近 8 条极速雷达（闲置 3 分钟自动休眠 0 请求）兜底捕获改标题、新建对话和跨设备新回复。
4. **为什么之前某条 GPT 生成的图片没有备份进去？**
   - 从脚本菜单校验当前空间附件，按报告检查大小、链接有效性和访问权限。若原始响应中缺少附件信息，程序无法自动补回。
5. **同步历史对话时提示「接口冷却，XX 秒后继续」正常吗？会影响账号安全吗？**
   - HTTP 429 表示请求受到限制，脚本会按提示等待。自动读取会话存在服务条款风险，详见 [OpenAI 使用条款](https://openai.com/zh-Hans-CN/policies/terms-of-use/)。工作空间数据还需遵循组织政策。
6. **账号或 Team 空间万一已经被封了怎么办？**
   - 双击 `backups/index.html` 可查阅成功保存的内容。无法恢复已经失去访问权限且从未备份的内容，也无法将存档重新导入 ChatGPT。
7. **升级渲染样式后如何刷新硬盘里已有的旧网页？**
   - 在浏览器访问 `http://127.0.0.1:18765/rerender?account=<账号>&workspace=<空间ID>`（旧版根目录直接访问 `/rerender`），本机服务会基于硬盘已有的 `json/` 与 `assets/` 瞬间重新生成全部 `html/` 与 `markdown/`，无需重新向 OpenAI 发请求。

---

## 致谢（Acknowledgements）

本项目在解析细节与多空间适配上参考并致敬以下优秀开源项目：
- [pionxzh/chatgpt-exporter](https://github.com/pionxzh/chatgpt-exporter)（`fallbackMarkdown` 提取、思考前导语判定、`sandbox:` 解释器文件下载、二进制图片魔数嗅探及 `content_references` 引用还原思路）
- [AlexJJ009/ChatGPT-Universal-Exporter](https://github.com/AlexJJ009/ChatGPT-Universal-Exporter)（Team Workspace 鉴权头拦截与 `Projects` 项目会话遍历思路）

## License

[MIT License](LICENSE)
