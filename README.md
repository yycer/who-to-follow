# 值得关注的人 · AI × Trading

一个纯静态的单页目录，用卡片清晰列出值得长期关注的 AI 与交易领域人物：

- AI 研究者与工程师
- AI 访谈与播客
- AI 新功能与实测
- AI 博客与专栏
- 投资 · 裸K与价格行为

每张卡片包含：名字、头像、可用的 X / YouTube / 个人博客·专栏链接（有则显示）、以及一段「为什么值得关注」的说明。

![页面预览](preview.png)

## 在线查看

GitHub Pages：<https://yycer.github.io/who-to-follow/>

远程服务器（jxzh001，Tailscale）：<http://100.67.77.31:8794/>

本地预览：

```bash
cd who-to-follow
python3 -m http.server 8000
# 打开 http://localhost:8000
```

## 远程部署

- 部署目录：`/home/yichen/projects/who-to-follow`
- 运行方式：`systemd --user` 服务 `who-to-follow.service`，Python 静态服务器监听 `0.0.0.0:8794`
- 重新发布（本机执行）：`bash deploy/sync.sh`

## 目录结构

```
.
├── index.html        # 单页 UI（无外部依赖）
├── data.js           # window.WATCHLIST 数据（页面直接读取）
├── people.json       # 同一份数据的纯 JSON 版本
├── avatars/          # 头像（X / YouTube，本地保存）
├── favicon.svg       # 浏览器页签图标（矢量）
├── favicon.ico       # 多尺寸 favicon（16 / 32 / 48 / 64）
├── apple-touch-icon.png
└── README.md
```

## 数据字段

```json
{
  "id": "lilianweng",
  "name": "Lilian Weng",
  "handle": "lilianweng",
  "category": "researcher",
  "role": "OpenAI · Lil'Log",
  "followers": 314409,
  "avatar": "avatars/lilianweng.jpg",
  "twitter": "https://x.com/lilianweng",
  "youtube": "",
  "blog": "https://lilianweng.github.io",
  "description": "OpenAI 研究员、Lil'Log 作者……"
}
```

- `category`：`researcher` / `podcast` / `feature` / `blogger` / `trader`
- `handle`：主账号 handle；没有 X 的条目填写 YouTube handle
- `followers`：粉丝数，按抓取时点记录（2026-12-22），之后可能变化；无 X 的条目用 YouTube 订阅数
- `twitter` / `youtube` / `blog`：没有对应链接时为空字符串，UI 不显示该按钮

## 如何更新

1. 用 X/Twitter 工具更新 `people.json` 中的人物、简介、博客、YouTube 链接；
2. 同步生成 `data.js`：`window.WATCHLIST = { ... };`
3. 新头像放到 `avatars/`，文件名与 `handle` 一致（`.jpg` 或 `.png`，需与数据里的 `avatar` 字段一致）；
4. 提交并推到 `main`，GitHub Pages 会自动更新。

## 说明

- Twitter 头像来自公开的 Twitter 头像地址；如某账号更换头像，重新抓取即可。
- 部分人物没有个人博客或 YouTube，卡片上会省略对应按钮。
- 「投资 · 裸K与价格行为」分类仅整理交易方法论与公开观点，**不构成任何投资建议**。
- 每个条目都尽量指向本人的一手账号/一手博客，而非搬运号。

## 每日自动巡检

每天早上 **7:00（Asia/Shanghai）** 自动运行一次，读取当前 `people.json`，检查最近 24 小时的 YouTube、博客、X / Twitter 更新，并生成排版好的自包含 HTML，上传到 IMA 知识库「合一投研资讯」的「一手信息」文件夹。

```bash
python3 scripts/daily_digest.py --upload-ima
```

- 定时任务和输出要求保存在 DeepSeek Harness 的 scheduled task 中；脚本本身不在运行时依赖对话上下文。
- 目标文件夹 ID 等配置在 [`scripts/digest-config.json`](scripts/digest-config.json)。
- 每次运行保留独立归档（HTML + JSON）：`reports/值得关注的人-24小时更新-YYYY-MM-DD-HHMMSS.html`；`reports/latest.html` 是最近一次报告。
- **名单会自动更新**：只需把新人物加入 `people.json` 的 `people` 数组（填写可用的 `youtube` / `blog` / `twitter` 链接）；下一次巡检会读取最新名单，不需要改脚本或重建计划。
- **数据口径**：YouTube 用频道官方 RSS；博客优先 RSS / Atom，没有订阅源时尝试站点地图及文章发布日期元数据；X 使用公开的 LunarCrush 索引。
- 无法取得可核验时间线的来源会显示为「未确认」，不会当作「没有更新」。同一个作品被多个关注条目指向时只显示一次。
