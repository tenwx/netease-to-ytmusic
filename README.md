# netease-to-ytmusic

将网易云音乐「我喜欢的音乐」或任意歌单精准匹配并迁移至 YouTube Music 的 Python CLI 工具，支持**官方音频优先、多维度最佳匹配打分、动态跨语种歌手艺名解析、断点续传与防批量中止写入**。

## 核心特性

- **官方音频优先**：当 `ytmusicapi` 默认搜索因地区/IP 导致 `videoId` 置空时，自动回退解析 `youtubei/v1/search` 原始 JSON，完整评估前 20 条官方音频（`MUSIC_VIDEO_TYPE_ATV`），仅在官方曲库无可靠匹配（< 70 分）时才回退搜索视频。
- **零硬编码跨语种歌手匹配**：按需调用网易云 `/api/v1/artist/{id}` 动态拉取歌手官方英文/外文艺名并本地缓存；可选 `pypinyin` 自动拼音比对；单向跨语种官方音频保护避免亚洲歌手翻唱英文歌被欧美原唱抢占；支持 `--aliases-file` 外部别名配置。
- **多维度打分与版本过滤**：支持 YouTube Music 双语标题分段比对、词级歌手校验、时长偏差与专辑匹配；过滤中/英/日文翻唱、卡拉 OK 与伴奏（含 `カバー`、`歌ってみた`、`Party Tyme` 等）。
- **稳健写入与断点续传**：显式校验 `STATUS_SUCCEEDED`，批量写入失败时自动降级逐首写入防止整批丢失；支持断点续传并导出 `matched_songs.csv` 与 `unmatched_songs.csv`。

## 安装与使用

```bash
pip install -r requirements.txt
ytmusicapi browser
python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --yt-playlist-name "网易云我喜欢的音乐"
```

## License

MIT
