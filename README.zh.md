<p align="center"><a href="https://reverseapi.dev"><img src="https://raw.githubusercontent.com/kalil0321/reverse-api-engineer/main/assets/reverse-api-banner.png" width="100%" alt="Turn websites into APIs"></a></p>

<p align="center"><a href="https://github.com/kalil0321/reverse-api-engineer/blob/main/README.md">English</a> · 简体中文 · <a href="https://github.com/kalil0321/reverse-api-engineer/blob/main/README.tr.md">Türkçe</a> · <a href="https://github.com/kalil0321/reverse-api-engineer/blob/main/README.ja.md">日本語</a></p>

<p align="center">网站没有公开 API？说出你想要的数据，自己浏览网站，或者让 agent 代劳。<br>rae 会分析网页背后的请求，用你选的编程语言编写 client，并确认它能正常工作。</p>

```bash
uv tool install reverse-api-engineer
reverse-api-engineer
```

<p align="center">rae 在你自己的电脑上运行，用的是你平时就在用的 agent：Claude Code、Codex、Cursor、OpenCode、Copilot 等。</p>

<p align="center"><b><a href="https://reverseapi.dev/docs/zh/quick-start/">快速上手</a></b> · <a href="https://reverseapi.dev/docs/zh/">文档</a> · <a href="https://github.com/kalil0321/reverse-api-engineer/blob/main/CHANGELOG.md">更新日志</a> · <a href="https://github.com/kalil0321/reverse-api-engineer/blob/main/CONTRIBUTING.md">参与贡献</a> · <a href="https://github.com/kalil0321/reverse-api-engineer/blob/main/LICENSE">MIT 许可证</a></p>

<p align="center">你会使用托管版 rae 吗？ <a href="https://reverseapi.dev/cloud/">告诉我们你的需求</a></p>

rae 默认会[隐藏识别到的凭据](https://reverseapi.dev/docs/zh/configuration/agent/#隐藏凭据)，不让模型看到。
使用 [`purge`](https://reverseapi.dev/docs/zh/configuration/output/) 删除保存的录制文件和对话。

<br>

<p align="center"><img src="https://raw.githubusercontent.com/kalil0321/reverse-api-engineer/main/assets/rae-agent-steam.gif" width="85%" alt="rae 为 Steam 排行榜页面生成 API client"></p>
