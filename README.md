<div align="center">

<img src="ICON_256.PNG" alt="fn-meeting" width="120" />

# fn-meeting · AI 会议助手

**飞牛 fnOS 原生会议纪要应用** —— 录音、实时转写、说话人分离、声纹认人、AI 纪要，
以及腾讯会议同步与多来源导入，一套跑在自己 NAS 上的会议知识流水线。

[![License](https://img.shields.io/badge/License-Non--Commercial-orange.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-fnOS%20FPK-1f6feb.svg)](https://www.fnnas.com/)
[![Version](https://img.shields.io/badge/Version-1.23.0-2ea043.svg)](manifest)
[![Backend](https://img.shields.io/badge/Backend-Python%20stdlib-3776AB?logo=python&logoColor=white)](app/bin/server.py)
[![Frontend](https://img.shields.io/badge/Frontend-Vanilla%20JS-F7DF1E?logo=javascript&logoColor=black)](app/web)
[![PRs](https://img.shields.io/badge/PRs-Welcome-brightgreen.svg)](#贡献与反馈)

</div>

> [!IMPORTANT]
> 本项目以 **非商业开源许可** 发布：个人 / 学习 / 研究 / 非营利使用免费，**禁止商业用途**；
> 二次开发或分发必须保留版权声明并注明原始仓库地址
> <https://github.com/douxiaohao/fn-meeting>。详见 [开源许可](#开源许可与二次开发)。

---

## 1.23.0 更新亮点（2026-12-30）

> 来源可配置了：设备令牌可选择来源描述，后台新增「来源配置」维护来源值与专属图标，首页与历史记录同步展示。

- **设备令牌 · 来源描述**：生成令牌弹窗新增「来源描述」下拉框（选项来自来源字典），令牌记录所选来源；令牌列表新增「来源」列；快捷指令上传时表单字段 `source` 填令牌所选来源值即可，未带 `source` 时后端自动沿用令牌来源。
- **来源配置**：设备令牌卡片右上角「生成令牌」左侧新增「来源配置」按钮。系统预设的 6 个来源（本系统 / 腾讯会议 / 语音导入 / 文本导入 / Apple Watch / iPhone）固定只读、不可修改或删除；可新增 / 编辑 / 删除自定义来源（来源值、显示名）。图标点击后打开「图标库」大弹窗，按「全部 / 常用 / 设备」分组并支持搜索，点选即回填；图标库共 50 种（原 14 种 + 36 种取自 Lucide 的设备类图标：笔记本、平板、耳麦、耳机、录音带、摄像机、相机、音箱、电视、服务器、路由器、投影仪、键盘、鼠标等）。保存后首页历史会议、历史记录菜单的来源筛选下拉框与来源列图标同步更新。仅通过飞牛 NAS 入口的管理员可修改，外部入口只读。
- **内置来源**：新增 `Apple Watch`（手表图标）与 `iPhone`（手机图标）；旧数据里的 `watch` / `iphone` 启动时自动归一为 `Apple Watch` / `iPhone`，旧令牌按名称回填来源。
- **接口**：`GET /api/sources`（登录可读）、`POST /api/admin/sources`（管理员 + NAS 入口可写，写审计 `sources_update`）；新增模块 `app/bin/fnmeeting/sources.py`，来源字典存 `kv.source_dict`。
- **测试**：新增 `tests/test_sources.py`（8 项：默认字典/保存同步/校验/预设锁定/外部只读/令牌来源/上传沿用/老数据迁移）。

---

## 1.22.0 更新亮点（2026-12-29）

> 会议纪要多了一份**版本记录**：每次修改都自动生成一个版本号（v1、v2…），可查看每次改动、与当前版本逐行对比，并一键回退到任意历史版本。

- **什么时候会生成新版本**：首次生成纪要（v1，老库升级时已有纪要先补一个「历史版本」v1）、人工编辑保存、应用 AI 修改后保存（连同 AI 指令一起记录）、重新生成纪要、按说话人重写（说话人改名 / 合并 / 重排编号 / 重新识别声纹）、腾讯会议同步、以及回退操作本身。正文一字未改的保存（如重复点保存）不会产生空版本。
- **版本记录弹层**：会议纪要右上角新增「版本记录 (N)」按钮（桌面端与手机端都有）。弹层左侧按版本号倒序列出每个版本的时间（精确到秒）、修改方式、修改人、字数与内容预览，「当前」标签标出正在使用的版本；右侧可切换「与当前对比」（行级 diff，红删绿增、片面高亮改动字）与「版本内容」（Markdown 渲染全文）。
- **回退**：选中任意历史版本点「回退到此版本」，确认后当前纪要恢复为该版本内容；回退不会删掉历史，原内容保留在版本记录里，回退本身记为一个新版本（如「回退到 v3」），可随时再退回去。回退后「已人工修改」标签会按目标版本是否为人工改动自动恢复/清零。
- **实现**：`db.py` 新增 `report_versions` 表（`meeting_id + version` 唯一，存正文、预览、字数、来源、备注、操作者、是否人工修改、时间）并在启动时为老库已有纪要回填 v1；新模块 `report_versions.py` 统一负责记录（正文与最新版本相同则跳过）、列表、读取与版本摘要；`processing.py`（首次生成）、`api_meeting.py`（人工/AI 编辑保存、重新生成、文本导入）、`voiceprint.py`（按说话人重写）、`tmeet.py`（腾讯会议同步）各写入点均已接入；接口为 `GET /api/meetings/{id}/versions`、`GET /api/meetings/{id}/versions/{n}`、`POST /api/meetings/{id}/versions/{n}/revert`（走与会议一致的登录与归属校验，识别/生成中的会议禁止回退 409）。
- **测试**：新增 `tests/test_report_versions.py`（8 项：模块单元测试 + 接口集成测试，覆盖版本号递增/去重/标签、老库回填幂等、保存与 AI 来源、回退内容与人工修改标记恢复、越权/未登录/处理中拦截）。

---

## 1.21.0 更新亮点（2026-12-29）

> 逐字稿支持**逐行回放**：每段旁边多了一个小播放按钮，点击就从这句的开始时间播到结束时间，再点一次暂停。

- **怎么用**：打开会议详情 → 右侧「逐字稿」 → 点击任意一段姓名/时间下方的小圆形播放按钮即可试听这一句；播放时该按钮变成暂停图标、整行淡蓝高亮，播到这句结束自动停下。
- **覆盖范围**：桌面端（web.html 详情弹层顶部的自绘回放条）与手机端（原生音频控件）都支持；没有录音的记录（文本导入 / 腾讯会议）不显示按钮。
- **实现**：`app.js` 新增 `segPlayBtn()` / `playSegLine()` / `bindSegPlayback()` / `clearSegPlay()`，复用详情页现有的 `<audio id="detailAudio">` 做 `currentTime` 跳转，监听 `timeupdate` 到 `end` 自动暂停；点主回放条的进度条或关闭详情时解除逐行模式。后端无需改动（`/media/<file>` 原本就支持 Range 请求）。
- **样式**：`app.css` 新增 `.seg-play`（18px 圆形按钮，与顶栏按钮同款蓝色系）、`.seg.playing` 行高亮。

---

## 1.20.4 修复（2026-12-29）

> 会议纪要里的说话人姓名被模型写错——例如说话人登记为「窦晓浩」，纪要却写成「邓晓浩」。

- **原因**：纪要由大模型生成；当姓名只出现在逐字稿的 `spk:姓名` 标签里、正文没有念出姓名时，模型会把生僻姓氏改写成常见姓氏（窦 → 邓）。提示词里的「声纹库姓名参考」只是软约束，不能保证模型 100% 遵守。
- **提示词加固**：`with_vp_name_hint()` 明确要求生僻姓氏逐字照抄名单（「窦晓浩」不能写成「邓晓浩」「豆晓浩」），`spk:姓名` 标签同样适用。
- **确定性兜底纠错**：新增 `voiceprint.fix_report_speaker_names(report, speaker_map, owner_uid)`，在 `wb.summarize_transcript()` 返回前执行。本场会议 `speaker_map` 登记的姓名，若纪要里出现「等长、只差一个字、且不在声纹库名单里」的写法，并处于发言人语境（后接「提到 / 表示 / 指出 / 认为 / 负责…」等发言动词，或前面是「由 / 向 / 给 / 让」等引导字与行首 / 项目符号），一律改回名单写法。已正确的姓名、占位称呼「说话人1」、差两个字以上、非发言人语境、声纹库已登记的其他姓名都不改动。
- **覆盖范围**：录音/导入/Apple Watch 上传的首次纪要，以及「重新生成纪要」「重写纪要」都经过 `summarize_transcript`；升级后对旧会议点「按说话人重新生成纪要」即可纠正。
- **测试**：`tests/test_builtin.py` 新增 2 项（正向纠错 + 5 类不误改反例；`summarize_transcript` 端到端）。

---

## 1.20.3 安全加固（2026-12-29）

> 「参数配置」与「账号管理」改为**仅限通过飞牛 NAS 访问时修改**；经外部登录入口（Lucky 反代 HTTPS 域名 / 独立登录端口）访问时，即便是管理员账号也**只能查看，不能编辑**。

- **只读范围**：保存参数配置、外部登录入口开关 / 端口 / 监听地址 / HTTPS 强制、账号的新增 / 编辑 / 停用 / 删除 / 重置密码 / 强制下线 / 解锁、设备令牌的生成与吊销、WorkBuddy 扫码登录 / 退出登录 / 立即执行积分任务——这些写操作在外部入口一律拒绝（`403 {"code":"nas_only"}`，写审计 `nas_write_denied`）。
- **仍可查看**：外部入口登录的管理员可以正常查看参数配置只读视图、账号列表、设备令牌列表、外部登录入口状态与会话/审计记录，页面顶部会提示「当前通过外部入口访问：仅可查看，如需修改请通过飞牛 NAS 访问」。
- **前端同步**：外部入口下参数配置页所有模型卡、输入框、下拉与检测/扫码登录/积分/保存/重新读取按钮全部禁用或隐藏；账号管理页禁用外部登录入口各项控件并隐藏「保存并应用」「新增账号」「生成令牌」，账号与令牌列表只剩「会话/审计」查看入口（隐藏「全部强制下线」与吊销按钮）。
- **飞牛网关入口不受影响**：通过 NAS 应用入口（或本机调试）访问的管理员照常编辑与保存，后端行为不变。
- **实现位置**：`api_dispatch.NAS_ONLY_WRITE_PATHS` + `_nas_only_guard()`（`api_dispatch.py`，`do_POST` 在 CSRF/Origin 校验之后、路由分发之前调用）；`admin.js` 的 `st.canEdit` / `applyNasViewOnly()` / `cfgLockReadonly()`；`admin.html` 的 `#accReadonlyNote` 只读提示条。

---

## 1.20.2 修复（2026-12-29）

- **声纹模版入错账号库**：会议详情里「从声纹库选择 / 新增说话人」时，声纹模版与占位记录此前按**会议归属人** `owner_uid` 入库；管理员（或共用设备的另一账号）代改别人录的会议时，下拉列的是操作者自己的声纹库，但新增模版却写进了会议归属人的库，本人「本地声纹库」看不到新增的那份模版。现改为记到**操作者本人**的声纹库（`uid`），与下拉列表、后台「声纹库」页保持一致。
- **内置声纹模式占位记录来源标错**：占位行此前记成 `provider=builtin`，而本地系查询/列表统一用 `local`，导致「本地声纹库」列表看不到占位行、pick 校验也找不到名字；现统一用 `vp_db_provider()`。

---

## 1.20.1 修复（2026-12-29）

> Apple Watch 快捷指令实测（1.20.0）后的小修：只影响带中文文件名的上传（手表录音标题默认取文件名）。

- **标题乱码**：multipart 解析此前把 `Content-Disposition` 按 latin-1 解码，`filename="录音 2026-12-29 09.45.41.m4a"` 这类 UTF-8 字节会变成 `å½•éŸ³ 2026-…`。现按 **UTF-8 → GBK → latin-1** 依次解码文件名字段，并支持 RFC 5987 的 `filename*=UTF-8''…`；`title` 文本字段仍按 UTF-8 解析。
- **旧数据自愈**：升级后首次启动时扫描 `meetings.title`，把「UTF-8 字节被按 latin-1/cp1252 解码」形成的乱码标题自动还原，无需手工改名或重新上传。
- **测试**：`tests/test_device_tokens.py` 新增 5 项（中文文件名标题上传读回、RFC 5987、GBK 回退、`fix_mojibake`、`init_db` 旧数据修复）；全量测试通过。

---

## 1.20.0 更新亮点（2026-12-29）

> 为「Apple Watch 点开就能录音」做的前置版本：先落地服务端**设备令牌**与后台管理，再用系统自带的**快捷指令**零成本验证（无需 Xcode、无需签名、不会 7 天过期）。

| 更新 | 说明 |
| --- | --- |
| 🔑 **设备令牌（Bearer）** | 为非浏览器客户端（Apple Watch 快捷指令 / 脚本）提供 API 令牌：`Authorization: Bearer fnm_…` 调用外部入口上传录音，自动走现有转写 → 声纹 → 纪要；令牌只显示一次、库里只存 SHA-256，可设有效期、可随时吊销 |
| ⌚ **Apple Watch 快捷指令方案** | 后台「账号管理」新增「设备令牌」区块，含生成 / 吊销与快捷指令配置步骤：`录制音频` → `获取 URL 内容`（POST 到 `https://你的域名/api/import/audio`，表单字段 `source=watch`、`file` 选录音，请求头带 `Authorization: Bearer …`） |
| 🛡 **最小权限** | 令牌 scope 仅限 `upload`（上传音频创建会议）与 `read`（读自己的会议与状态），**永不具备管理员权限**（即使所属账号是管理员），不能调用任何管理接口；Bearer 请求不依赖 Cookie 故跳过 CSRF / Origin，仍受按令牌限流、强制改密拦截与审计；账号停用 / 删除 / 管理员重置密码时自动吊销 |
| 🏷 **Apple Watch 来源标签** | 会议列表与详情的来源新增 `watch` → **Apple Watch**，一眼区分手表录音 |
| 🖥 **后台管理** | 设备令牌列表显示名称、所属账号、权限、最近使用时间/IP、有效期与状态，支持一键生成与吊销（仅管理员） |

> 详细配置步骤见下文 [Apple Watch 快捷指令与设备令牌](#apple-watch-快捷指令与设备令牌1200)。

---

## 1.19.1 修复（2026-12-28）

> 1.19.0 发布后的紧急小修：只影响经外部登录入口（如 Lucky 反代 HTTPS 域名）访问时的实时转写与删除操作；飞牛网关入口行为不变。

- **实时转写报「CSRF 校验失败」**：外部入口下实时音频分片（`POST /api/asr/live`，WorkBuddy / 本地 / Qwen 通道共用）此前用裸 `fetch` 上传、没有带 `X-CSRF-Token`，被外部入口的写操作守卫拦成 403，界面显示「WorkBuddy 识别中断：CSRF 校验失败…本次不再实时上屏」。现改为走统一 `api()` 封装自动携带令牌。
- **删除会议记录无提示失败**：`DELETE /api/meetings/<id>` 同样缺少 CSRF 令牌且未检查响应状态，外部入口下会被静默拒绝；现改为 `api()` 调用，失败会正确提示。
- **写操作自动补取令牌**：外部模式下页面刚打开、会话令牌尚未取到时，首次写请求会先自动补取 CSRF 令牌再发送。
- **Lucky 配置说明修正**：实测 Lucky 不会默认追加 `X-Forwarded-Proto`，需要在子规则「定制模式（高级设置）」开启「追加客户端协议头到指定Header」（Key 填 `X-Forwarded-Proto`），否则登录页会提示「请通过 HTTPS 访问登录入口」；同时建议开启「追加客户端IP到指定Header」（Key 填 `X-Real-IP`）。Docker bridge 模式下 Lucky 的后端地址推荐 `http://172.17.0.1:12771`。

---

## 1.19.0 更新亮点

> 这一版把登录方式从「只能用飞牛账号」扩展为「飞牛账号 + 自己的 HTTPS 域名账号密码登录」：后台新增**账号管理**，外部入口**默认关闭**，升级后现有飞牛网关登录与全部数据零影响。

| 更新 | 说明 |
| --- | --- |
| 🧑‍💼 **账号管理菜单** | 管理后台新增「账号管理」（仅管理员可见）。最上方开关控制是否**对外开放一个独立端口用于账号密码登录**（默认关闭且不监听），可配置端口、监听地址（127.0.0.1 / 0.0.0.0）与是否强制 HTTPS，保存即启停监听 |
| 🌐 **不依赖飞牛的 URL 登录** | 配合自己的 HTTPS 域名与反向代理（已针对 NAS Docker 内的 **Lucky** 给出配置步骤）使用；外部入口独立监听、只认会话 Cookie，**完全忽略 `X-Trim-*` 身份头**，并自动关闭本机回环免登录管理员（`LOCAL_DEBUG_ADMIN=on` 可恢复本机调试） |
| 🔗 **本地账号与 NAS 账号 1:1 关联** | 任意新增本地账号（用户名、显示名、管理员、初始密码自动生成 / 指定、首次登录强制改密、启用停用、重置密码、强制下线、解锁）；关联 NAS 账号后，外部登录生效 uid 与 NAS 账号一致，会议 / 声纹 / 腾讯会议等数据与权限天然互通；未关联账号使用 `ext:<id>` 独立命名空间；已有独立数据关联时提示数量并二次确认合并 |
| 🛡 **数据与登录安全** | scrypt 加盐慢哈希（未知用户也跑假哈希防枚举）、会话令牌 256bit 仅存 SHA-256、HttpOnly + SameSite=Lax + 按 HTTPS 加 Secure、登录/改密轮换会话、空闲 12h / 绝对 7 天过期、连续失败 5 次锁定 15 分钟并递增（管理员可解锁）、按 IP 滑动窗口限流、写操作强制 CSRF 令牌 + Origin/Referer 同源校验、关闭入口吊销全部外部会话、禁止删除 / 停用 / 降级最后一个管理员与当前登录账号、认证审计最多保留 5000 条且不含密码与令牌 |
| 🧾 **会话与审计可查** | 账号列表可查看活跃会话数、最近登录 IP 与时间；会话/审计弹窗展示活跃会话（IP、UA、最近活跃、到期，可强制下线）与最近认证记录（登录成功/失败、锁定、改密、关联变更、开关入口等） |
| 🔐 **登录页与退出** | 新增专用登录页 `login.html`：统一错误提示、锁定等待提示、首次登录/被重置后强制改密表单；外部会话登录后首页、工作台、管理后台顶栏显示账号与「退出登录」 |

> 外部账号默认与飞牛普通用户权限一致（管理员需在账号管理中显式勾选）；详细用法与 Lucky 配置见下文[外部账号密码登录与账号管理](#两者兼用外部账号密码登录与账号管理1190)，逐版本记录见 [CHANGELOG.md](CHANGELOG.md)。

---

## 1.18.0 更新亮点（历史）

> 这是 1.17.1 之后改动最多的一版：**WorkBuddy 与声纹模型都随安装包提供，装好后扫码登录即可使用**，不再需要另起中继 / 声纹容器，也不用先填腾讯云或大模型的 API 密钥。

| 更新 | 说明 |
| --- | --- |
| 🧩 **内置 WorkBuddy CLI** | 随包内置最小化 WorkBuddy CLI（`app/bin/wb-cli/`，约 19MB，复用应用中心 `nodejs_v22`）；默认 `WB_MODE=internal`，实时上屏、整段识别、AI 纪要、积分查询都走本机内置网关，不再需要中继地址与令牌 |
| 📱 **页面扫码登录** | 「参数配置 → WorkBuddy」直接展示登录二维码 + 链接并自动轮询结果；支持「切换登录 / 退出登录」，登录态自动续期，切换账号不再把旧登录态误报为成功 |
| 🎙 **整段识别带说话人分离** | 内置整段走 `wb-asr`（时间戳 + 说话人），可与声纹自动认人配合；并把云端返回的 `usage.credit` 记入 AI 调用（积分不折算人民币） |
| 🧬 **内置声纹模型** | 随包内置 sherpa-onnx + wespeaker（`app/bin/vp-engine/`，约 122MB），声纹认人新增「内置模型」并设为默认，与本地模型共用同一个本地声纹库，免部署 speech-lab |
| ⚙️ **参数配置改版** | 四类模型来源按常用顺序重排；WorkBuddy 隐藏「外部中继」选择与多余标题；「检测 WorkBuddy 通道 / 切换登录 / 退出登录 / 查询积分」四个按钮同一行并按用途区分颜色 |
| 🧭 **安装即用** | 安装向导只确认服务端口，不再要求填写任何 API 信息；默认全部走内置，需要切换来源时再到参数配置里填写对应参数 |
| 🎁 **每日积分任务** | 用内置 CLI 登录态每天 00:10 自动签到 + 派猫猫、05:00 补领奖（内置后台调度，服务晚启动会补跑当天）；支持手动「签到+派猫」「领奖」与最近 20 次执行记录（自动与手动都记录） |
| 🔔 **未登录提示** | 参数配置使用内置 WorkBuddy 但尚未登录时，应用首页（手机端与电脑端）和参数配置页顶部显示提示条并说明受影响的能力，管理员可一键定位到登录块；登录后自动消失 |
| 🛠 **修复** | 内置实时识别前台无文字；飞牛沙箱下声纹引擎 `sys.executable` 为空报 `Permission denied`；切换登录几秒后误报登录成功 |

> 外部中继（`WB_MODE=external`）仅作老部署兼容保留，新安装无需配置；完整逐版本记录见 [CHANGELOG.md](CHANGELOG.md)。

---

## 目录

- [1.23.0 更新亮点（2026-12-30）](#1230-更新亮点2026-12-30)
- [1.22.0 更新亮点（2026-12-29）](#1220-更新亮点2026-12-29)
- [1.21.0 更新亮点（2026-12-29）](#1210-更新亮点2026-12-29)
- [1.20.4 修复（2026-12-29）](#1204-修复2026-12-29)
- [1.20.3 安全加固（2026-12-29）](#1203-安全加固2026-12-29)
- [1.20.2 修复（2026-12-29）](#1202-修复2026-12-29)
- [1.20.1 修复（2026-12-29）](#1201-修复2026-12-29)
- [1.20.0 更新亮点（2026-12-29）](#1200-更新亮点2026-12-29)
- [1.19.1 修复（2026-12-28）](#1191-修复2026-12-28)
- [1.19.0 更新亮点](#1190-更新亮点)
- [1.18.0 更新亮点（历史）](#1180-更新亮点历史)
- [项目简介](#项目简介)
- [功能特性](#功能特性)
- [技术路线总览](#技术路线总览)
- [快速开始](#快速开始)
- [使用指南](#使用指南)
- [技术实现详解](#技术实现详解)
  - [1. 飞牛网关接入与身份隔离](#1-飞牛网关接入与身份隔离)
  - [2. 录音与识别链路](#2-录音与识别链路)
  - [3. 说话人分离、编号与合并](#3-说话人分离编号与合并)
  - [4. 声纹认人：双声纹库与多模版](#4-声纹认人双声纹库与多模版)
  - [5. AI 纪要：提示词与渲染](#5-ai-纪要提示词与渲染)
  - [6. 数据模型](#6-数据模型)
  - [7. 管理后台与 AI 调用统计](#7-管理后台与-ai-调用统计)
  - [8. 腾讯会议同步与多来源导入](#8-腾讯会议同步与多来源导入)
- [本地模型库 speech-lab](#本地模型库-speech-lab)
- [本地 WorkBuddy 通道 workbuddy-relay](#本地-workbuddy-通道-workbuddy-relay)
- [内置 WorkBuddy CLI 与内置声纹模型（1.18.0）](#内置-workbuddy-cli-与内置声纹模型1180)
- [两者兼用：外部账号密码登录与账号管理（1.19.0）](#两者兼用外部账号密码登录与账号管理1190)
- [配置项参考](#配置项参考)
- [API 概览](#api-概览)
- [目录结构](#目录结构)
- [已知限制与常见问题](#已知限制与常见问题)
- [更新日志](#更新日志)
- [开源许可与二次开发](#开源许可与二次开发)
- [免责声明](#免责声明)
- [致谢](#致谢)

---

## 项目简介

fn-meeting 是一个运行在 **飞牛 fnOS** 上的原生 FPK 应用：通过飞牛统一网关接入 NAS 登录态，
用手机或浏览器直接录音，结束（或导入音频）后自动完成
**语音识别 → 说话人分离 → 声纹认人 → 结构化纪要 → 归档检索** 全流程。

和「把音频丢给某个云端 SaaS」不同，这个项目的设计取向是 **本地优先、引擎可插拔**：

- **识别、声纹、纪要都可以选云端或本地**：1.18.0 起默认为**随应用打包的内置 WorkBuddy CLI**（扫码登录、免中继、整段带说话人分离）与**内置声纹模型**（sherpa-onnx + wespeaker，免装 speech-lab）；
  需要时也可切换腾讯云、通义千问 Qwen-Audio、NAS 本地的 `speech-lab`（流式 / 离线模型 + 声纹 + 分离）或 WorkBuddy 桌面客户端中继；
- **数据落在自己的 NAS**：SQLite + 本地录音文件，按 NAS 用户隔离，录音与声纹不出内网即可完成全流程；
- **后端零第三方依赖**：`app/bin/server.py`（入口）与 `app/bin/fnmeeting/` 包只用 Python 标准库（HTTP、SQLite、HMAC、多线程、ffmpeg 子进程），
  前端是原生 HTML/CSS/JS，没有构建步骤，方便在 NAS 上直接热修；
- **可观测**：每一次 ASR / 声纹 / 大模型调用都写入 `ai_calls` 流水，能看调用量、耗时、估算费用与失败原因。

> 项目从 1.0.0 迭代到 1.19.0，经历了「腾讯云单引擎 → 本地模型 → Qwen → WorkBuddy 中继 → 管理后台改版 → 安全加固 → 界面焕新（手机 H5 + 电脑 Web 双端）→ 内置化（内置 WorkBuddy CLI + 内置声纹模型）」
> 多轮演进。这份 README 描述的是 **1.23.0 的完整形态与技术路线**，历史细节见 [更新日志](#更新日志) 与 `manifest`。

---

## 功能特性

### 录制与转写

- **网页 / 手机录音**：同源 HTTPS（飞牛网关证书），iPhone 可直接调麦克风；录音时每 15 秒上传分片落盘，
  结束后 ffmpeg 合并为整段音频统一识别。
- **实时上屏**：边录边出字（腾讯云 v3 WebSocket / 本地流式 / Qwen 流式 / WorkBuddy 实时），可总开关。
- **多引擎识别**：实时与整段识别可分别选择来源：

  | 来源 | 实时上屏 | 整段识别 | 说话人分离 | 费用 |
  | --- | --- | --- | --- | --- |
  | 腾讯云 | v3 WebSocket | 录音文件识别 V3 `bigmodel` | ✅ | 按量计费 |
  | 本地模型 `speech-lab` | sherpa-onnx 流式 | 分离 + Silero VAD + 离线 paraformer | ✅ | 0 |
  | 通义千问 Qwen-Audio | 流式代理 WS | 异步 filetrans | ✅ | 按 token 计费 |
  | **WorkBuddy 内置 CLI（默认）** | `cloud-asr-3` 实时 | `wb-asr`（时间戳 + 说话人分离） | ✅ | 0（登录账号积分池，整段记录积分消耗） |
  | WorkBuddy 外部中继（兼容） | `cloud-asr-3` 实时 | `/agenttool/v1/asr` 纯文本 | ❌ | 0（复用桌面端会话） |

- **静音检测**：ffmpeg 单次解码同时取峰值 / 均值 / 有声时长，全程无声不产生识别调用。
- **会议时长**：录音结束后以 ffmpeg 读取合并音频的真实时长写入 `meetings.duration`（浏览器计时仅作兜底：后台标签页的 `setInterval` 会被节流，不能当准数）。
- **长录音**：超 3MB 先转 16k 单声道低码率，仍超限再切片识别（腾讯云 15 分钟/片；WorkBuddy 80 秒/片、3 路并发）。

### 说话人与声纹

- **说话人分离**：整段识别自动分人，逐字稿按 `[m:ss.sss,m:ss.sss,spk:N] 文本` 落库。
- **编号归一化与合并**：`spk` 按首次出现顺序压成 `0..n-1`；被拆开的同一人可勾选合并，并自动重写纪要。
- **声纹认人（双库三来源）**：腾讯云声纹库 / 本地声纹库二选一，本地库可用「本地模型」（外部 speech-lab）或「内置模型」（随包打包 wespeaker，免部署）计算向量。每个登录账号独立一组，
  一个人可有多份**模版**；自动认人按最高分匹配，阈值可调（腾讯云默认 70，本地余弦×100 默认 55）。
- **人工入库规则**：只有「给新面孔起名」或「从声纹库选已有的人 / 预设姓名」才写入声纹，自动命中只留痕不加模版。
- **预设姓名**：后台声纹库可「新增姓名」，只登记姓名、不带声纹模版；会议详情里可直接选中它指定说话人（保存时正式注册模版），生成纪要时所有姓名也会带进提示词供 AI 纠错。
- **本地库无上限**：本地向量存 SQLite，每人可追加无限份模版；腾讯云保留每人 3 份、每组 20 个说话人 ID 的限制。
- **会议追溯**：后台可看每个人 / 每份模版命中过哪些会议、当时相似度，以及命中流水 `vp_matches`。

### 纪要与知识管理

- **AI 纪要**：五段式结构化纪要（会议概要 / 讨论要点 / 决议 / 待办与负责人 / 风险），
  支持云端 OpenAI 兼容接口（DeepSeek 等）或 WorkBuddy 中继（`deepseek-v4.1-flash`）。
- **纯文本兜底提示词**：逐字稿没有 `spk` 时间轴（文本导入、WorkBuddy 整段）时自动切换纯文本提示词；
- **声纹姓名参考**：生成纪要时把当前账号声纹库（含预设姓名）的姓名列表（最多 500 个）附加到提示词，要求 AI 把逐字稿中与名单同音 / 近音 / 字形相近的人名（含错别字）一律改成名单写法、全文统一，不保留错字也不加「（原文称…）」「（转写为…）」之类括号注释；
- **AI 编辑纪要**：编辑态输入一句修改指令（如「把“小明”改成“晓明”」），AI 只改写当前纪要文本，先展示红删绿增 diff，人工应用并保存后落盘；聊天 / 提问 / 跑偏输出会被拦截。
- **人工校对**：纪要 Markdown 与逐字稿均可在线编辑，标「已人工修改」；改名 / 合并后自动重写纪要。
- **多来源**：本系统录音、语音导入（m4a/mp3/wav/…）、文本导入、腾讯会议元宝纪要同步，统一列表与筛选。
- **回放与导出**：内嵌播放器支持 Range 拖动；录音、纪要 Markdown、逐字稿均可下载。

### 管理与运维

- **工作台 / 管理后台**（`/admin`）：首页右上角对所有登录用户可见；普通用户可使用「历史记录 / AI 调用 / 声纹库 / 腾讯会议」四个模块与只读的「参数配置」；历史记录与声纹库对所有角色（含管理员）都只展示本人记录；腾讯会议每个用户各自连接自己的账号并同步；管理员另有 AI 调用全部用户的统计与明细（可按用户筛选）、可编辑的参数配置、运行日志、积分查询与同步计划配置。
- **参数配置**：左侧「当前生效链路 + 配置分区」，右侧单分区编辑；模型来源带图标卡片选择，
  选中哪个来源只展开该来源参数；**保存后才刷新生效链路**；密钥留空不修改，永不回显明文。
- **运行日志页**：只读查看 `server.log` / `info.log` 末尾 300 行，按级别筛选、自动刷新、下载。
- **权限**：只信任飞牛网关注入的 `X-Trim-Userid / Username / Isadmin`。应用首页、历史记录与声纹库对所有角色（含管理员）都只展示本人的记录（含早期无归属记录）；声纹匹配只使用会议归属人自己的声纹库；
  普通用户只能看到自己的调用流水、声纹与同步记录，参数配置页为只读视图（模型卡与输入框锁定，保存/重新读取按钮隐藏），实时识别开关只读；
  管理员在工作台可看全部用户的 AI 调用统计与明细（可按用户筛选），并可改全局配置；腾讯会议页对所有角色都只展示自己账号的连接与同步记录。
  腾讯会议的连接授权、同步与回溯同样按登录用户各自进行（登录态与会话目录按用户隔离）。
  权限校验全部在服务端接口完成。

---

## 技术路线总览

### 系统架构

```mermaid
flowchart LR
  subgraph Client["浏览器 / 飞牛 App"]
    UI["index.html / web.html + app.css + app.js<br/>admin.html + admin.js<br/>report-md.js"]
  end

  subgraph Gateway["fnOS 统一网关"]
    GW["Unix Socket app.sock<br/>注入 X-Trim-Userid / Username / Isadmin"]
  end

  subgraph App["fn-meeting 应用进程（Python 标准库，随包内置模型）"]
    S["server.py + fnmeeting/<br/>路由 · 鉴权 · 业务 · 调度<br/>SQLite · 线程池 · ffmpeg"]
    WBC["内置 WorkBuddy CLI 网关<br/>wb_internal · node bin/codebuddy --serve"]
    VPE["内置声纹引擎<br/>vp-engine/sv_server.py · wespeaker"]
    DB[("data/fnm.db<br/>data/uploads/")]
  end

  subgraph Local["NAS 本地（可选 / 兼容）"]
    SL["speech-lab :8099<br/>sherpa-onnx 流式/离线 ASR<br/>声纹嵌入 · 说话人分离"]
    WB["workbuddy-client :23882<br/>workbuddy-relay<br/>→ 桌面端已登录会话"]
  end

  subgraph Cloud["云端服务（可选）"]
    TC["腾讯云<br/>ASR V3 · 声纹"]
    QW["通义千问<br/>Qwen-Audio-ASR"]
    LLM["OpenAI 兼容 LLM<br/>DeepSeek 等"]
  end

  UI -->|HTTPS| GW --> S
  S --> DB
  S --> WBC
  S --> VPE
  S -->|HTTP 内网（可选）| SL
  S -->|Bearer（旧部署）| WB
  S -->|HTTPS| TC
  S -->|HTTPS| QW
  S -->|HTTPS| LLM
```

### 一条录音的处理流水线

```mermaid
sequenceDiagram
  participant U as 浏览器
  participant S as server.py
  participant E as 识别引擎
  participant V as 声纹库
  participant L as 纪要模型

  U->>S: 录音分片（每 15s，只落盘 + 人声检测）
  U->>S: 结束录音
  S->>S: ffmpeg concat 合并 → 16k 单声道
  S->>S: 人声检测（静音则跳过）
  S->>E: 整段识别（带说话人分离）
  E-->>S: 逐字稿 [时间, spk:N]
  S->>V: 每个 spk 切片 → 1:N 声纹检索
  V-->>S: 命中姓名 / 分数 / 模版 ID
  S->>S: speaker_map + vp_matches 落库
  S->>L: 带说话人姓名的逐字稿 → 生成纪要
  L-->>S: 五段式 Markdown
  S-->>U: 详情页（逐字稿 / 纪要 / 录音回放）
```

### 设计取舍

| 决策 | 原因 |
| --- | --- |
| 后端只用 Python 标准库 | NAS 环境不装依赖也能跑；升级只需替换文件 |
| 前端原生 JS、无构建 | 通过网关子路径访问，改完即生效；避免 Node 工具链 |
| 飞牛统一网关 + Unix Socket | 网关注入身份头、HTTPS 由飞牛负责，应用不写登录逻辑，端口不暴露局域网 |
| 识别结果以「整段识别」为准 | 实时只负责上屏不写库；整段有说话人分离与时间轴，纪要更稳 |
| 声纹按登录账号分组 | 同一个人换项目不再重复注册，比对只查 1 组，账号间互不可见 |
| 外部调用全部记账 | 云厂商按量计费，流水能定位「哪场会花了多少钱」 |
| 本地模型独立容器 | 与 fn-meeting 进程隔离，CPU / 内存可单独限额，升级模型不重启应用 |
| 1.18.0 起内置 CLI 与 wespeaker 模型 | 装好扫码即用，省掉中继 / speech-lab 两套外部部署；CLI 复用系统 Node.js，模型仅在首次声纹调用时加载 |
| 内置整段走 wb-asr | 带时间戳与说话人分离，可直接配合声纹认人；旧外置中继的 `/agenttool/v1/asr` 仍只做纯文本兼容 |

---

## 快速开始

### 环境要求

- 飞牛 fnOS 1.1.3100 及以上（统一网关要求；manifest 中 `os_min_version=1.1.3100`），已启用应用中心与统一网关；
- 打包需要 `fnpack`（fnOS FPK 打包工具）；
- 内置 WorkBuddy CLI 需要 Node.js v22：`manifest` 已声明 `install_dep_apps=nodejs_v22`，安装时由应用中心自动安装 / 启用；
- 运行期无需额外 Python 包；长录音处理依赖包内自带的 `app/bin/ffmpeg`（x86_64 静态版，GPLv3）；
  内置 CLI（`app/bin/wb-cli/`）、内置声纹引擎与 wespeaker 模型（`app/bin/vp-engine/`）均已随包提供；
- 可选：Docker（仅在切换到「本地模型 / 外部中继」兼容方式时才需要部署 `speech-lab`、`workbuddy-client`）。

### 构建 FPK

```bash
cd fn-meeting
./pack.sh          # 产出 dist/fn-meeting-<version>.fpk（约 180MB：内置 ffmpeg / tmeet / 最小化 WorkBuddy CLI / wespeaker 声纹引擎与模型）
```

### 安装

在飞牛应用中心上传 fpk 安装；或使用 `fnos-cli`：

```bash
fnos-cli file upload '/vol2/1000/04_软件与工具' ./dist/fn-meeting-1.23.0.fpk --overwrite replace --yes

fnos-cli app install-fpk --remote-path '/vol2/1000/04_软件与工具/fn-meeting-1.23.0.fpk' \
  --volume-id 2 --data-volume-id 2 \
  --custom-parameters '[{"key":"APP_PORT","value":"12770"}]' --yes
```

> [!NOTE]
> 升级时若应用中心提示已安装（错误 `10236`），请先在应用中心卸载（**数据保留**）再安装新包；
> 包内刻意不带 `wizard/uninstall`，因此也可用 `fnos-cli app uninstall fn-meeting` 卸载。

### 首次配置

1. 浏览器打开 `https://{fnid}.fnos.net/app/fn-meeting/`（或飞牛 App 内打开）；
2. 首次安装向导只确认服务端口，**不再要求填写任何 API 信息**（默认使用随包内置的 WorkBuddy CLI 与内置声纹模型）；
   装好后在「右上角 → 管理后台 → 参数配置 → WorkBuddy」扫码登录即可使用，需要切换腾讯云 / 通义千问 / 本地模型 / 云端 API 时再到参数配置里填写对应密钥；
3. 在「参数配置」里选择识别来源、声纹来源、纪要来源，点「保存配置」即时生效，无需重启。

### 本地开发 / 调试

```bash
DATA_DIR=/tmp/fnm/data APP_VAR=/tmp/fnm CONFIG_FILE=/tmp/fnm/config.json \
APP_PORT=12770 WEBROOT=./app/web python3 app/bin/server.py
# 浏览器打开 http://127.0.0.1:12770/  （从本机直接访问即视为本地管理员，免登录）
```

接口测试与代码检查（均无需在项目里安装依赖）：

```bash
python3 -m unittest discover -s tests -v    # 在临时目录启动真实服务做接口测试
uvx ruff check .                             # 代码规范检查（配置见 ruff.toml）
```

---

## 使用指南

### 会议首页

首页按窗口宽度自动切换两套布局（同一份数据与逻辑，仅界面不同）：

- **手机端 H5**（窄屏，或任意尺寸加 `?h5=1`）：紧凑蓝色渐变头部 + 大圆角卡片，录音卡在上、历史会议在下。
- **电脑端 Web**（宽度 ≥1040px 自动跳转到 `web.html`）：左右分栏——左列上方为录音区、左列下方为实时转写，右列是历史会议记录。
- **录音**：填写标题 / 项目 / 级别，点开始录音；录音区有 20 段电平条与静音提示。
- **历史记录**：按项目、级别、来源筛选，并支持快捷时间段（今天、昨天、近 24 小时、近 7 天、近 30 天、本月、自定义起止时间）与关键字搜索；默认只显示最近 3 条（电脑端 5 条），底部「更多」可展开全部并收起，切换筛选自动收回。
- **详情**：电脑端为宽幅弹窗——顶部集中放会议标题（可直接修改）、项目/级别、保存修改、来源与时间、录音回放条和下载入口，下方左侧是会议纪要、右侧上方是说话人行（自绘复选框）、下方是逐字稿；手机端仍为单栏页面。支持录音回放、逐字稿与纪要编辑（含 AI 行内修改指令 + diff 预览）、说话人命名（输入新名字或从声纹库下拉选人 / 预设姓名）、合并说话人、重新识别声纹、重新生成纪要、下载、删除。
- **导入**：语音导入（音频文件走完整识别流程）、文本导入（贴入逐字稿 / 聊天记录直接生成纪要）；电脑端以居中弹层呈现。

### 管理后台

入口：首页右上角「管理后台」，或 `{网关前缀}/admin`。后台与电脑端首页统一视觉风格（半透明白色顶栏、蓝色渐变 Logo、带图标的胶囊分段导航、大圆角卡片与浅蓝渐变指标卡、统一的筛选输入框/按钮/表格样式）；普通用户（工作台）可用「历史记录 / AI 调用 / 参数配置（只读）/ 声纹库 / 腾讯会议」，数据范围自动收敛为本人；管理员可见全部页签（多出运行日志），历史记录与声纹库同样只展示本人记录，AI 调用可查看全部用户并按用户筛选。

| 页签 | 普通用户 | 管理员 | 作用 |
| --- | --- | --- | --- |
| 历史记录 | ✅ 仅本人 | ✅ 仅本人 | 概览统计 + 会议检索、详情、下载、删除、重新生成（不展示用户列） |
| AI 调用 | ✅ 仅本人 | ✅ 全部（可按用户筛选） | 调用量 / 估算费用 / 识别时长 / 失败率 / 每日趋势 / 费用最高的会议（关联实时标题、排除已删除）/ 明细（含用户列，已删除会议红字标识） |
| 参数配置 | 👁 只读 | ✅ 可编辑（仅飞牛 NAS 入口） | 实时上屏、整段识别、声纹认人、AI 纪要、费用估算单价；普通用户可查看，模型不可切换、操作与保存按钮隐藏；管理员经外部入口访问时同样只读，修改需通过飞牛 NAS 访问 |
| 声纹库 | ✅ 仅本人 | ✅ 仅本人 | 腾讯云 / 本地两个库，按人分组、展开模版、新增预设姓名、会议追溯、删除；检测服务与旧声纹迁移仅管理员 |
| 腾讯会议 | ✅ 本人账号 | ✅ 本人账号 + 全局同步计划 | 授权、手动 / 定时同步、历史回溯、断开、同步记录（仅自己账号）；同步计划仅管理员可改 |
| 运行日志 | ❌ | ✅ | `server.log` / `info.log` 查看、筛选、下载 |

### 声纹怎么用

1. 在「参数配置 → 声纹认人」选声纹来源（腾讯云 / 本地模型（speech-lab）/ 内置模型（随包打包 wespeaker，推荐，免额外部署）），保存；
2. （可选）到「声纹库」点对应库的「新增姓名」，先登记只有姓名、没有声纹模版的预设（如团队成员名单）；
3. 会议结束后，未命名说话人输入新名字，或从右侧下拉选一个已有的人 / 预设姓名，点「保存说话人」；
4. 保存时后端切出该说话人的音频并注册声纹，返回「入库了几份 / 跳过原因」；选的是预设姓名时，这一步就正式为该人注册模版；
5. 之后同账号的会议会自动认人并写名字；识别不准可在详情页「重新识别声纹」或后台删除旧模版。
6. 每次生成纪要（含「重新生成纪要」）时，声纹库里的姓名（含预设，最多 500 个）都会带进提示词，要求 AI 把同音 / 近音 / 字形相近的人名统一改成名单写法并在全文保持一致，不加「原文称…」之类的括号说明。

---

## 技术实现详解

### 1. 飞牛网关接入与身份隔离

飞牛有两套入口：端口服务（`port` + `type:url`）**不会注入身份头**，只有统一网关
（`gatewayPrefix` + `gatewaySocket`）会注入 `X-Trim-Userid / X-Trim-Username / X-Trim-Isadmin`。

- 进程同时监听 Unix Socket `${TRIM_APPDEST}/app.sock`（网关）与 `127.0.0.1:APP_PORT`（健康检查 / 排障）；
- 请求路径先剥离 `/app/fn-meeting` 前缀；入口不带结尾斜杠时 302 到带斜杠版本，保证相对资源不 404；
- 身份只取自网关 Header，不信任请求体或查询参数里的 uid；普通用户按 `owner_uid` 隔离（后台四个模块同样按本人收敛），管理员可看全部；
- 本地调试：TCP 入口只监听 `127.0.0.1`，因此**从本机直接连接**（无身份头）视为本地管理员；经 Unix Socket
  到达的请求（网关入口）没有身份头即为未登录，即使伪造 `Host: localhost` 也不会获得管理员身份；
- 除 `/api/health`、`/api/caps`、`/api/me` 外，所有接口都要求登录；未登录的请求在查询数据之前即被拒绝（401），
  因而无法探测某个会议是否存在；连接自检、运行日志等接口仅管理员可用；
- 实时录音推流按会话归属校验：签发票据时记录归属用户，其他用户不能向该会话推入音频或提前结束；
- 读取参数配置只返回密钥的尾号，任何接口都不下发密钥明文；
- 所有响应都带 `X-Content-Type-Options: nosniff` 与 `Referrer-Policy: same-origin`；不设置 `X-Frame-Options`，
  因为应用是由应用中心的页面内嵌（iframe）打开的。

### 2. 录音与识别链路

**录音阶段**：浏览器 `MediaRecorder` 每 15 秒上传一个分片（`/api/meetings/{id}/chunk`），
后端只落盘并做算法人声检测（1.11.3 起分片不再送识别，避免与整段识别重复计费）。
实时上屏由独立链路负责：浏览器抽 16k/16bit PCM，经服务端代理或票据直连推送。

**结束阶段**（`process_meeting`）：

1. ffmpeg `concat` 合并分片，必要时转 16k 单声道 24kbps；
2. 人声检测（峰值 ≤ -45dB / 有声 < 0.6s / 均值 ≤ -55dB 任一命中即静音）；
3. 按 `ASR_OFF_PROVIDER` 整段识别；
4. 按声纹来源自动认人（`auto_identify_speakers`）；
5. 用姓名替换逐字稿并生成纪要（`summarize_transcript`）；
6. 写库、记 `ai_calls`。

**四个识别引擎的实现要点**：

| 引擎 | 实时 | 整段 | 关键实现 |
| --- | --- | --- | --- |
| 腾讯云 | 浏览器连 `wss://asr.cloud-rtc.com/asr/v3`，后端只签 UserSig 票据；首帧 3 秒内必须发 `start` | 录音文件识别 V3 `bigmodel` + `speaker_diarization`；≤5MB 内联 Base64，超限压缩 / 切片 | 签名用 SDKAppID + SecretKey；SecretKey 不出后端 |
| 本地 `speech-lab` | 浏览器每 1s 把 PCM POST `/api/asr/live` → 后端转 `/api/live` | ffmpeg 解码 → `POST /api/sv/diarize`（默认 wespeaker，降噪 + 聚类）→ `POST /api/asr/offline`（Silero VAD 切句 + 离线 paraformer，按说话人切换点切句）→ 按时间重叠归并 | 分离失败退回全篇 `spk:0`；旧版 speech-lab 无离线接口时回退 60s 流式分片 |
| 通义千问 Qwen | 后端代理 DashScope 流式 WebSocket | 上传 → 提交 `filetrans` → 轮询 → 解析带 `spk` 的结果 | 说话人分离开关、语言提示；按 token 记账 |
| WorkBuddy 中继 | 中继 `/api/v1/asr/live/{start,push,end}` 连 `wss://www.workbuddy.cn/v2/audio/asr?model=cloud-asr-3` | 中继 `POST /api/v1/asr` 转发云端 `/agenttool/v1/asr`（multipart）；长音频按 80 秒切片、3 路并发、失败重试 1 次，按句末标点拆行 | 整段只返回纯文本，无时间戳 / 无说话人；单次上传上限 3MB（约 80 秒 16k WAV） |

> WorkBuddy 整段识别没有 `spk` 时间轴，因此选中后声纹认人整卡置灰、纪要自动改用纯文本提示词。

### 3. 说话人分离、编号与合并

- 逐字稿格式固定为 `[m:ss.sss,m:ss.sss,spk:N] 文本`，前后端、本地模型、腾讯会议导入共用；
- `renumber_speakers()` 按首次出现顺序把 `spk` 压成 `0..n-1`，长录音分段之间整体平移不撞号；
- 本地分离使用 UPGMA 平均连接聚类（默认 `merge=0.5`）避免远场低信噪比录音把多人并成一人，
  分离前用 ffmpeg `afftdn` 降噪，默认模型 `wespeaker`；
- 合并说话人（`POST /api/meetings/{id}/merge-speakers`）：改写逐字稿中的 `spk`、合并
  `speaker_map / spk_auto / vp_debug`、重排编号并触发纪要重写；
- 展示统一从「说话人1」起算（`spk + 1`），提示词与界面一致。

### 4. 声纹认人：双声纹库与多模版

**数据与分组**：

- `voiceprints` 表一行 = 一份模版或一条预设姓名（`provider` 为 `tencent` 或 `local`，`group_id` 按登录账号哈希生成 `u_…`，`preset=1` 表示后台「新增姓名」登记的纯姓名预设）；
- 同一姓名可有多份模版，1:N 比对时一起参与、取最高分；预设姓名没有 `voiceprint_id / embedding`，不参与比对；
- 删除模版时同步删云端声纹（本地库直接删行）；删掉最后一份后自动占位行与分组一起消失，但 `preset=1` 的预设姓名会保留为「仅姓名」状态；
- 预设姓名由管理员「声纹库 → 新增姓名」写入当前管理员账号名下（`POST /api/admin/speakers/add`），在会议详情「说话人」下拉里标注为「预设姓名」。

**自动认人**（`auto_identify_speakers`）：

1. 解析逐字稿得到每个 `spk`，用 `speaker_spans()` 合并连续发言区间（间隔 ≤1.2s 合并，丢弃 <3s），按长度降序取最多 3 段；
2. ffmpeg 切 16k 单声道 WAV（单段最长 20s）；
3. 腾讯云：`VoicePrintGroupVerify`（TopN=5，按阈值默认 70）；本地：`/api/sv/embed` 算向量，与库内 `provider='local'` 向量做余弦相似度 ×100（阈值默认 55）；
4. 命中写入 `speaker_map` 与 `spk_auto`，并在 `vp_matches` 留痕（会议、说话人、模版 ID、分数）；
5. 诊断信息落 `meetings.vp_debug`，详情页解释「未达阈值 / 未开通 / 无额度」等原因。

**人工入库**（`enroll_meeting_speakers`，保存说话人时同步执行）：

| 入口 | `mode` | 行为 |
| --- | --- | --- |
| 输入新名字 | `new` | 库里没有则建新分组；已有同名（含占位行）则追加模版，不会产生第二个同名组 |
| 下拉选已有的人 / 预设姓名 | `pick` | 给该人追加一份模版；预设姓名（`preset=1`）选中保存即正式注册第一份模版；名字若刚被删则跳过并提示 |

护栏：

- 同一场会议 + 同一个人只入一次（重复保存不重复计费）；
- 腾讯云：每人最多 `VP_MAX_TEMPLATES`（默认 3）份、每组最多 `VP_GROUP_CAP=20` 个说话人 ID；
- 本地库：**人数与份数均不设上限**（向量只占本地 SQLite 空间）；
- 自动命中不入库，只写流水。

**本地声纹模型**：由 `speech-lab` 的 `/api/sv/embed` 计算，默认 `wespeaker`（也可选 `campplus`、`eres2netv2`、`eres2net_large`），
输出归一化向量（float32）直接存 `voiceprints.embedding`。注册、比对、自动认人全部本地完成，零费用。

> 腾讯云注意：`VoicePrintEnroll` 开箱即用，但 `VoicePrintGroupVerify`（1:N）属于增值服务，
> 需在控制台开通「声纹识别 / 说话人识别」并购买资源包或开通后付费，否则会出现「库里有人但认不出」。
> 后台「检测声纹服务」会直接回显原始报错；探针结果缓存 7 天，避免重启反复计费。

### 5. AI 纪要：提示词与渲染

- 纪要来源二选一：`LLM_PROVIDER=workbuddy`（默认，内置 CLI 网关或外部中继 `/api/v1/llm/completions`，默认 `deepseek-v4.1-flash`）或
  `api`（OpenAI 兼容 `/chat/completions`，默认 DeepSeek）；
- 提示词区分三类逐字稿：带 `[m:ss,spk]` 时间轴、纯文本（文本导入 / WorkBuddy 整段）、腾讯会议元宝纪要；
- 生成纪要时 `with_vp_name_hint()` 会把该账号声纹库的全部姓名（含预设）追加为「声纹库姓名参考」，仅作同音 / 近音纠错参考，不替代 `speaker_map`，也不会让模型把没出现的人写进纪要；
- 输出为五段式 Markdown；前端 `report-md.js` 做结构化渲染（要点卡片、编号、分节、GFM 表格），
  并对元宝纪要那种「一、…1.…」无换行长文按序号 / 条 / 句拆层；
- 人工修改纪要或逐字稿后保存 `report_edited_at / transcript_edited_at`，AI 重写时清空人工标记；
- 逐字稿编辑按行号增量替换正文，时间戳一律保留（声纹切样本与回放定位依赖时间轴）。

**AI 编辑纪要**（1.16.0，方案 A 行内指令条）：

- 接口 `POST /api/meetings/{id}/ai-edit`，只接收 `{text, instruction}`：当前编辑框里的纪要文本 + 一条修改指令，只返回改写后的文本，不写库、不改其他字段；
- 四道防线：① 前端 + 后端 `guard_ai_edit_instruction()` 拦截聊天 / 提问类指令，不发模型；② 只传纪要文本与指令，不带逐字稿 / 说话人等其他数据；③ `AI_EDIT_PROMPT` 限定只能按指令改纪要并只输出 Markdown 正文；④ `validate_ai_edit_output()` 剥掉开场白 / 代码块后校验相似度（<55% 拦截）、长度（>1.8 倍 +120 字拦截）、表格行数，跑偏直接拒绝；
- 前端展示红删绿增 diff，人工点「应用到文本」才改文本框、点「保存纪要」才走既有 `update` 落盘，可撤销；
- 每次真实调用都通过 `llm_complete()` 记账（`kind=llm`、`action=纪要 AI 编辑`），与管理后台 AI 调用明细口径一致。

### 6. 数据模型

SQLite 数据库位于 `$TRIM_PKGVAR/data/fnm.db`，主要表：

| 表 | 用途 |
| --- | --- |
| `meetings` | 会议主表：标题、项目、级别、来源、`owner_uid`、录音文件、逐字稿、纪要、状态、`speaker_map`、`spk_auto`、`vp_debug`、`todos` 等 |
| `voiceprints` | 声纹模版：`owner_uid`、`name`、`provider`、`group_id`、`voiceprint_id`、`meeting_id`、`seconds`、`embedding` |
| `vp_matches` | 自动认人流水：会议、说话人、命中姓名、模版 ID、分数、时间 |
| `speakers` | 旧版声纹登记（已迁移，保留兼容） |
| `ai_calls` | 每次外部 AI 调用：能力、动作、来源、模型、会议、耗时、用量、费用、`credit`（WorkBuddy 云端返回的积分扣减）、成功 / 失败、原始报错 |
| `tmeet_sync` | 腾讯会议同步记录与去重（按用户隔离；会议号 + 纪要 ID） |
| `kv` | 键值状态：迁移标记、探针缓存、腾讯会议已授权用户列表、各用户回溯游标等 |

数据目录：

```
$TRIM_PKGVAR/data/
├── fnm.db               # SQLite
├── config.override.json # 管理后台保存的配置覆盖（0600）
├── uploads/             # 录音分片、合并后的音频
├── logs/                # server.log / info.log
└── tmeet/               # 腾讯会议 CLI 登录态与配置
    └── users/<用户目录>/ # 每个用户独立的登录态、配置与缓存（互不串号）
```

### 7. 管理后台与 AI 调用统计

- **记账**：`log_ai_call()` 统一写 `ai_calls`，失败只打日志不上抛，不影响主流程；
  会议归属通过线程级 `ai_bind(meeting_id)` 传递；
- **费用口径**：只是折算参考值，单价可在「参数配置 → 费用估算单价」调整，不重算历史流水：

  | 能力 | 用量口径 | 默认单价 |
  | --- | --- | --- |
  | 录音识别 | 音频秒数 | 1.5 元/小时 |
  | 声纹比对 | 调用次数 | 4.2 元/千次 |
  | 纪要 | 输入 / 输出 token | 输入 2 元/百万、输出 8 元/百万 |
  | Qwen 整段 / 实时 | 输入 / 输出 token | 0.8/2.7、6/4.5 元/百万 |

- **本地 / WorkBuddy 调用**照常留痕（`provider=local / workbuddy`，`cost=0`），用于统计与排障；
  WorkBuddy 整段识别的积分取云端任务结果里的 `usage.credit`，单独记入 `ai_calls.credit`
  （不折算人民币，后台「AI 调用」用量列显示为「X 积分」并计入积分合计）；纪要生成的 CLI 网关与实时识别目前没有积分字段，不记积分；
- **参数配置页**（1.15.0 改版）：左侧常驻「当前生效链路 + 配置分区」，右侧一次只编辑一个分区；
  模型来源为带图标的卡片按钮；未保存改动不影响生效链路；保存条位于右侧卡片下方；
- **运行日志**：`GET /api/admin/logs?file=server.log|info.log&lines=300`，仅管理员可访问。

### 8. 腾讯会议同步与多来源导入

- **腾讯会议**：内置官方 Linux CLI（`app/bin/tmeet`），每个登录用户各自在后台连接自己的腾讯会议账号，
  同步已结束会议的**元宝纪要**（无逐字稿与音频）；登录态、缓存、同步记录与回溯进度按用户隔离保存；
  access token 6 小时、refresh token 30 天自动续期；去重键「会议号 + 纪要 ID + 用户」；
  默认每天 21:00 给每个已连接用户各拉近 7 天（同步计划由管理员统一配置）；
  历史回溯按 30 天一段游标推进，撞到「20 篇/天/人」额度后次日自动从断点继续；
  升级时老的全局登录态自动迁移给原绑定用户，无需重新授权；
- **语音导入**：`POST /api/import/audio`，与录音走同一套 `process_meeting`（识别 → 声纹 → 纪要）；
- **文本导入**：`POST /api/import/text`，跳过识别直接存原文并生成纪要，使用独立纯文本提示词；
- 记录带 `source`（`record / audio / text / tmeet`）与 `source_ref`（会议号或来源备注），列表与后台均可按来源筛选。

---

## 本地模型库 speech-lab

`speech-lab` 是配套的 **本地语音模型容器**（默认 `http://<NAS>:8099`，`ASR_LOCAL_URL` 指向它），
一个容器同时提供流式识别、离线整段识别、声纹嵌入与说话人分离，全部基于 `sherpa-onnx`，
供 fn-meeting 在「本地模型」来源下调用，也提供独立评测接口。

### 能力与模型

| 能力 | 接口 | 模型 | 说明 |
| --- | --- | --- | --- |
| 流式识别（实时上屏） | `POST /api/live?sid=&model=`、`/api/live/end?sid=` | `zh-14m`、`paraformer`（在线） | 返回增量句子 `{lines, text}` |
| 离线整段识别 | `POST /api/asr/offline?model=&threads=&framed=1` | `paraformer-offline`（+ `silero_vad.onnx`） | VAD 切句、句级时间戳；`framed=1` 时 body 前带 JSON meta（说话人 turns），按说话人切换点切句 |
| 说话人分离 | `POST /api/sv/diarize?model=&threads=&merge=` | `wespeaker`（默认）、`campplus`、`eres2netv2`、`eres2net_large` | 子进程运行（`diarize_worker.py`），避免长任务持 GIL 卡住 uvicorn；先 `afftdn` 降噪，UPGMA 合并 |
| 声纹嵌入 | `POST /api/sv/embed?model=` | 同上（`models/sv/*.onnx`） | 输入 16k 单声道 PCM，返回 192 维归一化向量 |
| 模型清单 / 探活 | `GET /api/health`、`GET /api/sv/models` | — | 回显模型列表、线程数、CPU 预算 |
| 评测 | `GET /api/sv/db`、`POST /api/sv/eval?model=` | — | 只读挂载 fn-meeting 数据，做本地 vs 腾讯效果对照 |

模型目录结构（模型文件需自行下载后放入，不随代码仓库分发）：

```
speech-lab/
├── server.py            # FastAPI 入口：流式 / 离线识别 / 健康检查
├── sv.py                # 声纹嵌入、说话人分离、评测路由（/api/sv/*）
├── asr_worker.py        # 离线识别子进程（Silero VAD + 离线 paraformer）
├── diarize_worker.py    # 说话人分离子进程
├── cpu_guard.py         # CPU 预算守卫：sched_setaffinity 绑核 + 线程数收口
├── entrypoint.sh        # 首次启动离线安装 wheels，启动 uvicorn :8099
├── deploy.sh            # 一键上传并部署到 fnOS（fnos-cli）
├── wheels/              # 离线 Python wheel 包
└── models/
    ├── zh-14m/          # 流式 transducer（encoder/decoder/joiner int8 + tokens）
    ├── paraformer/      # 流式 paraformer（encoder/decoder int8 + tokens）
    ├── paraformer-offline/  # 离线 paraformer + silero_vad.onnx + tokens
    └── sv/              # 声纹 ONNX 模型（wespeaker / campplus / eres2net*）
```

### 部署

```bash
cd speech-lab
./deploy.sh              # 上传到 /vol2/@appdata/speech-lab，创建并启动 speech-lab 容器
# 可选：./deploy.sh --fresh
```

`deploy.sh` 做的事：

1. 通过 `fnos-cli` 上传代码、模型、wheels 到 `/vol2/@appdata/speech-lab`，并把属主改为容器 uid `959`；
2. 创建容器 `speech-lab`（镜像 `python:3.11-slim`，映射 `8099`，内存上限 4GB）；
3. 挂载 `/vol2/@appdata/fn-meeting/data` 到 `/fnm-data:ro`（仅评测读取，服务本身不依赖）；
4. 等待 `/api/health` 就绪并回显模型清单。

### 资源占用与性能（N150 实测）

- 资源预算：2 逻辑核 / 4GB 内存；fnOS 容器只支持 CPU shares，因此由 `cpu_guard.py` 用
  `sched_setaffinity` 把进程及所有子进程绑到 2 个核，并把 ORT / OpenBLAS / OMP 线程数收口为 `NUM_THREADS=2`；
- 流式识别：`zh-14m` RTF ≈ 0.03，`paraformer` RTF ≈ 0.19，首字约 0.65 秒；
- 说话人分离：子进程运行，约 0.2 倍音频时长量级；离线整段识别随后串行执行，可吃满 2 核；
- 整段链路内存峰值与音频长度相关，超长会议建议仍用云端或分段处理。

### 在 fn-meeting 中启用

| 配置项 | 建议值 | 说明 |
| --- | --- | --- |
| `ASR_LOCAL_URL` | `http://192.168.200.41:8099`（或容器内地址） | fn-meeting 与 speech-lab 的连通地址 |
| `ASR_RT_PROVIDER` / `ASR_OFF_PROVIDER` | `local` | 实时 / 整段分别可独立选择 |
| `ASR_LOCAL_MODEL` | `paraformer`（流式回退用） | 离线整段自动使用 `paraformer-offline` |
| `ASR_LOCAL_DIARIZE` / `ASR_LOCAL_DIARIZE_MODEL` | `1` / `wespeaker` | 关闭或失败时退回全篇 `spk:0` |
| `VP_PROVIDER` | `local` | 声纹切到本地库 |
| `VP_LOCAL_MODEL` | `wespeaker` | 本地声纹模型（`VP_PROVIDER=builtin` 时强制为 `wespeaker`） |
| `VP_LOCAL_THRESHOLD` | `55` | 余弦 ×100 阈值（对应 0.55） |

保存后可在「参数配置」点「检测本地识别服务 / 检测本地声纹服务」确认模型清单与可用性。

---

## 本地 WorkBuddy 通道 workbuddy-relay（1.18.0 起为兼容保留）

> [!NOTE]
> 1.18.0 起默认使用随包内置的 WorkBuddy CLI（[见下文](#内置-workbuddy-cli-与内置声纹模型1180)），**新安装不需要部署本中继**。
> 本节仅面向仍使用 `WB_MODE=external` 老部署或想复用远程桌面端会话的场景。

`workbuddy-relay` 是配套的 **Node.js 单文件中继**（无第三方依赖），部署在运行 WorkBuddy 桌面客户端的容器内，
把客户端的本地网关与云端能力封装成带 Bearer 鉴权的 HTTP 接口，供 fn-meeting 复用：

- **AI 纪要**：转发到桌面端本地网关的 `/api/v1/llm/completions`（默认 `deepseek-v4.1-flash`）；
- **语音识别**：云端 `cloud-asr-3` 实时接口与 `/agenttool/v1/asr` 整段接口；
- **积分任务**（可选）：Buddy 加油站签到 + Buddy 旅行派猫猫。

### 工作方式

```mermaid
flowchart LR
  F["fn-meeting<br/>server.py"] -->|Bearer RELAY_TOKEN<br/>:23882| R["relay.mjs<br/>容器 workbuddy-client 内"]
  R -->|本地网关 /api/v1/llm/completions| G["WorkBuddy 桌面端<br/>--serve 本地网关"]
  R -->|读 workbuddy-desktop.info<br/>AES-256-GCM 解密| S["桌面端登录会话<br/>自动续期"]
  R -->|HTTPS| C["WorkBuddy 云端<br/>/v2/audio/asr · /agenttool/v1/asr<br/>积分接口"]
  R --> R2["rewards.sh / 容器自动化"]
```

### 令牌来源：只读桌面端会话

1. 桌面端把登录会话写到容器内
   `/opt/wb/home/.local/share/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info`，
   内容为 `$wbEncrypted` 信封（AES-256-GCM）；
2. 中继通过 Electron 原生绑定拿静态密钥：
   `ELECTRON_RUN_AS_NODE=1 HOME=/opt/wb/home /opt/wb/app/workbuddy -e "process._linkedBinding('electron_browser_workbuddy_storage').loggerGet()"`，
   取出 `atRestSecretKey`（缓存 30 分钟）；
3. 以 `sha256(secretStr)` 为密钥、按固定 AAD 格式解密信封，得到 access / refresh token（必要时二次 JSON 解析）；
4. **中继绝不自行调 token/refresh**：桌面端自己会定时刷新并原子重写文件（refreshToken 会轮换），
   中继每次取令牌都重读文件（30 秒缓存），避免与桌面端轮换冲突；
5. 桌面端被登出或会话失效时，中继返回 401 并提示重新在远程桌面登录；旧托管文件
   `/opt/wb/state/asr-token.json` 仅作兜底，已不再使用。

### 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/asr/status` | 会话状态（脱敏：uid 尾号、昵称、到期时间、来源 `desktop-session`） |
| POST | `/api/v1/asr/token/refresh` | 强制重读桌面端会话（排障用） |
| POST | `/api/v1/asr` | 整段识别：请求体为音频（如 16k WAV），转发 `/agenttool/v1/asr`；上限 3MB，超限回 413 |
| POST | `/api/v1/asr/live/start` / `push?sid=` / `end?sid=` | 实时识别会话（推 16k PCM，回增量文字） |
| POST | `/api/v1/llm/completions` | 经本地网关生成纪要文本（`systemPrompt / userPrompt / model / temperature`） |
| GET | `/api/v1/rewards/status` | 积分账号与旅行状态 |
| GET | `/api/v1/rewards/credits` | 积分余额汇总（只读） |
| POST | `/api/v1/rewards/run` | 签到 + 派猫 / 领奖（幂等状态机） |
| * | `/api/...` | 其余请求带鉴权转发到同容器桌面端本地网关（含 SSE 流式） |

### 部署与配置

1. 在 NAS 上准备运行 WorkBuddy 桌面端的容器（如 `workbuddy-client`，含远程桌面与持久化目录）；
2. 把 `relay.mjs` 放到容器挂载目录（如 `/opt/wb/relay/relay.mjs`），设置环境变量：

   | 变量 | 说明 |
   | --- | --- |
   | `RELAY_PORT` | 监听端口，默认 `23882` |
   | `RELAY_TOKEN` | 必填，Bearer 令牌（与 fn-meeting 的 `WB_LLM_TOKEN` 一致） |
   | `WB_ASR_TOKEN_FILE` | 旧兜底令牌文件路径，默认 `/opt/wb/state/asr-token.json` |

3. 启动中继（如 `node /opt/wb/relay/relay.mjs`，由容器 entrypoint / compose 守护），映射 23882；
4. 通过远程桌面登录 WorkBuddy 账号（建议单独账号，避免影响个人主号），确认 `workbuddy-desktop.info` 已生成；
5. 验证：

   ```bash
   curl -s -H "Authorization: Bearer $RELAY_TOKEN" http://192.168.200.41:23882/api/v1/asr/status
   # 期望：ok=true, token_source="desktop-session", desktop_session.uid_tail=...
   ```

6. 在 fn-meeting「参数配置」中填写：

   | 配置项 | 示例 | 说明 |
   | --- | --- | --- |
   | `LLM_PROVIDER` | `workbuddy` | 纪要走 WorkBuddy |
   | `WB_LLM_BASE_URL` | `http://192.168.200.41:23882` | 中继地址（容器内可用 `http://127.0.0.1:23882`） |
   | `WB_LLM_TOKEN` | `<RELAY_TOKEN>` | 中继 Bearer 令牌，留空不修改 |
   | `WB_LLM_MODEL` | `deepseek-v4.1-flash` | 纪要模型 |
   | `ASR_RT_PROVIDER` / `ASR_OFF_PROVIDER` | `workbuddy` | 实时 / 整段识别走中继 |

   保存后可点「检测 WorkBuddy 通道」回显网关与语音识别令牌状态，点「查询积分」弹出历次积分查询记录弹窗（按查询时间倒序，含本次结果，点弹窗之外或按 Esc 关闭）。

7. **整段识别注意**：云端接口单次上传上限 3MB，fn-meeting 已自动按 80 秒切片（16k 单声道 WAV ≈ 2.56MB）、
   3 路并发并重试；中继对超限请求直接回 413。整段结果只有纯文本（无时间戳 / 无说话人分离），
   声纹自动认人会自动跳过，纪要走纯文本提示词。

### 容器内定时任务（可选）

`container-rewards.sh` 提供 `/opt/wb/state/rewards.sh [run|checkin|travel|status]`，通过中继的积分接口
完成「签到 + 派猫 / 领奖」，每次运行只做一个动作（到站→领奖；闲置→派去咖啡馆；旅行中不重复派）。
可在容器内的 WorkBuddy 客户端里创建每天 00:10（签到 + 派猫）与 05:00（补领奖）两条自动化任务，
任务由容器内调度器执行，结果写入 `/opt/wb/state/rewards-last.json`。该能力与会议功能相互独立，不需要可忽略。

> [!WARNING]
> WorkBuddy 相关能力依赖对桌面客户端行为的逆向 / 互操作，**并非官方开放 API**，详见 [免责声明](#免责声明)。

---

## 内置 WorkBuddy CLI 与内置声纹模型（1.18.0）

1.18.0 起，WorkBuddy 通道与 wespeaker 声纹模型都随安装包一起提供，减少对额外容器 / 外部服务的依赖：

### WorkBuddy：内置 CLI（默认与界面统一方式）

- **默认**：1.18.0 起新安装默认 `WB_MODE=internal`（内置 CLI）且识别/纪要默认走 WorkBuddy、声纹默认「内置模型」，安装后扫码登录即可用。
- **界面**：参数配置 → WorkBuddy 隐藏「外部中继」选择，统一显示为「内置 CLI（随应用打包 · 免中继地址与令牌）」；
  模型来源卡片顺序为：实时上屏 / 整段识别 = WorkBuddy → 本地模型 → 腾讯云 → Qwen，声纹认人 = 内置模型 → 本地模型 → 腾讯云，
  AI 纪要 = WorkBuddy → 本地大模型 → 云端 API。
- **外部中继（兼容老部署）**：`WB_MODE=external` 仅通过环境变量 / 旧配置保留，沿用原有逻辑，配置中继地址与令牌；整段识别为纯文本（无声纹认人）。
- **内置 CLI**：随包打包 `app/bin/wb-cli/`（最小化 WorkBuddy CLI，约 19MB；复用应用中心 `nodejs_v22`，不打 Node 运行时）。
  后端 `app/bin/fnmeeting/wb_internal/` 负责：
  - `cli_runtime.py`：以 `node bin/codebuddy --serve --port <随机端口> --host 127.0.0.1 --auth password` 拉起本机网关（`HOME=<DATA_DIR>/wb-cli`，
    端口与随机密码持久化在 `wb-cli/runtime.json`，0600），每 5 秒探活、异常退出按指数退避重启，应用收到 SIGTERM 时一并回收；
  - `auth.py`：登录态文件在 `<DATA_DIR>/wb-cli/.local/share/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info`，
    过期前自动调用官方刷新接口续期并原子写回；扫码登录走网关 `POST /api/v1/auth/account/login` 取登录地址（页面用 `qrcode.js` 渲染二维码 + 链接），
    每 2 秒轮询 `GET /api/v1/auth/account/status` 直到完成；
  - `asr_file.py`：整段识别走云端 `wb-asr`（上传 → 异步任务 → 轮询），输出带时间戳与说话人，转换为项目格式 `[m:ss.SSS,m:ss.SSS,spk:N] 文本`，
    因此内置模式整段可自动认人、提示词走带时间轴版本；
  - `asr_live.py`：实时上屏走 `wss://www.workbuddy.cn/v2/audio/asr?model=cloud-asr-3`（WebSocket 客户端在 `ws_client.py`）；
  - `gateway.py` / `credits.py` / `status.py` / `rewards.py`：纪要生成（网关 `/api/v1/llm/completions`）、积分查询、状态与连接检测、每日积分任务。
- **后台**：内置方式下参数配置不再要求中继地址/令牌，改为显示登录状态；「检测 WorkBuddy 通道」「切换登录 / 扫码登录」「退出登录」「查询积分」
  四个按钮同一行排列并用浅蓝 / 主色 / 浅红 / 浅绿区分。每次进入「参数配置」都会自动确认登录态（`GET /api/wb/login/status`）：
  已登录显示账号昵称、按钮变「切换登录」，未登录提示扫码、按钮为「扫码登录」（不设手动刷新按钮）。
  WorkBuddy 参数面板不再显示「WorkBuddy · 内置 CLI / 外部中继 · 当前选用」这行头部（已固定内置 CLI，无外部中继可选）。
  切换登录的轮询以登录态文件的令牌是否变化为准（`login_start` 记下发起时令牌指纹，`login_poll` 只有出现新令牌才算成功，
  本模块自动续期换出的令牌不算），避免已登录时点「切换登录」把旧登录态误报成登录成功。
- **未登录提示**：参数配置里实时上屏 / 整段识别 / AI 纪要任一使用内置 WorkBuddy 而尚未登录（或登录态过期无法续期、缺少内置 CLI / Node.js）时，
  应用首页（手机版与电脑版）及参数配置页顶部显示提示条，说明受影响的能力与原因；管理员可点「去扫码登录」跳到登录块，普通用户提示联系管理员；
  全部改用其他来源或已登录后自动消失（`GET /api/wb/notice`，只读、不含凭据，未登录也可调用）。
- **每日积分任务（自动）**：用内置 CLI 的登录态每天自动跑 Buddy 加油站签到 + Buddy 旅行派猫猫：00:10 签到 + 派猫、
  05:00 补领奖，服务晚启动错过时间会补跑当天，失败 30 分钟后重试；`WB_REWARDS_AUTO=off` 可关闭。
  状态写入 `<DATA_DIR>/wb-cli/rewards-state.json`（0600），后台登录区块下方显示最近一次结果；
  登录区块同时提供「签到+派猫」（传 `{"tasks":["checkin","travel"]}`）与「领奖」（传 `{"tasks":["travel"]}`，到站领取、空闲则派出）
  两个手动执行按钮，点击后弹出与积分查询同款的记录弹窗，按时间倒序展示最近 20 次执行记录（自动任务与手动执行都记录，
  标注「自动 / 手动」与成功 / 失败）；也可通过 `GET /api/wb/rewards/status`（只读，含 `history`）与 `POST /api/wb/rewards/run` 查看 / 触发。

### 声纹认人：内置模型

- **来源选择**：参数配置 → 声纹认人提供三张卡——腾讯云（账号级密钥）、本地模型（外部 `speech-lab`）、内置模型（随包打包 wespeaker）。
- **随包内容**：`app/bin/vp-engine/` 含 `sv_server.py`（纯标准库本机 HTTP 服务）、`models/sv/wespeaker_zh_cnceleb_resnet34_LM.onnx`（约 25MB）
  与 `pylib/`（Linux x86_64 的 `sherpa_onnx` + `numpy`，约 97MB），合计约 122MB。
- **运行方式**：`vp_builtin` 按「`VP_BUILTIN_PYTHON` → 当前进程的 `sys.executable` → PATH 里的 `python3.11` / `python3` → `/usr/bin`、`/usr/local/bin`」
  解析 Python 解释器（飞牛系统 3.11；沙箱里 `sys.executable` 可能为空，不能直接用）按需拉起 `sv_server.py`（随机端口存于 `<DATA_DIR>/vp-builtin/runtime.json`，
  日志 `<DATA_DIR>/logs/vp-builtin.log`），首次请求时加载模型；异常退出退避重启，应用退出时回收。
- **数据兼容**：内置模型的声纹向量写入同一个本地声纹库（DB 行 `provider=local`），与「本地模型」共用阈值 `VP_LOCAL_THRESHOLD`，
  在本地模型与内置模型之间切换不用重建声纹库。

---

---

## 两者兼用：外部账号密码登录与账号管理（1.19.0）

不想依赖飞牛账号体系、或想让没有飞牛账号的人使用会议助手时，可以在管理后台「**账号管理**」里开启外部登录入口，通过自己的 HTTPS 域名（反代）访问。

### 1. 两个入口，一套业务

| 入口 | 身份来源 | 特点 |
| --- | --- | --- |
| 飞牛网关 / 本机回环（现状） | `X-Trim-Userid / Username / Isadmin` 请求头 | 完全不受影响；外部入口启用后本机回环免登录管理员会自动关闭（防止反代误指 12770） |
| 外部监听端口（默认关闭） | 仅 `fnm_sid` 会话 Cookie | 独立 Handler（zone=external），**完全忽略 `X-Trim-*`**、禁用回环免登录；只认本地账号 |

- 新增表 `auth_accounts`（账号、scrypt 密码哈希、1:1 关联 uid、失败计数与锁定）、`auth_sessions`（会话哈希、CSRF 令牌、滑动/绝对过期）、`auth_audit`（认证审计）；旧库启动自动幂等建表，**零迁移**。
- 生效 uid 映射：已关联 NAS 账号 → 与被关联的 NAS uid 相同（`meetings` / `voiceprints` / `vp_matches` / `ai_calls` / `tmeet_sync` 全部天然互通）；未关联 → `ext:<账号ID>` 独立命名空间。管理员身份需在本地账号上**显式勾选**，不自动继承。
- 关联变更 / 禁用 / 删除 / 重置密码 / 管理员强制下线 / 关闭入口时吊销相关会话；已有独立数据的账号关联时，接口先返回 409 `needs_merge` 与数据数量，前端二次确认后带 `merge_data=true` 在事务中合并。

### 2. 用 NAS Docker 里的 Lucky 做 HTTPS 反向代理

1. 管理后台 →「账号管理」→「外部登录入口」：
   - 监听地址选 **`0.0.0.0`**（Lucky 在 Docker 容器里访问不到 NAS 的 `127.0.0.1`），端口例如 `12771`（不能与 `APP_PORT=12770` 相同）；
   - 保持勾选「仅允许 HTTPS 访问登录」；
   - 点开关 /「保存并应用」，状态徽标变为「监听中 · 0.0.0.0:12771」。
2. 登录 Lucky 后台 →「Web 服务」→ 添加反向代理规则：
   - 前端地址：你的 `https://会议域名`（开启 HTTPS 并选择证书）；
   - 后端地址：`http://172.17.0.1:12771`（Lucky 在 Docker bridge 模式时，`172.17.0.1` 是 NAS 主机在 docker0 上的网关地址，不受 NAS 局域网 IP 变化影响；也可填 `http://<NAS 局域网 IP>:12771`；**不要指向 12770**）；
   - 请求头（**必须**）：在子规则里切到「定制模式 / 高级设置」，开启 **「追加客户端协议头到指定Header」**，自定义 Header Key 填 `X-Forwarded-Proto` —— 实测 Lucky 默认**不会**自动带这个头，不开的话登录会提示「请通过 HTTPS 访问登录入口」；建议同时开启「追加客户端IP到指定Header」，Key 填 `X-Real-IP`，否则审计与限流只能看到 Lucky 容器 IP `172.17.0.5`。也可在自定义请求头里写 `proxy_set_header X-Forwarded-Proto https;`。
3. 在 NAS 防火墙中只放行 Lucky 所在 Docker 网段访问该外部端口，**不要**把端口直接映射到公网。
4. 打开 `https://会议域名/` 会自动跳转 `login.html`，用管理员创建的账号登录即可。若反代在另一台机器上（或 Lucky 用 host 网络），也可以把监听地址设为 `127.0.0.1`（仅本机）。
5. 关闭开关：立即停止监听并**吊销全部外部会话**（需要重新登录）；设置保存在数据库 `kv.auth_gateway`，重启应用后自动恢复监听（启动失败会在页面显示原因）。重开入口后需重新登录。

> 本应用不做 TLS，只监听内网/回环地址，由反代终止 TLS；`https_only` 时登录接口会拒绝未携带 HTTPS 标识的非回环请求。

### 3. 安全设计速览

| 类别 | 措施 |
| --- | --- |
| 密码 | 标准库 `hashlib.scrypt`（N=16384, r=8, p=1）加 16 字节随机盐，格式 `scrypt$n$r$p$salt$hash`；不存在用户也跑固定假哈希防时序枚举；统一返回「用户名或密码错误」；弱口令表 + 用户名相同禁止；密码绝不回显 / 写日志 |
| 会话 | 256bit `secrets.token_urlsafe(32)` Cookie（HttpOnly / SameSite=Lax / Path=/，HTTPS 时 Secure）；库中只存 SHA-256；空闲 12h 滑动续期（最多每 5 分钟写库）+ 绝对 7 天；登录与改密轮换令牌 |
| 防爆破 | 连续失败 5 次锁定 15 分钟 → 30 分钟 → 60 分钟，状态落库重启不丢；管理员可解锁；按 IP 滑动窗口：登录 20 次 / 10 分钟、认证接口 100 次 / 10 分钟；scrypt 并发信号量防内存打满 |
| CSRF / 跨站 | 外部入口所有 POST / DELETE 校验 `X-CSRF-Token` 且必须同源（`Origin` / `Referer` 域名与 `Host` 匹配，`Origin: null` 拒绝）；开启 `SameSite=Lax`；不开放 CORS；`Cache-Control: no-store` |
| 权限与防锁死 | 管理员接口后端 `_require_admin()`；禁止删除 / 停用 / 降级最后一个启用管理员；禁止停用 / 降级 / 删除当前登录账号；管理员可重置密码、强制下线、解锁 |
| 入口只读（1.20.3） | 参数配置与账号管理的写接口（配置保存、入口开关、账号增删改/重置/强制下线/解锁、设备令牌生成/吊销、WorkBuddy 扫码登录与积分任务）仅允许飞牛网关入口（`zone=gateway`）发起；外部入口即便是管理员会话也统一 `403 {"code":"nas_only"}` 并写审计 `nas_write_denied`，只读接口照常可用 |
| 审计 | 登录成功/失败、锁定、退出、改密、账号新增/更新/停用/删除、关联变更、强制下线、外部入口开关均写 `auth_audit`，保留最近 5000 条且不包含密码、哈希、令牌 |

### 4. 账号管理页签功能

- **外部登录入口卡片**：总开关、状态徽标（监听中地址 / 已关闭 / 启动失败）、端口与绑定地址、HTTPS 强制、「保存并应用」、Lucky 配置步骤与可复制说明；无可用账号时禁止开启。
- **本地账号列表**：用户名 / 显示名、角色徽标、关联 NAS 账号（名称 + uid 或「独立账号 ext:ID」）、数据量、状态（正常 / 已停用 / 已锁定 / 待改初始密码）、最近登录时间与 IP、活跃会话数。
- **新增 / 编辑弹窗**：用户名（创建后不可改）、显示名、初始密码（可随机生成，留空由后端生成并只显示一次）、管理员勾选、首次登录强制改密、关联 NAS 账号下拉（已占用项置灰，也支持手动输入 uid）；关联已有独立数据时弹窗确认合并数量。
- **操作**：编辑、重置密码（显示一次性临时密码）、启用/停用、强制下线、解锁、删除（未关联账号有数据时要求二次确认是否一并删除其会议/声纹/录音）、会话/审计弹窗（活跃会话与最近认证记录）。
- **只读限制（1.20.3）**：外部登录入口（外部端口 / Lucky 反代）下，即使账号是管理员，账号管理页也只读——外部入口开关、新增/编辑/停用/删除、重置密码、强制下线、解锁、设备令牌生成与吊销均不可操作（页面隐藏或禁用对应按钮与控件），仅可查看账号列表、令牌列表与「会话/审计」；需要修改时请通过飞牛 NAS 的应用入口进入管理后台。后端对上述写接口统一返回 `403 {"code":"nas_only"}`。

---

## Apple Watch 快捷指令与设备令牌（1.20.0）

目标：在 Apple Watch 上「点开（快捷指令）就能录音」，停止后自动上传到 fn-meeting，自动走现有转写 → 声纹 → 纪要流程。

### 服务端：设备令牌

- 表 `api_tokens`：只存令牌 SHA-256 与展示用前缀 `fnm_xxxxxxxx…`；明文 **只在生成时显示一次**，不写库、不写日志。
- 令牌格式 `fnm_<43 位随机串>`，放在 `Authorization: Bearer <token>` 请求头。
- **scope 白名单**（最小权限）：
  - `upload`：`POST /api/import/audio`、`POST /api/meetings`（上传音频创建会议）；
  - `read`：`GET /api/me`、`GET /api/caps`、`GET /api/meetings`、`GET /api/meetings/<id>`、`GET /media/<file>`、`GET /api/auth/session`；
  - 其余接口（任何 `/api/admin/*`、修改/删除会议、配置等）一律 `403 forbidden_scope`；设备令牌身份永远是普通身份，**不继承管理员权限**。
- 校验顺序：外部入口 → 解析 Bearer（无效/过期/吊销 → `401 invalid_token`）→ 按令牌限流（10 分钟 240 次 → `429`）→ scope 白名单 → 强制改密拦截 → 业务接口。
- 生命周期：账号停用 / 删除 / 管理员重置密码时自动吊销；可在后台随时手动吊销；`expires_days` 可选 0（永不过期）或 1~3650 天。
- 审计动作：`token_create` / `token_revoke` / `token_fail`（无效令牌）/ `token_denied`（scope 越权），均不含明文令牌。

### 后台操作

管理后台 →「账号管理」→「设备令牌 · Apple Watch 快捷指令」→「生成令牌」：选择所属账号（上传的会议记到该账号名下）、设备名称与有效期，生成后立即复制 `fnm_…` 令牌。令牌列表可查看最近使用时间与 IP，并随时吊销。

### Apple Watch 快捷指令配置（零签名）

1. iPhone「快捷指令」App 新建快捷指令，依次加入三个动作：
   - **录制音频**（watchOS 的「录制音频」动作；在手表上运行时会请求手表麦克风权限）；
   - **获取 URL 内容**：方法 `POST`，URL 填 `https://你的域名/api/import/audio`；请求体选「表单」，添加文本字段 `source` = `watch`，添加文件字段 `file` = 上一步录制的音频（若快捷指令里变量不好选，可先加「编码媒体」/直接选「录制的音频」）；请求头添加 `Authorization`，值为 `Bearer fnm_…`（令牌两处都只填值，不要多空格）；
   - （可选）**显示通知**，显示返回的会议 id。
2. 在 iPhone 快捷指令里点运行一次，先验证服务端链路（应返回 `{"id":"…","status":"pending"}`）。
3. 在 Apple Watch 的「快捷指令」App 里找到它运行，或把它添加到表盘复杂功能，实现「点开即录」。
4. **验收关键**：在手表上录一段说话并结束，回到会议列表查看：
   - 来源标签为 **Apple Watch**、时长正常 → 说明录音确实在手表本地执行，方案 B 成立；
   - 若录到的是 iPhone 环境或时长异常 → 说明 watchOS 把录音回落到了手机，方案 B 不达标，需要走原生 watchOS App 方案（见 `proposals/Apple Watch 录音应用可行性方案.md`）。

等价的 curl 自测（在电脑上验证令牌与上传链路）：

```bash
curl -X POST 'https://你的域名/api/import/audio' \
  -H 'Authorization: Bearer fnm_你的令牌' \
  -F 'source=watch' \
  -F 'title=手表录音测试' \
  -F 'file=@sample.m4a;type=audio/mp4'
```

> 局限（方案 B 实测阶段已知）：快捷指令无实时上屏（停止后统一识别）；息屏/垂腕后能否持续录音取决于 watchOS 对快捷指令录音动作的调度；错误提示弱（失败时界面只看到无响应或通知里的错误）。这些正是决定是否需要原生 App 的判据。

---

## 配置项参考

配置来源优先级：环境变量 / 安装向导 → `data/config.override.json`（管理后台保存，0600）→ 代码默认值。
后台保存后立即更新内存配置，无需重启；密钥字段留空表示不修改。

### 识别

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `RT_ENABLED` | `1` | 实时上屏总开关 |
| `ASR_RT_PROVIDER` / `ASR_OFF_PROVIDER` | `workbuddy` | 实时 / 整段来源：`workbuddy`（默认，内置 CLI）/ `tencent / local / qwen` |
| `WB_MODE` | `internal` | WorkBuddy 取用方式：`internal` 内置 CLI（默认，后台界面固定此方式、不显示外部中继选择；随包打包、扫码登录、免中继令牌，整段带说话人分离）/ `external` 外部中继（仅兼容老部署，需环境变量或旧配置指定，需地址 + 令牌） |
| `TC_SDKAPPID` / `TC_SECRETKEY` | — | 腾讯云语音识别凭证（实时与录音识别共用） |
| `TC_ENGINE` / `TC_RT_ENGINE` | `bigmodel` | 腾讯云识别引擎 |
| `TC_LANGUAGE` | `zh` | 识别语言 |
| `ASR_LOCAL_URL` | `http://127.0.0.1:8099` | speech-lab 地址 |
| `ASR_LOCAL_MODEL` | `paraformer` | 本地流式模型（回退用） |
| `ASR_LOCAL_DIARIZE` / `ASR_LOCAL_DIARIZE_MODEL` | `1` / `wespeaker` | 本地说话人分离 |
| `QWEN_API_KEY` / `QWEN_BASE_URL` | — / `https://dashscope.aliyuncs.com` | 通义千问凭证与地址 |
| `QWEN_MODEL_OFF` / `QWEN_MODEL_RT` | `qwen-audio-3.1-asr-flash-filetrans` / `…-streaming` | Qwen 模型名 |
| `QWEN_DIARIZE` / `QWEN_LANGUAGE` | `1` / `zh` | Qwen 说话人分离与语言提示 |
| `WB_ASR_CHUNK_SECONDS`（环境变量） | `80` | WorkBuddy 整段切片秒数（硬顶 80） |
| `WB_ASR_PARALLEL`（常量） | `3` | WorkBuddy 整段并发数 |

### 声纹

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `VP_PROVIDER` | `builtin` | `builtin` 内置模型（默认，随包打包 wespeaker，共用本地库，模型固定 wespeaker）/ `local` 本地库（speech-lab）/ `tencent` 腾讯云 |
| `TC_API_SECRETID` / `TC_API_SECRETKEY` | — | 腾讯云账号级 API 密钥（声纹注册 / 比对） |
| `VP_THRESHOLD` | `70` | 腾讯云 1:N 阈值（0~100） |
| `VP_LOCAL_MODEL` | `wespeaker` | 本地声纹模型 |
| `VP_LOCAL_THRESHOLD` | `55` | 本地阈值（余弦 ×100） |
| `VP_MAX_TEMPLATES`（环境变量） | `3` | 仅腾讯云：每人最多模版数（本地库无上限） |
| `VP_GROUP_CAP`（常量） | `20` | 仅腾讯云：每组说话人 ID 上限 |

### 纪要与费用

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `LLM_PROVIDER` | `workbuddy` | `workbuddy`（默认，内置 CLI 网关或外部中继）/ `api` 云端 OpenAI 兼容 |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | `https://api.deepseek.com/v1` / `deepseek-chat` / — | 云端纪要 |
| `WB_LLM_BASE_URL` / `WB_LLM_TOKEN` / `WB_LLM_MODEL` | `http://127.0.0.1:23882` / — / `deepseek-v4.1-flash` | WorkBuddy 纪要（`WB_MODE=external` 用地址 + 令牌；`internal` 走内置 CLI 网关，地址/令牌不再需要，模型名仍生效） |
| `AI_PRICE_ASR_HOUR` | `1.5` | 录音识别（元/小时） |
| `AI_PRICE_VP_KCALL` | `4.2` | 声纹比对（元/千次） |
| `AI_PRICE_LLM_IN` / `AI_PRICE_LLM_OUT` | `2` / `8` | 纪要（元/百万 token） |
| `AI_PRICE_QWEN_OFF_IN/OUT`、`AI_PRICE_QWEN_RT_IN/OUT` | `0.8/2.7`、`6/4.5` | Qwen（元/百万 token） |

### 腾讯会议

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `TMEET_AUTO_SYNC` | `on` | 是否自动同步（全局开关，对所有已连接用户生效） |
| `TMEET_SYNC_HOUR` | `21` | 每天同步时刻（0~23） |
| `TMEET_SYNC_DAYS` | `7` | 每次自动同步最近天数（1~400） |

### 运行环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `APP_PORT` | `12770` | 本机回环监听端口（网关走 Unix Socket） |
| `DATA_DIR` / `APP_VAR` / `CONFIG_FILE` / `WEBROOT` | 由 `cmd/main` 注入 | 本地调试可覆盖 |

---

## API 概览

飞牛入口的接口挂在网关前缀（如 `/app/fn-meeting`）下，身份取自网关注入的 Header；
外部登录入口是独立端口（默认 12771，根路径），身份取自 `fnm_sid` 会话 Cookie，写操作需带 `X-CSRF-Token`；
1.20.0 起外部入口还接受设备令牌 `Authorization: Bearer fnm_…`（仅限 scope 白名单接口，不需要 CSRF）。

### 外部入口认证（`/api/auth/*`，仅外部端口有效，网关入口返回 404）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` | `{username,password}` 登录，成功下发 HttpOnly Cookie，返回账号信息、`csrf_token` 与 `must_change_password` |
| GET | `/api/auth/session` | 当前会话信息与 CSRF 令牌（未登录 `{authenticated:false}`） |
| POST | `/api/auth/password` | 已登录改密 `{old_password,new_password}`，成功后吊销旧会话并轮换 Cookie |
| POST | `/api/auth/logout` | 注销当前会话并清 Cookie |

### 账号管理（仅管理员，飞牛入口与外部管理员会话都可用）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET / POST | `/api/admin/auth-gateway` | 读取 / 更新外部登录入口设置 `{enabled,port,bind,https_only}`，POST 立即启停监听（关闭会吊销全部外部会话） |
| GET | `/api/admin/accounts` | 本地账号列表（含关联信息、数据量、会话数、锁定状态，不含密码哈希） |
| GET | `/api/admin/accounts/nas-users` | 可关联的 NAS 账号候选（uid + 名称 + 占用账号） |
| POST | `/api/admin/accounts/create` | 新建账号（可为空密码自动生成一次性初始密码） |
| POST | `/api/admin/accounts/update` | 改显示名 / 角色 / 启停 / 关联 uid（`merge_data:true` 确认合并独立数据）/ 强制改密标记 |
| POST | `/api/admin/accounts/password` | 重置密码（返回一次性临时密码，吊销该账号全部会话） |
| POST | `/api/admin/accounts/delete` | 删除账号（未关联账号有数据时需带 `delete_data:true` 二次确认） |
| POST | `/api/admin/accounts/revoke` / `unlock` | 强制下线某账号全部会话 / 解除登录锁定 |
| GET | `/api/admin/accounts/sessions` | 活跃会话与最近认证审计（可按 `account_id` 过滤，绝不返回令牌全文/密码） |
| GET | `/api/admin/tokens` | 设备令牌列表（名称、所属账号、scope、最近使用、有效期、是否吊销；不含令牌与哈希） |
| POST | `/api/admin/tokens/create` | 生成设备令牌 `{account_id,name?,scopes?,expires_days?}`，明文 `token` 只在响应里返回一次 |
| POST | `/api/admin/tokens/revoke` | 吊销设备令牌 `{id}`（立即失效） |

### 用户侧（节选）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/me` / `/api/caps` | 当前用户、能力与配置开关 |
| GET / POST | `/api/meetings` | 会议列表 / 新建录音 |
| POST | `/api/meetings/{id}/chunk` | 上传录音分片（落盘 + 人声检测） |
| POST | `/api/meetings/{id}/finish` | 结束录音并触发处理（或重跑） |
| GET / POST | `/api/meetings/{id}` / `…/update` | 详情 / 改标题、说话人、纪要、逐字稿 |
| POST | `/api/meetings/{id}/merge-speakers` | 合并说话人 / 整理编号 |
| POST | `/api/meetings/{id}/ai-edit` | 纪要 AI 编辑：只按指令改写传入的纪要文本，返回 diff 用新文本（不写库） |
| GET | `/api/sources` | 来源字典（来源值、显示名、图标与可选图标列表） |
| POST | `/api/admin/sources` | 管理员保存来源字典（仅 NAS 入口可写） |
| GET | `/api/meetings/{id}/versions` | 纪要版本记录列表（版本号、来源、修改人、时间、字数、预览） |
| GET | `/api/meetings/{id}/versions/{n}` | 某个历史版本的纪要正文 |
| POST | `/api/meetings/{id}/versions/{n}/revert` | 回退纪要到指定版本（追加新版本，可再回退） |
| POST | `/api/meetings/{id}/vp-retry` | 重新识别声纹 |
| POST | `/api/meetings/{id}/regenerate` | 重新生成纪要 |
| GET | `/api/asr/ticket` | 签发实时识别票据 / 会话（按来源） |
| POST | `/api/asr/live`、`/api/asr/live/end` | 本地 / WorkBuddy 实时识别代理 |
| GET | `/api/speaker-groups` | 声纹库下拉（当前账号、当前来源） |
| POST | `/api/import/audio`、`/api/import/text` | 语音 / 文本导入 |
| GET | `/media/{file}` | 录音回放（Range）/ 下载 |

### 工作台 / 管理后台（`/api/admin/*`，登录用户可用，按角色收敛数据范围）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/overview` / `/meetings` | 概览 / 会议检索（普通用户仅本人 + 无归属历史记录） |
| GET | `/speakers` / `/speakers/trace` | 声纹库分组列表 / 会议追溯（普通用户仅本人声纹与本人会议） |
| POST | `/speakers/add` / `/speakers/delete` | 新增预设姓名（无声纹模版）/ 删除单份模版或整组（普通用户只能操作自己名下的记录） |
| POST | `/vp-probe` / `/vp-migrate` | 声纹服务自检 / 旧声纹迁移（**仅管理员**） |
| GET | `/ai-stats` / `/ai-calls` / `/ai-calls/titles` | AI 调用统计 / 明细 / 会议标题下拉（普通用户仅本人调用） |
| GET | `/logs` | 运行日志（只读，**仅管理员**） |
| GET / POST | `/api/config` | 读取（脱敏）/ 保存配置（保存**仅管理员**） |
| GET / POST | `/api/tmeet/*` | 状态、登录状态、记录、授权、同步、回溯、断开；均以当前登录用户身份进行，数据按用户隔离（管理员可看全部同步记录） |
| POST | `/api/asr/wb/check`、`/api/asr/wb/credits` | WorkBuddy 通道检测 / 积分查询（**仅管理员**，返回本次结果 + 历史记录，最多 30 条） |
| GET / POST | `/api/wb/login/status`、`/api/wb/login/start`、`/api/wb/login/poll`、`/api/wb/logout` | 内置 CLI 登录态确认（只读）/ 取扫码登录地址 / 轮询登录结果 / 退出登录（**仅管理员**） |
| GET | `/api/wb/notice` | 使用内置 WorkBuddy 却未登录时的首页 / 参数配置页顶部提示（只读、不含凭据） |
| GET / POST | `/api/wb/rewards/status`、`/api/wb/rewards/run` | 每日积分任务状态（只读）/ 立即执行一次签到或派猫（**仅管理员**） |

---

## 目录结构

```
fn-meeting/
├── manifest                 # FPK 元信息：版本、入口、权限、changelog
├── ICON.PNG / ICON_256.PNG  # 图标
├── pack.sh                  # 干净目录打包 fpk
├── build_icons.py           # 图标生成脚本
├── app/
│   ├── bin/
│   │   ├── server.py        # 后端入口（薄启动器，业务在 fnmeeting/ 包）
│   │   ├── fnmeeting/       # 后端模块：配置/数据库/识别/声纹/腾讯会议/HTTP 路由（api_*）
│   │   │   ├── wb_internal/ # 内置 WorkBuddy CLI：网关生命周期、登录态/扫码登录、LLM/整段/实时 WS/积分/每日积分任务/状态
│   │   │   └── vp_builtin/  # 内置声纹引擎守护（按需拉起 vp-engine/sv_server.py）
│   │   ├── wb-cli/         # 最小化 WorkBuddy CLI（随包，约 19MB；运行依赖应用中心 nodejs_v22）
│   │   ├── vp-engine/      # 内置声纹引擎：sv_server.py + models/sv/wespeaker*.onnx + pylib（numpy/sherpa_onnx）
│   │   ├── ffmpeg           # 静态 ffmpeg（x86_64，音频解码/合并/切片）
│   │   ├── FFMPEG-GPLv3.txt # ffmpeg 许可证
│   │   └── tmeet            # 腾讯会议官方 Linux CLI
│   ├── web/
│   │   ├── index.html             # 手机端（H5）会议首页
│   │   ├── web.html               # 电脑端（Web）会议首页：左录音/实时转写，右历史会议
│   │   ├── app.css                # 首页与桌面端共享样式
│   │   ├── app.js                 # 首页逻辑：录音、实时上屏、历史、详情（H5/Web 共用）
│   │   ├── admin.html/admin.js    # 管理后台：概览、AI 调用、参数、声纹库、腾讯会议、日志
│   │   ├── report-md.js           # 纪要渲染（首页与后台共用）
│   │   ├── qrcode.js              # 二维码生成（内置 CLI 扫码登录用，MIT）
│   │   └── *.png / *.svg          # 厂商图标与前端资源
│   └── ui/config            # gatewayPrefix + gatewaySocket 入口
├── cmd/                     # main / install / upgrade / uninstall / config 生命周期脚本
├── config/
│   ├── privilege            # run-as: package，专用用户 fnmeeting
│   └── resource             # 资源声明（空）
├── wizard/                  # install / config / upgrade 安装向导
└── tools/tmeet-sync.py      # 腾讯会议同步辅助脚本

（配套仓库外组件，部署在 NAS 容器中）
speech-lab/                  # 本地语音模型库：ASR + 声纹 + 说话人分离
workbuddy-relay/             # WorkBuddy 桌面端中继：LLM / ASR / 积分
```

---

## 已知限制与常见问题

- **升级**：应用中心直接覆盖安装可能报 `10236`，需先卸载（数据保留）再安装；纯代码改动可热替换 `server.py` / `web/*` 后重启应用。
- **实时转写没有说话人**：腾讯云实时接口不返回 `speaker_id`，说话人分离只在整段识别结果里。
- **WorkBuddy 整段识别**：`WB_MODE=external`（外部中继）时只有纯文本，无时间戳、无说话人分离，单次上传 3MB 上限（自动按 80 秒切片）；
  需要说话人 / 声纹时请用「内置 CLI」方式（整段 wb-asr 带时间戳与说话人分离），或腾讯云、本地模型、Qwen。
- **内置 CLI 登录**：内置方式需要先在「参数配置 → WorkBuddy」扫码登录 WorkBuddy 账号（登录态存在应用数据目录并自动续期）；登录失效时实时上屏、整段识别、纪要与积分都会报「内置 WorkBuddy CLI 未登录」，重新扫码即可；需要应用中心已安装 `nodejs_v22`（manifest 已声明依赖，安装时自动装/启用）。
- **内置声纹模型**：随包打包的是 Linux x86_64 的 sherpa-onnx + wespeaker 模型，仅支持 wespeaker 一个模型；首次识别会花一两秒加载模型，检测失败可查看 `logs/vp-builtin.log`。
- **腾讯云声纹**：`VoicePrintEnroll` 可用不代表 1:N 比对可用，后者需单独开通并购买资源包 / 后付费。
- **本地模型**：说话人分离与离线识别串行执行，超长会议耗时较长；模型文件需自行下载放入 `models/`。
- **声纹对短发言不敏感**：某人只说一两句、切不出 3 秒干净音频时不会自动认出，需要手动选人或补模版。
- **腾讯会议**：只同步元宝纪要，没有逐字稿与音频，不能用「重新生成纪要」再加工；额度 20 篇/天/人。
- **浏览器后台挂起**：手机 WebView 切后台可能挂起 WebSocket，回前台后实时断流，但录音与整段识别不受影响。
- **语音导入**：大文件上传不支持断点续传（`MAX_BODY_BYTES` 默认 256MB）。
- **数据与隐私**：录音、逐字稿、声纹均保存在 NAS 本地；若启用云端引擎或 WorkBuddy 通道，相应音频 / 文本会发送到对应服务，请自行评估合规要求。

---

## 更新日志

完整逐版本 changelog 已归档到 [`CHANGELOG.md`](CHANGELOG.md)（1.0.0 → 1.20.2）；`manifest` 中只保留最近几个版本用于应用商店展示。主要里程碑：

| 版本 | 里程碑 |
| --- | --- |
| 1.0.x | 飞牛网关接入、录音识别、实时转写、AI 纪要、声纹认人基础版 |
| 1.3.x | 管理后台、AI 调用流水、声纹自检与诊断、说话人合并与编号归一化 |
| 1.4.0 | AI 调用统计页与费用估算 |
| 1.5.0 | 声纹改为按登录账号存、启动自动迁移 |
| 1.6.x | 腾讯会议元宝纪要同步（内置官方 CLI） |
| 1.7.x | 语音 / 文本导入、来源标识、静音不扣费、实时开关 |
| 1.8.x | 声纹多模版、模版追加与声纹库重构 |
| 1.9.0 | 声纹入库只认人工动作、`vp_matches` 流水、会议追溯 |
| 1.10.x | 纪要 / 逐字稿人工校对、腾讯会议整年回溯、纪要排版还原 |
| 1.11.x | 本地模型 speech-lab（流式 / 离线 / 分离 / 声纹）、取消分片识别、声纹库按来源分库 |
| 1.12.0 | 通义千问 Qwen-Audio 识别来源 |
| 1.13.0 | 纪要来源切换（云端 API / WorkBuddy） |
| 1.14.x | WorkBuddy 实时与整段识别、积分查询、502 修复（80 秒切片） |
| 1.15.0 | 管理后台改版：参数配置按分区重排、模型图标卡片、生效链路仅保存后刷新、新增运行日志页 |
| 1.15.1 | 本地声纹库取消每人 3 份模版上限（仅腾讯云保留 3 份 / 组 20 人限制） |
| 1.15.2 | 上架应用中心：重写应用介绍与更新说明（补充开源仓库地址、精简历史更新说明） |
| 1.15.3 | 纪要 Markdown 表格渲染（待办事项表格化）；AI 调用明细 token 单位文案修正 |
| 1.16.0 | 纪要 AI 编辑（行内指令条 + diff 预览 + 越权拦截）；声纹库新增预设姓名（无声纹模版）与纪要提示词姓名参考 |
| 1.16.1 | 录音时长以音频实测为准 + 历史记录回填；后台表格操作列固定右侧，窄屏不再裁掉按钮 |
| 1.16.2 | 后台「查询积分」改为弹窗展示历次查询记录（按时间倒序，最多 30 条，点击弹窗外关闭） |
| 1.16.3 | 修复编辑纪要后切换其他记录卡在「加载中…」；AI 编辑示例改为「把“小明”改成“晓明”」 |
| 1.16.4 | 按应用中心审核要求，`os_min_version` 提高到 1.1.3100（统一网关要求） |
| 1.16.5 | 普通用户开放后台「历史记录 / AI 调用 / 声纹库 / 腾讯会议」与只读「参数配置」；历史记录、声纹库对所有角色（含管理员）只展示本人记录，声纹匹配只用本人声纹库；历史记录页精简概览并隐藏用户列；AI 调用「费用最高的会议」关联实时标题且不展示已删除会议、移除「最近的失败」，调用明细新增用户列/用户筛选（仅管理员可见）/已删除会议红字标识，时间条件默认本月并显示查询总费用；AI 调用页暂时隐藏「按能力分布 / 按动作分布 / 每日调用趋势 / 费用最高的会议」四个统计区块；后台用户显示改用登录名（修复回退成数字账号的问题）；首页与腾讯会议页只展示本人记录；普通用户首页右上角可进管理后台；腾讯会议支持每个用户各自连接自己的腾讯账号并同步；实时识别开关只读；页签栏固定顶部 |
| 1.16.6 | 安全加固：未登录访问所有业务接口一律拒绝且不能探测会议是否存在；实时录音推流按会话归属校验；连接自检类接口仅管理员可用；参数配置不再下发明文密钥标识；实时识别票据有效期缩短为 4 小时；经网关伪造 `Host: localhost` 不再获得管理员身份；补充安全响应头。工程规范：接口改为路由表分发，新增接口自动化测试（`tests/`）与 ruff 代码检查（`ruff.toml`），安装包统一输出到 `dist/` |
| 1.17.0 | 安全加固（1.16.6 的说明合并至 1.17.0），版本号升至 1.17.0 |
| 1.17.1 | 界面焕新：手机端 H5 首页按清爽轻量风格重做（紧凑蓝色渐变头部、大圆角卡片、胶囊开关、渐变按钮）；新增电脑端 Web 首页，宽屏自动切换（左录音+实时转写 / 右历史会议），`?h5=1` 可强制手机版；历史会议默认 3 条（桌面 5 条）+「更多」展开收起；筛选去标签并新增时间段筛选（快捷时间段 + 起止时间），后端 `/api/meetings` 向后兼容新增 `ts_from`/`ts_to`；电脑端会议详情改为宽幅弹窗（顶部信息与回放，左纪要、右说话人与逐字稿），修复说话人复选框选中不可见；管理后台六个菜单同步换用同一视觉风格 |
| 1.18.0 | 内置化与安装即用：随包内置最小化 WorkBuddy CLI（复用 nodejs_v22，扫码登录、免中继令牌，整段 wb-asr 带说话人分离与积分记录）与 wespeaker 声纹模型，默认均走内置、安装向导不再填写 API 信息；参数配置模型来源重排，WorkBuddy 隐藏外部中继选择与参数面板头部，检测 / 切换登录 / 退出登录 / 查询积分同一行并区分颜色；新增每日自动积分任务（00:10 签到 + 派猫，05:00 补领奖）及手动「签到+派猫」「领奖」按钮与执行记录（含自动任务）；使用内置 WorkBuddy 未登录时首页与参数配置页顶部提示扫码登录；修复内置实时识别无字、沙箱下声纹引擎 `sys.executable` 为空报 Permission denied、切换登录把旧登录态误报为成功等问题 |
| 1.19.0 | 账号管理与外部账号密码登录：后台新增「账号管理」页签，顶部开关控制对外独立端口（默认关闭不监听，支持 127.0.0.1 / 0.0.0.0 与 HTTPS 强制，适配 Lucky 反代）；任意新增本地账号（显示名 / 管理员 / 强制改密 / 启停 / 重置密码 / 强制下线 / 解锁 / 会话与审计），支持与飞牛 NAS 账号 1:1 关联实现数据与权限互通（未关联用 ext:ID 独立命名空间，已有独立数据关联时二次确认合并）；外部入口忽略 X-Trim-* 并禁用回环免登录管理员，scrypt 密码哈希、会话令牌只存哈希、登录失败锁定、IP 限流、CSRF + Origin 校验、关闭入口吊销全部会话、审计脱敏；新增登录页 login.html 与退出登录 |
| 1.19.1 | 修复外部登录入口（Lucky 反代）下实时转写音频分片与删除会议未带 CSRF 令牌被拒的问题（前端统一走 `api()` 自动携带 `X-CSRF-Token`，写前缺令牌自动补取） |
| 1.20.0 | 新增设备令牌（Bearer，scope 仅 upload/read，永不具备管理员权限，可吊销/设有效期，账号停用/删除/重置密码自动失效）供 Apple Watch 快捷指令 / 脚本上传录音；后台账号管理新增设备令牌区块与配置步骤，新增 Apple Watch 来源标签；含 1.19.1 修复 |
| 1.20.1 | 修复 Apple Watch 快捷指令 / 中文文件名上传录音的标题乱码（multipart 文件名字段按 UTF-8 解码 + RFC 5987 支持），升级启动时自动修复已有乱码标题 |
| 1.20.2 | 修复代改他人会议时声纹模版记到会议归属人而非操作者本人声纹库的问题；修复内置声纹模式占位记录 provider 标错导致本地声纹库不显示的问题 |

---

## 开源许可与二次开发

本项目采用 **自定义非商业开源许可（fn-meeting Non-Commercial License 1.0）**，全文见 [`LICENSE`](LICENSE)：

- ✅ **允许**：个人使用、学习研究、教学、非营利组织使用；修改源码、二次开发、分发副本；
- ❌ **禁止**：任何形式的商业用途（包括但不限于付费服务、商业产品集成、企业内部生产经营使用、
  以本项目为卖点接受付费定制 / 部署 / 培训），除非取得作者书面授权；
- 📌 **二次开发 / 分发要求**：
  1. 保留原始版权声明与 `LICENSE` 文件；
  2. 在项目 README、文档或关于页面中**显著注明原始项目仓库地址**
     <https://github.com/douxiaohao/fn-meeting>，并说明基于原始项目修改；
  3. 衍生作品须继续采用相同许可，不得改用其他更宽松的许可；
  4. 不得暗示原作者对衍生作品提供担保或背书。
- 第三方组件（如内置 ffmpeg，GPLv3，见 `app/bin/FFMPEG-GPLv3.txt`；腾讯会议 CLI；sherpa-onnx 模型等）
  遵循其各自许可，本许可不改变、不覆盖其条款。

商业授权、企业部署或定制需求请通过 GitHub Issues 联系作者。

---

## 免责声明

> [!CAUTION]
> 请在使用前仔细阅读以下内容。使用本项目即视为你已知悉并接受全部风险与责任。

1. **与官方无关**：本项目是个人独立开发的开源项目，与 **腾讯（腾讯云、腾讯会议、WorkBuddy）**、
   **阿里巴巴（通义千问）**、**飞牛（fnOS）** 等任何公司均无关联，未获得其授权、认可或背书。
2. **WorkBuddy 相关能力属于逆向 / 互操作实现**：
   - 1.18.0 起默认由随包内置的最小化 WorkBuddy CLI（`app/bin/wb-cli/`）在本机拉起网关，
     使用扫码登录后的账号登录态调用其本地网关与云端内部接口（如 `/v2/audio/asr`、`wb-asr`、
     `/api/v1/llm/completions`、积分与每日任务接口），登录态保存在应用数据目录 `data/wb-cli/` 并自动续期；
   - 兼容保留的外部中继方式（`WB_MODE=external`）仍通过读取 WorkBuddy 桌面客户端登录会话文件
     （AES-256-GCM 加密信封）复用桌面端能力；
   - 上述接口并非官方公开 API，可能随客户端版本更新随时变更、限流或失效，本项目不保证持续可用；
   - 使用前请自行确认是否符合 WorkBuddy 用户协议、服务条款及所在地区法律法规；
     因使用本功能导致的账号限制、封禁、数据丢失或其他损失，由使用者自行承担；
   - 请仅使用你本人合法拥有的账号与桌面端会话，不得用于批量注册、绕过计费或配额、恶意爬取等用途。
3. **第三方服务费用与条款**：启用腾讯云、通义千问、DeepSeek 等云端引擎时，产生的费用、发票、
   配额、数据出境与隐私责任均由使用者自行承担；本项目仅记录估算费用，**不代表云厂商账单**。
4. **AI 输出仅供参考**：语音识别、说话人识别、声纹匹配、AI 纪要均可能出错或遗漏，
   不得作为法律、医疗、财务等专业决策的唯一依据；重要会议请人工复核。
5. **数据与隐私**：录音、逐字稿、声纹等属于个人信息，部署者应确保取得参会者知情同意，
   按照《个人信息保护法》等要求妥善保管与访问控制；因部署不当造成的数据泄露由部署者负责。
6. **无担保**：本项目按「现状（AS IS）」提供，不提供任何明示或默示担保，作者不对使用或无法使用
   本项目造成的任何直接、间接损失承担责任。

---

## 致谢

- [飞牛 fnOS](https://www.fnnas.com/) —— 原生应用框架与统一网关
- [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) —— 本地流式 / 离线识别、声纹嵌入与说话人分离
- [FFmpeg](https://ffmpeg.org/) —— 音频解码、合并、切片与降噪
- [DeepSeek](https://www.deepseek.com/) / 通义千问 / 腾讯云 —— 提供可选云端能力
- 所有提出建议、反馈问题与参与测试的使用者

---

## 贡献与反馈

- 欢迎通过 GitHub Issues 提交 Bug、功能建议或技术讨论；
- 提交 Pull Request 前请确保：不包含密钥 / 个人数据、本地测试通过、涉及许可与署名的信息保持完整；
- 二次开发请遵守 [开源许可与二次开发](#开源许可与二次开发) 中的署名要求。

<div align="center">

**如果这个项目对你有帮助，欢迎点一个 ⭐ Star 支持一下。**

</div>
