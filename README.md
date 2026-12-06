# 猫眼《沙丘3》IMAX 开票监测器

监测上海两家影院在 **2027-01-01 ~ 01-03（元旦三天）** 的《沙丘3》**IMAX 厅**排片：
新场次、开票状态变化、影院首次上架影片，都会发邮件提醒。程序是独立 Python 进程，
DSH 关掉也不影响；配好计划任务还能开机自启。

---

## 一、思路

1. **数据源**：猫眼 H5 接口
   `https://m.maoyan.com/ajax/cinemaDetail?cinemaId=<影院ID>`
   一次返回该影院当前所有在排影片、可售日期和场次，免登录、免 key。
   已实测两家影院都可用，`沙丘3` 的猫眼影片 ID 是 `1503101`。
2. **筛选**：只保留 `config.json` 里 `dates` 指定的日期，且影厅名/制式含 `IMAX`（如
   `激光IMAX厅`、`IMAX2D`）。
3. **差集去重**：每场次用猫眼 `seqNo` 作唯一键，和 `state.json` 里的上轮快照对比：
   - 键不存在 → **新增场次**
   - 键存在但 `ticketStatus` 变了 → **状态变化**（预售转可售就是开票）
   - 影院从“没上架影片”变“上架” → **上架提醒**（比目标日期更早的信号）
   - 同一场次只提醒一次；撤下再上架也不重复提醒。
4. **首跑只建基线**：第一次运行不报警（除非目标日期已有场次，才发一封“当前已有”），
   避免每次重启都把存量当新场次刷屏。
5. **通知**：邮件为主（QQ 邮箱 SMTP），可选 PushPlus / Server酱微信推送。
   连续抓取失败 3/10/30 次各告警一次，避免“程序悄悄瞎了”。
6. **常驻**：`pythonw` 静默后台 + `start.bat` / `stop.bat`；端口锁保证只有一个实例；
   `state.json` 原子写入，重启不丢基线。

## 二、文件

| 文件 | 作用 |
| --- | --- |
| `monitor.py` | 主程序 |
| `config.json` | 影片、影院、日期、影厅、轮询间隔、通知配置 |
| `state.json` | 自动生成，保存基线与已提醒场次（别手动改） |
| `logs/monitor.log` | 运行日志，自动轮转（2MB × 3） |
| `setup.bat` | 交互式填邮箱/推送配置，可顺手发测试邮件 |
| `check_now.bat` | 立即检查一次并显示结果（前台，适合验证） |
| `start.bat` / `stop.bat` | 启动 / 停止后台常驻 |
| `install_task.ps1` | 可选，注册“登录时自动启动”的计划任务 |
| `.github/workflows/monitor.yml` | 可选，GitHub Actions 云端每 5 分钟检查（关机也能监测） |
| `.gitignore` | 忽略日志、PID、缓存 |

## 三、快速开始

> 需要 Python 3.8+，只用标准库，不用 `pip install`。

### 1. 配通知（一次）

双击 `setup.bat`，按提示填：

- **QQ 邮箱地址**：如 `123456@qq.com`
- **SMTP 授权码**：QQ 邮箱网页版 → 设置 → 账户 → 开启“POP3/SMTP 服务” → 生成授权码。
  注意是授权码，不是 QQ 登录密码。
- **收件人**：默认发给自己，可填多个（逗号分隔）。

想用微信推送就在同一流程里选 PushPlus / Server酱。收费或嫌麻烦就保持“不用”，邮件足够。

### 2. 先手动跑一次

双击 `check_now.bat`。正常会看到类似：

```
正大乐影城（上海正大广场IMAX店）: 影片上架=True 目标场次=0 可见日期=2026-12-19,...
MOViE MOViE 影城（前滩太古里店）: 影片上架=False 目标场次=0 可见日期=-
首次运行: 是
```

第一次只建基线。想连状态文件都不动、只看一眼，用命令行：

```bat
python monitor.py --once --dry-run
```

### 3. 后台常驻

双击 `start.bat`，看到 `已启动，PID=xxxx` 即可。它会：

- 每 5 分钟查一次（01:00–07:00 放宽到 15 分钟，省请求）
- 只在有新增/状态变化/新上架时发邮件
- 日志写到 `logs/monitor.log`

验证是否活着：看 `logs/monitor.log` 最后一行时间是否在推进，或 `monitor.pid` 里的 PID。
停止：双击 `stop.bat`。

### 4. 开机自启（可选）

```powershell
powershell -ExecutionPolicy Bypass -File .\install_task.ps1
```

如果提示“拒绝访问”，说明这台机器的计划任务权限受限，用 `start.bat` 手动启动即可，
或者把 `start.bat` 的快捷方式放进
`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`。

## 四、配置说明（`config.json`）

```json
{
  "movie": { "id": 1503101, "names": ["沙丘3", "沙丘：第三部"] },
  "cinemas": [
    { "id": "37534", "name": "MOViE MOViE 影城（前滩太古里店）" },
    { "id": "42020", "name": "正大乐影城（上海正大广场IMAX店）" }
  ],
  "dates": ["2027-01-01", "2027-01-02", "2027-01-03"],
  "hall_keywords": ["IMAX"],
  "poll_interval_sec": 300,
  "night": { "start": "01:00", "end": "07:00", "interval_sec": 900 },
  "notify": {
    "email": { "smtp_host": "smtp.qq.com", "smtp_port": 465,
               "username": "你的QQ邮箱", "password": "授权码",
               "to": ["收件邮箱"] },
    "push": { "provider": "none", "token": "" }
  }
}
```

- **改日期/影院**：只改 `dates`、`cinemas`。影院 ID 可从猫眼影院页 URL 拿到
  （`www.maoyan.com/cinema/37534` 里的 37534）。
- **只看 IMAX**：`hall_keywords` 保持 `["IMAX"]`；想放宽到“激光厅”就加 `"激光"`。
- **换影片**：改 `movie.id` 和 `movie.names`。`id` 找不到时按片名包含匹配，
  所以 `沙丘3` / `沙丘：第三部` 都能认。
- **邮件服务商**：QQ 邮箱 `smtp.qq.com:465`，163 邮箱 `smtp.163.com:465`，
  Gmail `smtp.gmail.com:465`。端口 465 用 SSL，587 用 STARTTLS（改 `use_ssl: false`）。
- **微信推送**：`provider` 填 `pushplus` 或 `serverchan`，`token` 填对应 token。
  PushPlus 需要实名，之前被它拦过；不想折腾就只用邮件。

## 五、当前基线（2026-12-06 22:42 实测）

- **MOViE MOViE 影城（前滩太古里店，37534）**：已上架《沙丘3》，目前只有
  `2026-12-20 15:00` 的 IMAX 激光厅一场（状态 0 可购票，约 ¥256），**不在 1 月 1–3 日**。
- **正大乐影城（上海正大广场IMAX店，42020）**：已上架，只有
  `2026-12-19 19:00`、`2026-12-20 15:50` 两场激光 IMAX 预售（状态 1 预售/待开售），
  **不在 1 月 1–3 日**。

所以目标日期当前都是 0 场，现在启动是“空基线等待”状态。等猫眼放出 1 月 1–3 日的
IMAX 场次，第一封邮件就会来。影院后续在 12 月加更多场次不会打扰你——只有目标日期
新增、目标日期场次状态变化、或影院第一次上架影片时才提醒。

> 注：状态码 0/1 的含义是按实测推断的（12/20 已可买的场次是 0，只有日期没有价格的
> 预售场次是 1）。邮件里同时保留原始状态，若猫眼改语义，以购票页为准。

## 六、关机也监测：GitHub Actions（已部署）

本机程序在关机/睡眠时当然跑不了。想做到跟电脑开关机无关，可以把同一个
`monitor.py` 交给 GitHub 的服务器，每 5 分钟跑一次 `--once`，发现变化直接发邮件。
数据只暴露影片/影院 ID，不含任何密码。

**当前状态**：已完成部署并验证 —— <https://github.com/StarRob1n/dune3-monitor>
（公开仓库；Actions 免费不限时长，私有仓库每月 2000 分钟不够 5 分钟一轮的 2800+ 分钟）。

- 云端已跑通两轮：两家影院均“抓取成功”，目标日期 0 场，`state.json` 已回写仓库。
- 3 个 Secrets（`MAOYAN_SMTP_USER` / `MAOYAN_SMTP_PASS` / `MAOYAN_SMTP_TO`）已填入，
  并从云端实发测试邮件成功（日志 `邮件已发送`）。
- 本机监控已停用，全局只跑云端一处，避免两边各自维护去重状态。
- 接力模式实测：15:53 那轮跑完自动在 15:57 起了下一轮。

**验证与手动触发**：`Actions → dune3-monitor → Run workflow`，勾上
“发一封测试邮件”可随时复验 SMTP；不勾就是普通跑一轮（发现变化才发信）。

### 为什么是“接力”而不是纯定时

实测：仓库建好一小时后，GitHub 自己的 cron 一次都没触发（工作流是 active 的，
手动触发每次都正常）。新仓库的 schedule 延迟不可控，所以工作流默认走**接力模式**：
本轮跑完 → 睡 4 分钟 → 用 `GITHUB_TOKEN` 触发下一轮（`chain=true`），实际节奏约
5 分钟一轮，不依赖 GitHub 定时器。cron 保留作兜底：等它恢复后会多一条独立的轮询，
因为状态去重，不会重复发信。

要停：`Actions → dune3-monitor` 右上角 `...` → `Disable workflow`（同时停掉 cron 和接力）。
注意别手动用 `chain=true` 再点一次，那会多起一条接力链。

**重新部署到别的账号**（如果你想换个仓库）：在本目录 `git init -b main && git add -A &&
git commit && git remote add origin <新仓库地址> && git push -u origin main` 即可，工作流原样可用。

**它怎么判断“变化”**：每轮结束把 `state.json` 提交回仓库（只在真正影响判断时提交，
不会每轮都产生提交）。所以云端和本机共用同一份去重状态——**建议二选一**：
上了云就把本机 `stop.bat` 停掉，否则两边各自维护状态会互相缺少对方发过的通知。

**注意**

- GitHub 的定时任务最小间隔 5 分钟，实际常延迟 2–10 分钟；对开票提醒够用，但不是秒级。
- 公开仓库的定时任务若连续 60 天无提交会被自动停用；这次到 1 月 3 日只用四周，不影响。
- 想停：`Actions` → 工作流页右上角 `...` → `Disable workflow`；想彻底不留，删仓库即可。

## 七、排错

| 现象 | 处理 |
| --- | --- |
| 收不到邮件 | 先跑 `python monitor.py --test-notify`；确认用授权码不是密码；QQ 邮箱需先开 SMTP 服务；查垃圾箱 |
| `--once` 报“请求失败” | 猫眼接口偶尔超时，脚本已重试 3 次；持续失败看是否被网络/代理拦，稍后再试 |
| 后台没在跑 | 看 `logs/monitor.log` 最后时间；`start.bat` 会检测 47823 端口，若提示已运行就是还活着 |
| 启动即退出 | 多半是端口被别的程序占用或配置文件 JSON 写坏；前台运行 `python monitor.py` 看报错 |
| 换了日期不生效 | 改完 `config.json` 要 `stop.bat` 再 `start.bat`；旧 `state.json` 里的基线可以保留，不影响新日期 |
| 想重新建基线 | 停程序，删 `state.json`，再启动（会当作首跑，不发存量告警） |

## 八、卸载

1. 双击 `stop.bat` 停止进程。
2. 如装过计划任务：`powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Uninstall`
3. 删除整个 `maoyan_dune3_monitor` 目录即可，不写注册表、不留系统服务。

## 九、自检

```bat
python monitor.py --self-check
```

会离线验证“首轮无事件、次轮识别新增+上架”的差集逻辑，并生成
`logs/sample_alert.html`，用浏览器打开就能预览告警邮件长什么样（不发信）。
