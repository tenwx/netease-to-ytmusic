# netease-to-ytmusic

将网易云音乐「我喜欢的音乐」或任意歌单精准匹配并迁移至 YouTube Music 的 Python CLI 工具，支持**官方音频优先、多维度最佳匹配打分、动态跨语种歌手艺名解析、断点续传与防批量中止写入**。

## 核心特性

- **官方音频优先（突破海外/云端 IP 解析缺陷）**：当 `ytmusicapi` 默认 `songs` 过滤返回空列表或缺失 `videoId` 时，自动切换解析 `youtubei/v1/search` 原始 JSON（`playlistItemData.videoId` + `flexColumns`），并在降级视频前用无过滤搜索（`filter=None`）补捞官方音频，仅在官方曲库无可靠匹配（< 70 分）时才回退搜索视频。
- **零硬编码跨语种歌手匹配**：
  - 按需调用网易云 `/api/v1/artist/{id}` 动态拉取歌手官方英文/外文艺名（如 `孙燕姿 → Stefanie Sun`、`陈奕迅 → Eason Chan`）并本地缓存。
  - 可选 `pypinyin` 自动进行中文歌手名与同歌手同调长歌名拼音比对（如 `啦啦啦啦 ↔ 拉拉拉拉`、`香草吧噗 ↔ 香草把撲`）。
  - 内置跨语种防串歌手保护与拉丁短词边界校验，避免亚洲歌手翻唱英文歌或短艺名尾缀被无关歌手劫持。
  - 仓库内置通用别名表 `aliases.example.json`，运行脚本时自动探测加载（优先读取你自定义的 `aliases.json`，或通过 `--aliases-file` 指定路径）。
- **多维度打分与版本过滤**：综合歌名（支持 YouTube Music「原题 - 罗马音/英文」双语标题分段比对）、词级歌手重叠度、时长偏差、专辑匹配度；过滤中/英/日文翻唱、卡拉 OK、伴奏与非预期 Live（含 `カバー`、`歌ってみた`、`Party Tyme` 等）。
- **稳健写入与断点续传**：显式校验 `STATUS_SUCCEEDED`，单首重复/不可用时自动降级逐首写入防止整批丢失；全程持久化进度到 `migration_progress.json`，并导出 `matched_songs.csv` 与 `unmatched_songs.csv`。

## 安装依赖

```bash
pip install -r requirements.txt
```

## 前期准备

### 1. 生成 YouTube Music 认证文件 `browser.json`

```bash
ytmusicapi browser
```

在浏览器登录 [YouTube Music](https://music.youtube.com) → 打开开发者工具（F12）→ Network → 筛选 `/browse` → 复制任意一条 POST 200 请求的 **Request Headers**，粘贴到终端并按 `Ctrl+D`（macOS/Linux）或 `Ctrl+Z` 后回车（Windows）。

### 2. 获取网易云歌单 ID 与 `MUSIC_U`

- 打开 [网易云音乐网页版](https://music.163.com) 登录，进入目标歌单，URL 中 `id=` 后的数字即为 `--playlist-id`。
- 若歌单未公开或超过 10 首，在 F12 → Application → Cookies 中复制 `MUSIC_U` 的值。

> ⚠️ 请勿将 `browser.json` 或 `MUSIC_U` 提交到公开仓库（`.gitignore` 已默认忽略）。

## 歌手别名配置（`aliases.example.json`）

仓库已内置包含常见华语 / 日语 / 欧美跨语种歌手映射的 `aliases.example.json`。脚本运行时会按以下优先级自动加载，无需每次手写 `--aliases-file`：

1. 命令行显式传入的 `--aliases-file <路径>`
2. 当前目录或脚本目录下的 `aliases.json`（推荐复制 `aliases.example.json` 为 `aliases.json` 按需增补）
3. 当前目录或脚本目录下的 `aliases.example.json`

## 使用示例

```bash
# 1. 试跑前 20 首查看匹配报告（不写入 YouTube Music，自动加载内置别名表）
python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --dry-run --limit 20

# 2. 正式迁移并新建 YouTube Music 歌单
python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --yt-playlist-name "网易云我喜欢的音乐"

# 3. 追加到已有 YouTube Music 歌单（自动跳过已存在歌曲）
python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --yt-playlist-id PLxxxxxxxxxxxx

# 4. 指定自定义歌手别名 JSON
python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --aliases-file aliases.json
```

## 视频条目一键升级为官方音频（可选）

如果已有歌单中包含部分视频回退（MV / 歌词视频），可使用 `--upgrade-videos` 原位升级为高置信官方音频（自动保持原有歌单顺序）：

```bash
# 先预览可升级曲目
python3 netease_to_ytmusic.py --yt-playlist-id <你的歌单ID> --auth browser.json --upgrade-videos --dry-run

# 确认无误后执行原位替换
python3 netease_to_ytmusic.py --yt-playlist-id <你的歌单ID> --auth browser.json --upgrade-videos
```

## License

MIT
