# 🚀 Bot-hosting 自动续期（GitHub Actions）

定时登录 [Bot-hosting](https://bot-hosting.net) 的账单页：冷却一结束就点续期，把 Free 计划的到期日往后推 4 天，并把结果发到 Telegram。

> ⚠️ 站点有 CF 盾，太脏的机房节点过不去，建议用干净一点的出口；脚本内置 Turnstile 点击兜底，但不是每次都能过。

━━━━━━━━━━━━━━━━━━━━━━

## 实际逻辑（和旧版说明不一样的地方）

1. **登录**：默认走「邮箱 + 密码」表单登录（`FORCE_PASSWORD_LOGIN` 默认 true）。登录成功后脚本会顺手把新的 `SESSION_TOKEN` 写回 Secret。
2. **打开账单页 `/dash/billings`**：页面是前端渲染的，脚本会等到「到期日 / 续期按钮」真的出现在 DOM 里再读（固定 sleep 会读到空壳）。
3. **判断状态**：
   - 读到 `Expires 14 Dec 2026` 这类文字 → 记下到期日；
   - 按钮显示 `Renewal cooldown HH:MM:SS` → 还在冷却，发「未到续期时间」收工；
   - 按钮可点 → 点续期，过 Turnstile，刷新账单页比对到期日是否变化。
4. **通知**：不管成败都发 Telegram，带截图。
5. **清理**：跑完删掉旧的运行记录，所以历史只剩最近一条——想留证据请自己截图。

## Free 计划的真相

- **手动续期，每 4 天一次，每次 +4 天**，不是自动扣费；不续就到期停机。
- 冷却没结束时按钮是灰的，脚本报「未到续期时间」是**正常状态**，不是失败。
- 所以真正要关心的是账单页那句 `Expires …` 有没有一直往后走。

## Secrets 配置

| Secret | 必填 | 说明 |
| --- | --- | --- |
| `EMAIL` | ✅ | Bot-hosting 的**登录邮箱**（不是通知邮箱） |
| `PASSWORD` | ✅ | 该邮箱的密码 |
| `FORCE_PASSWORD_LOGIN` | ❌ | 默认 `true`：每次都走邮箱+密码。想回到 Cookie/Discord 登录就设成 `false` |
| `SESSION_TOKEN` | ❌ | cookie 里的 `session_token`；脚本每次跑完会自动更新 |
| `DISCORD_TOKEN` | ❌ | 备用登录方式（SESSION_TOKEN 失效时走 OAuth） |
| `GH_TOKEN` | ❌ | classic PAT，勾 `repo`，用于自动更新 `SESSION_TOKEN` |
| `TG_BOT_TOKEN` | ❌ | Telegram Bot Token（发通知） |
| `TG_CHAT_ID` | ❌ | 接收通知的 chat id |
| `NODE_LINK` | ❌ | 代理链接（vless/vmess/trojan/hysteria2/tuic/anytls/socks5） |
| `BROWSER_TZ` | ❌ | 浏览器时区（如 `Asia/Shanghai`）；不填则按出口 IP 地理位置自动识别，用于对齐时区 |

> 🆕 2026-12-24：workflow 默认把 `PROFILE_DIR` 指向 `chrome-profile/` 并用 `actions/cache` 跨运行缓存，
> 让每次的 Chrome 都带着上次的 Cookie / 访问历史（像平时用的浏览器一样，Cloudflare 更容易无感放行）。
> 日志开头会打印 `🧭 浏览器环境: {...}`（时区/语言/平台/webdriver/屏幕），方便判断 Turnstile 为什么不过。
> ⚠️ 现实情况：GitHub Actions 是 Linux + 虚拟屏 + 软件渲染（SwiftShader），Turnstile 对这类环境的评分偏低，
> 同一节点在自己电脑浏览器上能秒过、在 Actions 上却一直“正在验证…”。如果 Actions 反复失败，
> 把脚本放到有真实桌面的电脑上跑（本机 Chrome）是最稳的办法。

### ⚠️ 最容易踩的坑：SESSION_TOKEN 属于哪个账号

脚本续的是**这条 token 对应的账号**。如果它指向另一个没有 bot 的账号，账单页会写：

> No renewal needed while you have no bots. The 4-day cycle starts when you deploy.

这时候脚本报「无需续期 / 状态未知」不是 bug，是那个账号确实没东西可续。用邮箱+密码登录可以确认自己登的是哪个账号（账单页左上角的 Workspace 名字）。

## 运行时间

这个 workflow **没有内置 `schedule`**，靠外部定时唤醒，节奏按你自己的来：

- `repository_dispatch`（`active_cron`）：外部 Cloudflare cron 用 API 唤醒，秒级，不依赖 GitHub 自己的定时（GitHub 的 schedule 经常延迟几十分钟甚至跳过）。
- `workflow_dispatch`：Actions 页面手动跑。

想让 GitHub 自己按时跑，再在 `on:` 下加：

```yaml
  schedule:
    - cron: '0 */6 * * *'
```

冷却期内跑只会多发一条「未到续期时间」，不影响续期本身。

## 看日志

- **绿勾不等于续上了**：登录失败脚本也是 `exit 0`。要看的几行：
  - `📅 当前到期日期: …`
  - `⏳ 续期按钮处于冷却: …` / `✅ 续期成功`
  - `📄 页面可见文字 …`（找不到按钮时会打出来，用来判断是不是登错账号/页面没渲染）

━━━━━━━━━━━━━━━━━━━━━━

## 🆕 2026-12-26 修复：Turnstile 交互式问卷挑战

现象：通知里截图是深色面板「Answer questions to support great content → What is your gender? → Next」，
日志写着「点击 5 次、等待 125s 仍无 token」。这不是没点上复选框，而是 Cloudflare 给当前环境弹了
**交互式问卷/选择题挑战**，脚本盲点复选框永远出不来 token。

本次改动：

1. **识别交互式挑战并提前收手**：点开后轮询控件尺寸，控件变成大面板（高 > 150px 或 宽 > 420 且高 > 90）
   就判定为问卷挑战，立刻结束本轮、截图 `turnstile_survey_*.png`，由调用方刷新页面换新挑战（最多 3 轮），
   不再空点 5 次浪费 125s。
2. **失败通知说明真实原因**：遇到问卷挑战时通知会直接写「交互式问卷/选择题挑战」而不是笼统的「未通过」。
3. **密码登录卡 Turnstile 时回退 Cookie 登录**：如果配置了 `SESSION_TOKEN`，密码登录失败后自动改用 Cookie
   登录（Cookie 登录不过登录页 Turnstile）。
4. **环境伪装加强**：抹掉 `navigator.webdriver`、补齐 plugins/chrome 对象、关掉 `AutomationControlled`、
   固定 1920x1080 视口；本机桌面运行时不再强制 SwiftShader 软件渲染（软件渲染的 GPU 字符串是明显机器信号），
   只有 Actions / headless / 无显示器 Linux 才启用。
5. **workflow**：`xvfb-run` 改用 1920x1080x24 虚拟屏，与浏览器窗口对齐。

### 最稳的用法：本机 Windows 桌面跑

Actions 的机房 IP + 虚拟屏 + 软件渲染是硬伤，同一节点在本机 Chrome 上通常能直接过。仓库根目录新增 `run_local.bat`：
改好里面的 `EMAIL` / `PASSWORD`（要通知再填 TG 两项），双击运行即可；本机用真实 Chrome + 真实 GPU + 持久化配置目录
（`chrome-profile-local/`），截图输出在当前目录。需要代理就取消 `IS_PROXY` / `PROXY_SERVER` 两行注释。

> 若 Actions 继续跑：把 `NODE_LINK` 换成更干净的节点；或把 `FORCE_PASSWORD_LOGIN` 设为 `false`，让它优先用
> `SESSION_TOKEN` 登录（少过一次登录页 Turnstile）。

━━━━━━━━━━━━━━━━━━━━━━

## ⚠️ 免责声明

本程序仅供学习了解，非盈利目的，如转载须注明来源。使用本程序须遵守所在地、所在国家和用户所在国家的法律法规，程序作者不对使用者的任何不当行为负责。自动续期不代表可以无底线薅羊毛，不建议多账号。
