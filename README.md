# PureMedia · 全平台多媒体无水印提取工具

> **在线体验（公网多用户模式）**：[https://puremedia.onrender.com/](https://puremedia.onrender.com/)  
> （托管于 Render 免费版，若长时间无人访问首次打开需等待约 30～50 秒冷启动；所有设置与可选 Cookie 仅保存在访客本地浏览器中。）

输入 **YouTube、X (Twitter)、TikTok、抖音、小红书** 的视频、图片、GIF 链接或 App 分享文案，自动识别平台，提取原始无水印视频、原图、真 `.gif` 动图、实况图与背景原声。支持在线预览、多画质选择、实时进度条（解析 & FFmpeg 合并 / GIF 转换）、日期+随机字符统一命名以及一键打包 ZIP 下载。

## 特性亮点

- **默认纯本地直连**：默认关闭所有第三方解析 API，仅直连目标平台官方接口与本机 `yt-dlp` / `ffmpeg`；可在设置中按需手动开启第三方回退（且不发送本地 Cookie）。
- **本地 / 公网双模式**：
  - `PUREMEDIA_MODE=local`（默认）：适合个人电脑自用，支持一键读取本机 Chrome / Safari / Edge / Firefox / Brave Cookie（仅按 5 平台域名白名单过滤，权限 `0600` 存本地）。
  - `PUREMEDIA_MODE=public`（公网多用户）：访客的开关与可选 Cookie **仅保存在各自浏览器的 `localStorage`**，请求时按次透传，**服务端绝不落盘、绝不跨用户共享**，自动禁用服务端本机浏览器读取并开启每 IP 限流与并发上限。
- **实时进度条与可取消任务**：YouTube 解析步骤进度条、高清音视频下载/FFmpeg 合成速度与剩余时间进度条、X 真 GIF 调色板转换进度条，均支持随时取消。
- **统一安全文件名**：所有下载文件与 ZIP 包均自动采用固定长度的 **`YYYYMMDD_8位随机字符.扩展名`**（如 `20261226_a7k2m9p4.mp4`），不再把冗长文案当作文件名。

## 支持平台与提取策略

| 平台 | 支持内容 | 无水印 / 原画保留策略 |
| --- | --- | --- |
| **YouTube** | 视频（最高 4K / 8K）、Shorts、纯音频、高清封面 | `yt-dlp` 全格式解析 + FFmpeg 自动无损合成 DASH 高清音视频，支持 M4A 原声与 MP3 320k |
| **X (Twitter)** | 多图推文、视频、GIF 动图、引用推文 | 默认直连官方 GraphQL / Syndication + `yt-dlp`（可选开启 FxTwitter / VxTwitter 第三方回退）；图片升级至 `name=orig` 原图；自动区分视频与 GIF，GIF 默认支持 FFmpeg 高清调色板真 `.gif` + 480p 轻量 `.gif` + 原画 `.mp4`，短视频（≤20s）亦支持一键转 `.gif` |
| **TikTok** | 视频、图集（Photo Carousel）、背景原声 | 默认 `yt-dlp` 过滤 watermark 流 + 页面 Rehydration 直连解析（可选开启 TikWM 无水印 HD 第三方回退） |
| **抖音 (Douyin)** | 短链/分享文案、视频、图文、实况图、原声 | 移动分享页 `_ROUTER_DATA` 解析 + `playwm → play` 去水印原画流 + 优选无 `-water` 原图与 M4A 背景原声 + `yt-dlp` 备选 |
| **小红书 (Xiaohongshu)** | 分享文案、`xhslink.com`、视频笔记、图文笔记、实况图 | 保留 `xsec_token` + `__INITIAL_STATE__` 解析；视频优先提取 `originVideoKey` 原始无水印母片，图片自动优选无水印原图 CDN |

## 快速启动

### 方式一：macOS / Linux 一键启动（个人本地模式）

前置依赖：**Python 3.11+**，建议安装 **FFmpeg**（用于 YouTube 1080p/4K 合成与 X 真 GIF 导出）：

```bash
# macOS 安装 FFmpeg（可选但推荐）
brew install ffmpeg

# 启动（自动创建 .venv 并安装依赖，兼容 uv 或 pip）
chmod +x start.sh
./start.sh
```

启动后访问：`http://127.0.0.1:8765`（修改端口：`PORT=9000 ./start.sh`）

### 方式二：Windows 一键启动

双击运行或在终端执行（需提前安装 Python 3.11+，可选安装 FFmpeg 并加入 PATH）：

```bat
start.bat
```

### 方式三：Docker / 云平台公网部署（推荐用于多用户上线）

镜像已内置 Python 3.11 + FFmpeg，并默认开启 **`PUREMEDIA_MODE=public`**（多用户隔离模式）：

```bash
docker compose up -d --build
```

启动后访问 `http://<服务器IP>:8765`（公网建议前置 Nginx / Caddy 配置 HTTPS）。

也可以直接导入到支持 Dockerfile 的云平台：
- **Render（Free 套餐，推荐一键上线）**：已内置 [`render.yaml`](render.yaml)，点击下方按钮即可直接以 `PUREMEDIA_MODE=public` 免费部署：

  [![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/wantlvm-lab/puremedia)

- **Hugging Face Spaces（Docker SDK 免费版）**：创建 Docker Space 并设置 `app_port: 8765` 即可免费运行（2 vCPU / 16GB RAM）。

## 环境变量配置

可参考 [`.env.example`](.env.example)：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `PUREMEDIA_MODE` | `local` | `local`：个人本地模式；`public`：公网多用户模式（访客设置仅存访客浏览器 `localStorage`，禁用服务端落盘与本机浏览器 Cookie 读取） |
| `HOST` | `127.0.0.1`（`public` 下为 `0.0.0.0`） | 服务监听地址 |
| `PORT` | `8765` | 服务监听端口 |
| `PUREMEDIA_CORS_ORIGINS` | `*` | 允许跨域来源，逗号分隔（公网建议配置实际前端域名） |
| `PUREMEDIA_MAX_CONCURRENT_JOBS` | `local=8` / `public=4` | 服务器最大并发 FFmpeg 合并 / GIF 转换任务数 |
| `PUREMEDIA_RATE_LIMIT_PER_MIN` | `local=0` / `public=30` | 单 IP 每分钟接口限流次数（`0` 表示不限制） |

## 命令行（CLI）模式

除了 Web 界面，也可以直接在终端使用：

```bash
# 提取并下载默认最高原画无水印资源到 ./downloads
.venv/bin/python cli.py "https://x.com/..."

# 仅输出 JSON 解析结果
.venv/bin/python cli.py "https://www.youtube.com/watch?v=..." --info-only

# 配合本机浏览器 Cookie 使用
.venv/bin/python cli.py "6.12 复制打开抖音... https://v.douyin.com/xxx/" --browser-cookies chrome

# 按需临时开启第三方公开解析 API 回退（默认关闭，仅用于 X / TikTok 本地解析受限时）
.venv/bin/python cli.py "https://x.com/..." --allow-third-party
```

## 运行测试

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v
```

## 免责声明

本项目仅供个人学习、技术研究与合法内容备份使用，请遵守各平台服务条款与当地法律法规，尊重原作者版权，切勿用于侵犯知识产权或任何非法用途。

## License

[MIT](LICENSE)
