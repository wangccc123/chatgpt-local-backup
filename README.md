# ChatGPT Local Backup（ChatGPT 实时无感本地落盘备份）

[![License: MIT](https://img.shields.io/badge/License-MIT-10a37f.svg)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B%20(Zero%20Deps)-3776ab.svg)](backup_server.py)
[![Tampermonkey](https://img.shields.io/badge/Userscript-Tampermonkey-00485b.svg)](chatgpt_backup.user.js)
[![100% Local](https://img.shields.io/badge/Privacy-100%25%20Localhost-success.svg)](#隐私与安全设计)

> **专为防封号、防工作空间失效设计的 ChatGPT（含 Team / Business / Projects）实时本地落盘备份工具。**
> 零第三方 Python 依赖、100% 本机离线存储（`127.0.0.1`），自动将聊天正文、上传图片、DALL·E 生图与代码解释器生成文件实时写入电脑硬盘，并生成高颜值**仿 ChatGPT 左右对话离线网页**与 **Obsidian 友好型 Markdown**。

*English Summary: A zero-dependency localhost Python receiver + Tampermonkey userscript that silently backs up your ChatGPT (Personal, Team/Business Workspaces, and Projects) conversations, images, attachments, and Code Interpreter sandbox files directly onto your hard drive in real time as clean Markdown, raw JSON, and ChatGPT-styled offline HTML.*

---

## 为什么做这个项目？

使用 **ChatGPT Team / Business 空间**（或个人高强度使用）时，常面临两个痛点：
1. **官方导出受限且滞后**：Team 空间经常无法自助导出全量历史，且一旦遭遇风控封禁或空间失效，云端对话、长篇 Prompt 与生成的图片/文档会瞬间遗失。
2. **传统浏览器导出插件的局限**：
   - 手动导出脚本需要人工定期点击、在浏览器内存里打包 ZIP，**突然封号时根本来不及导出**；
   - 只导裸 JSON 的脚本虽然快，但**不下载图片和附件**（OpenAI 签名链接过期或封号后即全部失效）；
   - 存在浏览器 `IndexedDB` 里的插件，一旦清理浏览器数据或重装扩展就会丢失。

**本项目的解法**：**油猴脚本（前端无感捕获 + 两阶段自适应同步） + 本机微型 Python 服务（直写硬盘真实文件夹）**。只要聊完一句，几秒内硬盘里就已经躺好了离线网页、Markdown 和图片原件。

---

## 核心特性

- **实时无感落盘 + 微缩科幻 HUD 状态胶囊 + 定时增量同步（v6.4.1）**
  - **发消息级精准捕获**：直接挂钩会话发送事件，GPT 流式回复结束 1.2 秒内自动纯净落盘，7 秒后自动二次同步新生成的会话标题。
  - **微缩科幻 HUD 悬浮提示**：右下角深空磨砂胶囊（鼠标穿透不挡操作），同步时自动浮现，落盘/对齐完成后变翠绿停留 2.5 秒自动隐藏。
  - **跨设备定时自动增量同步**：每隔 45 分钟打开网页自动静默扫描**普通会话**、**归档会话（Archived）**及 **Projects（项目文件夹）**，无变更仅微胶囊轻闪，有手机端新会话自动补拉。
- **完整保存图片与各类附件（防链接过期）**
  - 自动下载**用户上传的图片/文档（PDF、Excel、Word、HTML 等）**、**DALL·E / GPT 生成图片**以及 **Python 代码解释器沙盒文件（`sandbox:/mnt/data/...`）**。
  - 内置文件头二进制魔数嗅探（PNG / JPEG / GIF / WebP），自动修正 `application/octet-stream` 扩展名；跨会话与跨刷新哈希去重，同一附件永不重复下载；关闭网页后未下完的附件下次自动续传回填。
- **纯净正文提取（彻底剥离思考过程与内部标记）**
  - 自动过滤 `thoughts`、`reasoning_recap`、`analysis` 通道以及工具调用前的思考过渡前导语（Preamble）。
  - 优先提取 OpenAI 原生 `model_dil_v2.fallbackMarkdown` 转换交互组件，并对 `<box>` / `<row>` / `<badge>` / `DIL.useState` / `image_group` 等内部标记做代码段隔离清洗（绝不误伤 ` ```代码块``` ` 内容）。
  - 自动将联网搜索的 `content_references` 引用还原为可点击的来源链接。
- **自适应防限速（HTTP 429 保护）与跨标签页并发锁**
  - 自动携带原生 `oai-device-id` 头；采用**「阶段 1 先落盘正文 → 阶段 2 后台排队补齐附件」**两阶段分离架构。
  - 内置跨标签页互斥锁与持久化冷却状态：遇 `429` 严格遵循 `Retry-After` 自动退避降速，连续成功后平滑恢复速率。
- **开箱即用的双格式离线阅读体验**
  - **离线网页（`html/` + `index.html` 总目录）**：双击即可在浏览器阅读，**右对齐用户气泡 + 左对齐 GPT 回答**，支持 **🌙 深色 / ☀️ 浅色模式**、**代码彩色语法高亮（`highlight.js`）**、**一键复制代码**、**LaTeX 数学公式渲染（`KaTeX`）**、图片点击放大与实时标题检索。
  - **知识库友好（`markdown/` + `json/`）**：自带 YAML Frontmatter 元数据头，图片与附件使用相对路径 `../assets/...`，拖入 **Obsidian / Typora** 即可直接显示。

---

## 架构与备份目录结构

```mermaid
flowchart LR
    A["ChatGPT 网页端\n(Personal / Team / Projects)"] -->|"原生会话 API &\n实时监听 (Tampermonkey)"| B["油猴脚本 v6.4\n科幻 HUD & 两阶段队列"]
    B -->|"仅本机回环 HTTP\n127.0.0.1:18765"| C["backup_server.py\n(Python 标准库 · 零依赖)"]
    C --> D["本地硬盘备份目录\nindex.html / html / markdown / assets / json"]
```

落盘后的本地备份文件夹结构清晰直观，随时可直接查看或打包：

```text
backups/
├── index.html          # 🔍 离线总目录页（支持标题/项目关键词实时搜索）
├── html/               # 🌐 仿 ChatGPT 左右对话离线网页（含深色模式、代码高亮、公式渲染）
├── markdown/           # 📝 带 YAML 头的纯净 Markdown（可直接接入 Obsidian / Typora）
├── assets/             # 🖼️ 本地化保存的所有上传图片、生成图、PDF、表格与沙盒文件
└── json/               # 🗄️ 结构化会话 JSON（用于二次开发或样式一键重绘）
```

---

## 快速开始（3 步搞定）

### 环境要求
- **Python 3.8+**（macOS / Linux 系统自带，**无需 `pip install` 任何第三方库**）
- Chrome / Edge 等浏览器 + **[Tampermonkey（篡改猴）](https://www.tampermonkey.net/)** 扩展

> **Chrome / Edge 必看提示**：新版浏览器安装篡改猴后，需进入 `chrome://extensions/` 打开右上角 **「开发者模式」**，并点进篡改猴「详情」开启 **「允许运行用户脚本（Allow User Scripts）」**，否则所有油猴脚本均无法运行。

### 第 1 步：克隆项目并启动本机接收服务

```bash
git clone https://github.com/wangccc123/chatgpt-local-backup.git
cd chatgpt-local-backup
python3 backup_server.py
```

看到如下输出即表示本机服务已就绪：
```text
[ChatGPT 本地备份服务] 已启动 -> http://127.0.0.1:18765
[ChatGPT 本地备份服务] 备份目录 -> .../chatgpt-local-backup/backups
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

1. 打开并登录 `https://chatgpt.com/`（如使用 Team 空间，请切换到对应的团队空间）。
2. 点击浏览器右上角 **篡改猴图标**，选择 **「📊 查看本地文件夹备份状态」**（首次连接 `127.0.0.1` 或下载 OpenAI 图床资源时，若篡改猴弹出跨域提示，请点击 **「始终允许」**）。
3. 点击 **「🛡️ 继续备份：只补硬盘缺少的会话」** 或 **「🔄 同步新增及已更新的会话」**，右下角即会显示实时落盘进度。
4. 随时打开备份目录下的 `index.html` 即可离线检索和阅读所有对话！

---

## 油猴菜单功能说明

| 菜单项 | 作用说明 |
| :--- | :--- |
| **🛡️ 继续备份：只补硬盘缺少的会话** | 极速扫描列表，**仅拉取硬盘上尚未保存的会话**并补齐待下载附件，最省接口额度，适合首次全量落盘与断点续传。 |
| **🔄 同步新增及已更新的会话** | 比对远端 `update_time` 与项目归属，同步新会话以及在其他设备上续聊过的旧会话。 |
| **💾 立即保存当前对话到本地文件夹** | 手动立即将当前打开的对话及附件写入本地硬盘（平时聊天会自动静默触发，无需手动点）。 |
| **📊 查看本地文件夹备份状态** | 检查本机服务连通性、备份目录路径、已落盘对话总数与图片/附件总数。 |
| **📦 一键打包下载整个本地文件夹 (ZIP)** | 由本机服务直接将整个备份目录打包为 `.zip` 下载，方便冷备到网盘或移动硬盘。 |

---

## 自定义配置（环境变量）

`backup_server.py` 支持通过环境变量自定义监听端口与存储路径：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `CGPT_BACKUP_DIR` | `./backups` | 本地备份写入路径（例如 `export CGPT_BACKUP_DIR="$HOME/ChatGPT_Backups"`） |
| `CGPT_BACKUP_PORT` | `18765` | 本机 HTTP 监听端口（修改后需同步修改 `chatgpt_backup.user.js` 顶部的 `SERVER` 常量） |

---

## 隐私与安全设计

- **100% 纯本地通信**：Python 服务硬编码仅绑定 `127.0.0.1`（本机回环网卡），局域网与公网均无法访问。
- **零第三方服务器中转**：所有 Token 与会话请求均在你的浏览器标签页与 `chatgpt.com` 之间原生完成，备份数据仅流向本机硬盘。
- **Git 隐私保护**：仓库内置 `.gitignore` 已默认排除 `backups/`、`*.zip`、`*.log`，防止误将私人聊天记录提交到代码仓库。

---

## 常见问题（FAQ）

1. **同步历史对话时提示「接口冷却，XX 秒后继续」正常吗？会影响账号安全吗？**
   - 正常。这是 OpenAI 对「读取历史对话详情」接口常规的每分钟防刷限流（HTTP `429`），并非账号风控封禁。脚本内置自适应速率调节与 `Retry-After` 冷却等待，首次把历史对话同步完后，**日常聊天仅对当前单个会话做增量保存，几乎零接口压力**。
2. **账号或 Team 空间万一已经被封了怎么办？**
   - 你的全部历史对话、网页、Markdown 和图片附件**早已实时躺在电脑硬盘的备份文件夹里**，无需登录 ChatGPT、甚至完全断网，直接双击 `index.html` 就能永久查阅所有内容。
3. **升级渲染样式后如何刷新硬盘里已有的旧网页？**
   - 在浏览器访问一次 `http://127.0.0.1:18765/rerender`，本机服务会基于硬盘已有的 `json/` 与 `assets/` 瞬间重新生成全部 `html/` 与 `markdown/`，无需重新向 OpenAI 发请求。

---

## 致谢（Acknowledgements）

本项目在解析细节与多空间适配上参考并致敬以下优秀开源项目：
- [pionxzh/chatgpt-exporter](https://github.com/pionxzh/chatgpt-exporter)（`fallbackMarkdown` 提取、思考前导语判定、`sandbox:` 解释器文件下载、二进制图片魔数嗅探及 `content_references` 引用还原思路）
- [AlexJJ009/ChatGPT-Universal-Exporter](https://github.com/AlexJJ009/ChatGPT-Universal-Exporter)（Team Workspace 鉴权头拦截与 `Projects` 项目会话遍历思路）

## License

[MIT License](LICENSE)
