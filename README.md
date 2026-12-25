# 中行 / 中银理财净值跟踪

自动抓取中国银行自营与代销理财产品净值，累积历史数据，并生成每天动态变化的网页。可配合 GitHub Actions 每天定时更新、GitHub Pages 免费托管，无需常开电脑或服务器。

## 效果

- 跟踪产品可在网页或 `products.json` 中自由增删，自动识别数据来源
- 中银理财自家产品：一次获取完整历史；中行代销产品：每日快照逐日累积
- 网页展示净值走势、涨跌统计、迷你走势图，遵循涨红跌绿
- **持仓收益**：表格可直接填写每只产品的持有份额，自动计算「当日收益」及合计；支持表格内删除/添加产品（个人份额与增删仅存本机浏览器，刷新不丢）
- **在线模糊添加**：添加产品时输入产品代码或名称关键词，从约 3600 只产品库（中行代销全量 + 中银理财全量）里模糊匹配下拉候选（带来源、最新净值、净值日期），选中即添加，无需手填净值
- **加代码即自动全量抓取**：每天定时不变；只要把新产品代码加进仓库 `products.json` 并提交，`push` 就会自动触发一次全量抓取（含新产品），约 1–2 分钟拿到完整历史、走势图与每日更新，无需任何 GitHub 令牌

## 文件说明

| 文件 | 作用 |
|---|---|
| `index.html` | 独立静态网页（内嵌净值数据快照 + 产品搜索库，双击即可打开）；也是 GitHub Pages 首页 |
| `fetch_networth.py` | 抓取脚本，多源自动路由 + SQLite 历史累积 + 同步内嵌数据到 `index.html` |
| `products.json` | 产品清单，**增删产品改这里** |
| `data/history.db` | 历史净值时序库（SQLite，逐日去重累积；另含中银理财产品清单缓存、产品库近期净值序列 `cat_hist`、自动解析的份额映射 `cw_map`） |
| `data/networth.json` | 网页读取的结构化数据 |
| `app.py` + `templates/` | 可选：本地 Flask 服务，支持网页上直接增删产品 |
| `.github/workflows/daily.yml` | 每日定时抓取并自动提交 |
| `run_daily.sh` | 本地 cron 定时示例 |

## 快速开始

```bash
pip install -r requirements.txt
python3 fetch_networth.py      # 抓取并更新 data/ 与 index.html
```

然后用浏览器打开 `index.html` 即可。如需网页增删产品：

```bash
python3 app.py                 # 访问 http://localhost:8866
```

## 添加 / 删除产品

- **方式一（影响每日抓取列表）**：编辑 `products.json`，在 `products` 数组增删 `{"code": "产品代码", "name": ""}`，再运行 `python3 fetch_networth.py`；或运行 `python3 app.py` 后在网页顶部输入框添加、点行尾/卡片删除按钮删除（走 `/api/add`、`/api/remove`，会真正改动抓取列表并重新抓取）
- **方式二（网页上直接加）**：在 `index.html`（含 GitHub Pages 公开页）点「＋ 添加产品」，在搜索框输入**产品代码**或**名称关键词**（多个词用空格分隔，如「招银 增利 30天」），下方即时列出模糊匹配候选（显示来源、最新净值、净值日期，已在表中的会标注），点选后确认份额，点「添加」即可在本机表格显示；
  - 这种方式只在本机显示（个人份额与增删存浏览器 `localStorage`，刷新不丢），用产品库最新净值与指标，不抓完整历史、没有走势图；每行的「✕」删除可用「↺ 恢复已删」找回。
- **想让新产品也像其他产品一样自动每日更新 + 完整历史**：无需令牌，只要到 GitHub 网页编辑 `products.json`（网页弹窗里也给了直达链接），在 `products` 数组加一行 `{"code": "新产品代码", "name": ""}` 并提交；`daily.yml` 配了 `push: paths: products.json`，提交后会自动触发一次全量抓取（含新产品），抓取端自动解析新代销产品的份额映射，约 1–2 分钟拿到完整历史，之后每天定时更新。
- 单抓一个产品：`python3 fetch_networth.py --code 产品代码`

## 持有份额与当日收益

在表格「持有份额」列填入你持有的份数，会自动算出该产品的**当日收益**并在表尾给出合计：

> 当日收益（元）= (今日净值 − 上期净值) × 持有份额 = 当日万份收益 × 持有份额 ÷ 10000

份额与表格增删都保存在浏览器 `localStorage`（键 `fp_tracker_holdings_v1`），仅本机可见、刷新不丢，不会上传到 GitHub，也不影响每日抓取。

已写入 `products.json`（加入每日跟踪清单）的产品，指标和曲线来自完整历史（与原有产品完全一致）。如果只在网页点「添加」、没写进 `products.json`，它只会用到产品库的当日快照：

- 当日万份收益 / 7 日、14 日日均：来自 `cat_hist` 表里累积的近期序列，每过一天多一个点，点数够了才有对应均值；
- 年化：只在能取到完整历史时显示；
- 没有走势图。

想长期逐日跟踪并看完整历史曲线，把代码加进 `products.json` 的 `products` 并提交即可（会自动触发一次全量抓取）。

## 部署到 GitHub（每天自动更新）

1. 把本仓库 Push 到你的 GitHub 仓库
2. 仓库 **Settings → Pages → Build and deployment**：Source 选 `Deploy from a branch`，Branch 选 `main` 根目录，保存
3. 等待 Actions 首次运行（或到 Actions 页手动点 `Run workflow`），之后每天北京时间 09:37 / 20:13 自动抓取并提交，`https://<用户名>.github.io/<仓库名>/` 即是每天动态更新的网页

> 若希望修改定时时间，编辑 `.github/workflows/daily.yml` 中的 `cron`（UTC 时间，北京时间减 8 小时）。

## 数据来源

三级自动路由，优先取最完整的官方历史：

1. **中银理财门户公开接口** `bocwm.cn`：中银理财自营产品（CYQ/WF 等），一次取全历史
2. **中国理财网·统一信息披露平台** `xinxipilu.chinawealth.com.cn`：官方统一披露源，覆盖全部 32 家理财公司。代销产品（招银/交银/光大/汇华/信银等）按登记编码 `prodRegCode` + 份额代码 `subShareCode` 拉取**自成立以来完整历史**，映射固化在 `chinawealth_map.json`。`chinawealth_api.py` 复现了其 RSA 密钥交换 + AES-ECB + SHA256 签名协议
3. **中国银行官网「当日代销理财产品净值」** `bankofchina.com`：仅作兜底，当日快照逐日累积

> 若新增代销产品想直接拉全历史，在 `chinawealth_map.json` 补一条 `{"代码": {"prod_reg_code": "Z...", "sub_share_code": "..."}}` 即可；登记编码可在上述平台按产品名称查到。

## 版本快照与回退

当前稳定版本为 **`v1.10-no-fail`**，包含：

- **工作流健壮性修复**：`daily.yml` 的 `push` 触发加 `branches: [main]`（打标签不再误触发工作流、消除 detached HEAD 失败），提交步骤改 `git push origin HEAD:main` 双保险；
- **走势图配色修复**：ECharts canvas 不支持 CSS 变量 `var(--brand)`，导致曲线退化为灰色；改为真实色值 `#c8102e`，红色加粗曲线 + 淡红渐变面积 + 最高/最低标注 + 最新点高亮，更清晰醒目；
- **定时优化**：每天北京时间 09:37 / 20:13 双触发（20:13 覆盖当日傍晚新披露的净值）；
- **免令牌自动全量抓取**：去掉网页填 GitHub 令牌，改为 `daily.yml` 增加 `push: paths: products.json` 触发——每天定时不变，只要提交 `products.json` 就自动跑一次全部产品（含新产品）的完整历史抓取；网页添加弹窗改为引导去 GitHub 编辑 `products.json`（附直达链接）；
- 以下 `v1.6-track-add` 的全部内容：

- 抓取端支持**新代码自动解析份额映射**（`cw_map` 表缓存，按名称搜索 + 用中行官网快照净值/日期校验，杜绝错配）；同时移除了上一版耗时的历史回填逻辑，单次抓取回到 ~40 秒；
- 产品库仍保留 `cat_hist` 近期序列：只在本机添加、未写入 `products.json` 的产品也能显示能算出来的万份收益/日均；
- 以下 `v1.5-metrics` / `v1.4-search-add` 的全部内容：

- 「添加产品」弹窗改为**在线模糊查询**：输入产品代码或名称关键词即时下拉候选（中行代销 + 中银理财约 3600 只，带来源/最新净值/日期，已在表中会标注），选中后添加；
- 产品库随每日抓取自动重建并内嵌进 `index.html`（中行代销来自官网当日快照全量，中银理财来自中国理财网按机构清单，7 天刷新一次，缓存存 `data/history.db` 的 meta 表，无需改工作流）；
- 以下 `v1.3-holdings` 的全部内容：

- 表格新增「持有份额」可编辑列、「当日收益(元)」列及合计，支持表格内删除/添加产品与恢复，个人配置存浏览器本地（刷新不丢、不影响每日抓取）；
- 以下 `v1.2-share-fix` 的全部内容：

- 21 个产品自成立以来完整历史（源A 中银理财 API + 源C 中国理财网统一披露平台）；
- 产品列表视图：当日净值、当日万份收益、7日/14日日均万份收益（均非年化）、成立以来年化；
- 独立静态版 `index.html`（内嵌数据，双击可打开）+ GitHub Pages 公开页；
- GitHub Actions 每日北京时间 09:37 / 20:13 双触发自动抓取并更新（20:13 覆盖当日傍晚披露的净值，`daily.yml` + `cryptography`/`pycryptodome` 加密依赖）；
- **份额映射修正**：`chinawealth_map.json` 中 `109064V`、`AF266842G` 使用与中行代销代码一致的份额（而非同产品的 A/B 份额），解决指南针等产品净值偏低的问题；
- 源B 中行官网当日快照覆盖源C 同日净值，保证最新一期准确。

历史快照 **`v1.6-track-add`**（网页填令牌加入跟踪清单并触发抓取）、**`v1.5-metrics`**（产品库带近期净值序列但有耗时回填）、**`v1.4-search-add`**（加入在线模糊搜索添加产品）、**`v1.3-holdings`**（加入持有份额/当日收益与增删产品）、**`v1.2-share-fix`**（份额映射修正，尚未加入持仓收益功能）、**`v1.1-full-history-auto`**（完整历史+每日自动，但含 109064V/AF266842G 份额错配）、**`v1.0-list-view`**（21 产品+列表视图，尚未补全代销产品全历史）也一并保留。

若后续修改不满意，可随时退回任一版本（把 `VER` 换成目标标签）：

```bash
VER=v1.10-no-fail           # 或 v1.9-chart-red / v1.8-schedule-evening / v1.7-push-trigger / v1.6-track-add / v1.5-metrics / v1.4-search-add / v1.3-holdings / v1.2-share-fix / v1.1-full-history-auto / v1.0-list-view

# 方式 A：只查看该版本（不改动当前文件）
git show $VER:index.html

# 方式 B：把本地工作区完全恢复到该版本（会丢弃之后未提交的改动）
git checkout main
git reset --hard $VER

# 方式 C：连线上 GitHub 一起回退（推送后线上页面也恢复，需 force push）
git push --force origin $VER:main
```

也可在 GitHub 网页操作：进入仓库 **Tags → 对应标签 → Browse files** 下载当时的完整文件，或在 **Commits** 里对某次提交点 `Revert`。

> 所有标签均为永久快照，不会因为后续任何改动而消失。

## 免责声明

数据来自公开渠道，仅供个人跟踪参考，不构成投资建议。理财产品过往业绩不代表未来表现，投资需谨慎。
