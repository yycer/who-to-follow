# 值得关注的人 · AI × Trading

一个纯静态的单页目录，用卡片清晰列出值得长期关注的 AI 与交易领域人物：

- AI 研究者与工程师
- AI 访谈与播客
- AI 新功能与实测
- AI 博客与专栏
- 投资 · 裸K与价格行为

每张卡片包含：名字、Twitter 头像、Twitter 链接、YouTube 链接、个人博客/专栏链接（如有）、以及一段「为什么值得关注」的说明。

![页面预览](preview.png)

## 在线查看

GitHub Pages：<https://yycer.github.io/who-to-follow/>

本地预览：

```bash
cd who-to-follow
python3 -m http.server 8000
# 打开 http://localhost:8000
```

## 目录结构

```
.
├── index.html        # 单页 UI（无外部依赖）
├── data.js           # window.WATCHLIST 数据（页面直接读取）
├── people.json       # 同一份数据的纯 JSON 版本
├── avatars/          # Twitter 头像（本地保存）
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
- `followers`：粉丝数，按抓取时点记录（2026-12-22），之后可能变化
- `youtube` / `blog`：没有对应链接时为空字符串，UI 不显示该按钮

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
