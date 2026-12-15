# bilingual-rss

零服务器、零月费、零第三方依赖的 **双语标题 RSS 生成器**（基于 GitHub Actions + GitHub Pages），专为 **NetNewsWire / Reeder** 等原生 RSS 阅读器设计。

> 核心思路：**列表扫双语标题（`中文标题 | Original Title`），精读跳原站配合浏览器「沉浸式翻译」**。  
> 公开托管的静态 XML 只保留双语标题、原文链接和 ≤220 字简短摘录，**绝不全文转载原博客正文**，尊重原作者版权。

## 为什么做这个？
* **零服务器 / 零运维**：不需要买 VPS、不跑 Docker，完全靠 GitHub Actions 定时构建 + GitHub Pages 免费 HTTPS 托管，Mac / iPhone 出门用 5G 也能直接刷新。
* **纯 Python 3 标准库**：无需 `pip install`，GitHub Actions 单次执行仅数秒。
* **持久化翻译缓存**：`cache/translations.json` 记住已翻译的标题与摘录，已处理过的文章永久跳过，绝不重复消耗翻译额度。
* **双引擎支持**：默认免 API Key 开箱即用（Google Translate）；也原生支持任何 **OpenAI 兼容 LLM**（DeepSeek / OpenAI / Gemini / OpenRouter 等）做技术术语精翻。
* **单源容错**：某个上游博客临时超时或 503 时自动沿用上次发布的 XML，不会影响其他订阅源。

## 3 分钟 Fork 自用指南

1. 点击右上角 **Fork** 本仓库到你的 GitHub 账号下；
2. 修改 [`feeds.json`](./feeds.json) 里的订阅源列表（`translate: true` 走双语中转，`translate: false` 直接在 OPML 中保留原地址）；
3. 进入仓库 **Settings → Pages**，将 **Source** 改为 **GitHub Actions**；
4. 进入 **Actions** 标签页，启用工作流并手动点击一次 **Run workflow**；
5. 等待约 30 秒构建完成后，打开 `https://<你的用户名>.github.io/<仓库名>/` 下载生成的 **`bilingual-feeds.opml`**，直接导入 NetNewsWire（记得选导入到 iCloud 账号）即可跨设备同步。

## 可选升级：接入 LLM 精翻技术标题

如果想让 AI/软件工程术语翻译得更地道，在仓库 **Settings → Secrets and variables → Actions** 中添加：

* **Repository Secret**：
  * `OPENAI_API_KEY`：你的 API Key（支持 OpenAI、DeepSeek、OpenRouter、Gemini OpenAI 兼容接口等）
* **Repository Variables（可选）**：
  * `OPENAI_BASE_URL`：接口地址（默认 `https://api.openai.com/v1`，如 DeepSeek 填 `https://api.deepseek.com/v1`）
  * `OPENAI_MODEL`：模型名称（默认 `gpt-4o-mini`，如 `deepseek-chat`）

配好后，后续工作流会自动切换为 LLM 翻译并逐步将旧的机翻条目升级为 LLM 精翻；若 API 临时不可用，会自动回退到默认免费翻译。

## 本地运行与测试

```bash
python3 -m unittest discover -s tests -v
python3 scripts/build_feeds.py --config feeds.json --output site --cache cache/translations.json
```

## License

MIT
