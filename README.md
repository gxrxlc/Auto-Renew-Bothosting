# 🚀 Bot-hosting 自动续期（GitHub Actions · Windows runner）

定时登录 [Bot-hosting](https://bot-hosting.net) 的账单页：冷却一结束就点续期，把 Free 计划的到期日往后推 4 天，并把结果发到 Telegram。

> ⚠️ 站点有 CF 盾，太脏的机房节点过不去，建议用干净一点的出口（住宅代理更稳）。

━━━━━━━━━━━━━━━━━━━━━━

## 本次改动（2026-12-29）

1. **只用邮箱 + 密码登录**：删除了 `SESSION_TOKEN` Cookie 登录、`DISCORD_TOKEN` Discord OAuth 登录、`GH_TOKEN` 自动更新 Secret、`FORCE_PASSWORD_LOGIN` 开关，只保留 `EMAIL` + `PASSWORD` 表单登录这一条路径；缺少这两个变量会直接退出并提示。
2. **改为 Windows runner**：`runs-on: windows-latest`，不再用 Ubuntu + Xvfb。Windows runner 有真实桌面会话，Turnstile 点击优先调用 SeleniumBase 的 `uc_gui_click_captcha` / `uc_gui_click_cf`（PyAutoGUI 真实鼠标），失败再降级到 Windows 系统级鼠标事件，最后才用 CDP 兜底。
3. **Windows 代理脚本**：新增 `setup_proxy.ps1`（从 `NODE_LINK` 解析 vless / vmess / trojan / hysteria2 / tuic / anytls / socks5，下载并启动 `sing-box.exe`，监听 `socks5://127.0.0.1:1080`），成功后把 `IS_PROXY=true` / `PROXY_SERVER` 写入后续步骤环境；失败自动回退直连，不会让任务直接挂掉。
4. **窗口适配**：Windows 下 Chrome 使用 `--start-maximized`，让视口贴合 runner 实际屏幕（通常 1024x768），避免窗口超出屏幕导致 PyAutoGUI 点不到。
5. **工作流加固**：`concurrency` 防重复并发、`timeout-minutes: 30` 防卡死、浏览器配置目录跨运行缓存并清理残留锁文件、截图 artifact 留存 3 天。

━━━━━━━━━━━━━━━━━━━━━━

## 🔐 Secrets 配置说明

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `EMAIL` | ✅ 必填 | Bot-hosting 的登录邮箱（也是通知里显示的账户） |
| `PASSWORD` | ✅ 必填 | 该邮箱的登录密码（在控制台右上角头像里设置） |
| `NODE_LINK` | ❌ 可选 | 代理链接（vless:// vmess:// trojan:// hysteria2:// tuic:// anytls:// socks5://） |
| `TG_BOT_TOKEN` | ❌ 可选 | Telegram Bot Token（用于发送通知） |
| `TG_CHAT_ID` | ❌ 可选 | Telegram Chat ID（接收通知的用户或群组 ID） |
| `BROWSER_TZ` | ❌ 可选 | 浏览器时区（如 `Asia/Shanghai`）；不填则按出口 IP 地理位置自动识别 |

> 旧的 `SESSION_TOKEN`、`DISCORD_TOKEN`、`GH_TOKEN`、`FORCE_PASSWORD_LOGIN` 已经不需要，可以从仓库 Secrets 里删掉。

━━━━━━━━━━━━━━━━━━━━━━

## 实际逻辑

1. **登录**：打开 `https://bot-hosting.net/login` → 点击 Continue with email → 填邮箱、密码 → 等 Turnstile 出现 → 点击验证 → 提交表单。
2. **打开账单页 `/dash/billings`**：等到「到期日 / 续期按钮」真的渲染进 DOM 再读取。
3. **判断状态**：
   - 读到 `Expires 14 Dec 2026` 这类文字 → 记下到期日；
   - 按钮显示 `Renewal cooldown HH:MM:SS` / `Renew in HH:MM:SS` → 还在冷却，发「未到续期时间」收工；
   - 按钮可点 → 点击打开弹窗 → 处理弹窗 Turnstile → 点击弹窗续期按钮 → 刷新账单页比对到期日 / 冷却倒计时。
4. **Turnstile 处理**：
   - 先等自动通过；需要点击时按 **`uc_gui_click_captcha` / `uc_gui_click_cf`（PyAutoGUI）→ Windows 系统级鼠标 → CDP** 的顺序尝试；
   - 如果点开后变成交互式问卷/选择题面板（控件明显变大），立刻停止本轮并刷新页面换新挑战，最多 3 轮；
   - 失败时把控件截图和具体原因发到 Telegram。
5. **通知**：不管成功、冷却中、无需续期还是失败，都会发 Telegram（带截图）。
6. **清理**：跑完删除旧的运行记录，历史只保留最近一条。

## 工作流触发方式

- `repository_dispatch`（`active_cron`）：外部 Cloudflare cron 用 API 唤醒，秒级触发。
- `workflow_dispatch`：Actions 页面手动触发。

想加 GitHub 自带定时，可在 `on:` 下自行添加 `schedule`。

## 本地运行（可选）

Windows 本机同样适用：装好 Python 3.12、Chrome，然后

```powershell
pip install seleniumbase requests
seleniumbase install chromedriver
$env:EMAIL="你的邮箱"; $env:PASSWORD="你的密码"
python app.py
```

需要代理时设置 `$env:IS_PROXY="true"; $env:PROXY_SERVER="socks5://127.0.0.1:1080"`，或先运行 `setup_proxy.ps1`（需设置 `NODE_LINK`）。

## 常见问题

- **绿勾不等于续上了**：看日志里的 `📅 当前到期日期`、`⏳ 续期按钮处于冷却`、`✅ 续期成功`、`📄 页面可见文字` 这几行。
- **登录失败**：先看 Telegram 里的失败原因和截图；多为代理节点访问 `challenges.cloudflare.com` 失败，换 `NODE_LINK` 节点或临时直连（不配置 `NODE_LINK`）再试。
- **2FA**：账号开启两步验证时，密码登录后需要验证码，脚本无法自动完成，会明确提示。
- **Windows runner 首次运行**：PyAutoGUI 需要真实桌面会话，请保持 `HEADLESS: "false"`，不要改成无头模式。

━━━━━━━━━━━━━━━━━━━━━━

## ⚠️ 免责声明

本程序仅供学习了解，非盈利目的，如转载须注明来源。使用本程序须遵守所在地、所在国家和用户所在国家的法律法规，程序作者不对使用者的任何不当行为负责。自动续期不代表可以无底线薅羊毛，不建议多账号。
