# AI 会议助手 · 飞牛 fnOS 原生应用（fn-meeting）

把原来的 Docker 版会议助手改造成 fnOS 原生 FPK 应用：接入飞牛统一网关，复用 NAS 登录态，
通过 `https://{fnid}.fnos.net/app/fn-meeting/` 直接访问，iPhone 可正常调麦克风录音。

## 为什么用 gatewaySocket 而不是端口模式

飞牛有两套入口机制，差别很关键：

| 入口 | 配置 | 是否注入身份头 | 结论 |
|---|---|---|---|
| 端口服务 | `port` + `type:url` | **不会**，只有 `X-Trim-Host/Port/Source` | 显示「未识别用户」，做不了用户隔离 |
| 统一网关 | `gatewayPrefix` + `gatewaySocket` | 会注入 `X-Trim-Userid / Username / Isadmin` | 正确做法 |

本项目用 Unix Socket（`${TRIM_APPDEST}/app.sock`）接入统一网关，所以：

- HTTPS 由飞牛证书负责，不用折腾 Tailscale Funnel / 反代
- 登录由网关强制校验（未登录直接 `invalid token`），应用内不写登录逻辑
- 应用端口被防火墙挡住局域网直连，外部只能走网关，暴露面更小

实测（用一个临时探测应用验证后即卸载）：经网关访问时，应用收到的请求头包含
`X-Trim-Userid: 1000`、`X-Trim-Username: douxiaohao`、`X-Trim-Isadmin: true`。

## 目录结构

```
fn-meeting/
├── manifest                 # service_port=12770，desktop_applaunchname=fn-meeting.main
├── ICON.PNG / ICON_256.PNG  # 图标（build_icons.py 纯标准库生成）
├── pack.sh                  # 干净目录打包
├── build_icons.py
├── app/
│   ├── bin/server.py        # 后端：Python 标准库，无第三方依赖
│   ├── bin/ffmpeg           # 静态 ffmpeg（x86_64，用于长录音压缩/切片）
│   ├── bin/FFMPEG-GPLv3.txt
│   ├── web/                 # 前端（相对路径，适配网关子路径）
│   │   ├── report-md.js             # 纪要渲染（首页与后台共用一份）
│   │   ├── index.html/app.js        # 会议首页：录音、实时上屏、历史、详情
│   │   └── admin.html/admin.js      # 管理后台：概览、全量检索、参数、声纹库
│   └── ui/config            # gatewayPrefix + gatewaySocket 入口
├── cmd/                     # main / install_* / upgrade_* / uninstall_* / config_*
├── config/
│   ├── privilege            # run-as: package，专用用户 fnmeeting
│   └── resource             # 空（不需要文件授权、Docker、API Scope）
└── wizard/
    ├── install              # 首次安装填腾讯云与 AI 接口密钥
    ├── config               # 后续可在应用设置里改密钥
    └── upgrade
```

> 刻意**不带** `wizard/uninstall`：带卸载向导会让 `appcenter-cli app uninstall` 要求额外参数，
> 命令行就无法卸载，只能去应用中心界面点。

## 关键实现

| 点 | 做法 |
|---|---|
| 网关接入 | Unix Socket 监听 `${TRIM_APPDEST}/app.sock`（权限 666），同时保留 `127.0.0.1:APP_PORT` 供健康检查与排障 |
| 网关前缀 | 请求路径先剥离 `/app/fn-meeting`；入口不带结尾斜杠时 302 到带斜杠版本，保证相对资源不 404 |
| 静态资源 | 前端按 `/app/fn-meeting/...` 绝对前缀引用（与官方应用一致），避免 iframe 下相对路径解析错位 |
| 用户身份 | 只信 `X-Trim-Userid` 等网关注入的 Header，不信任请求体/查询参数里的 uid |
| 数据隔离 | `meetings.owner_uid` 落库；普通用户只查自己的，`X-Trim-Isadmin` 为真时看全部 |
| 音频上传 | 腾讯云 V3 `source_type=1` 内联 Base64（≤5MB），**不依赖公网回源地址** |
| 长录音 | 超过 3MB 先用内置 ffmpeg 转 16k 单声道 24kbps，仍超限再按 15 分钟切片逐段识别 |
| 密钥存放 | 向导写入 `$TRIM_PKGETC/config.json`（0600，应用用户所有），运行时读取 |
| 数据目录 | `$TRIM_PKGVAR/data`（SQLite + uploads），卸载不删除 |
| 边录边转写 | 录音时每 15 秒切一段上传（只落盘 + 算法人声检测，不调识别），上屏由实时转写负责 |
| 录音合并 | 结束后用内置 ffmpeg `concat` 合并分片，再整段识别（说话人编号连续、准确率更高） |
| 录音回放 | `/media/{file}` 支持 HTTP Range（206），Safari 可拖动进度条 |
| 录音下载 | `/media/{file}?download=1` 带 `Content-Disposition`，文件名取会议标题 |
| 纪要下载 | 前端把 Markdown 转 Blob 下载；逐字稿另存为 txt（时间戳 + 说话人名） |
| 说话人 | `speaker_map` JSON 落库，改完可一键按新名字重新生成纪要；名字记入项目发言人库 |

## 构建

```bash
cd fn-meeting
python3 ~/.workbuddy/skills/fnos-fpk-dev/scripts/validate_fnos_project.py .
./pack.sh          # 产出 fn-meeting-<version>.fpk，约 29MB（含 ffmpeg）
```

## 安装

```bash
# 先传到 NAS
fnos-cli file upload '/vol2/1000/04_软件与工具' ./fn-meeting-1.1.0.fpk --overwrite replace --yes

# 安装（密钥用 --custom-parameters 传入，避免手输）
fnos-cli app install-fpk --remote-path '/vol2/1000/04_软件与工具/fn-meeting-1.1.0.fpk' \
  --volume-id 2 --data-volume-id 2 \
  --custom-parameters '[{"key":"TC_SDKAPPID","value":"..."},{"key":"TC_SECRETKEY","value":"..."},{"key":"LLM_API_KEY","value":"..."},{"key":"APP_PORT","value":"12770"}]' \
  --yes
```

## 验收清单

```bash
# 1. 网关鉴权生效：未登录访问应返回 invalid token（不是应用故障）
curl --noproxy '*' -s http://192.168.200.41:5666/app/fn-meeting/    # -> invalid token

# 2. 应用端口外部不可直连（防火墙拦截）
curl --noproxy '*' -m 5 http://192.168.200.41:12770/api/health     # -> 连接失败

# 3. 已登录浏览器/飞牛 APP 打开，确认身份头已注入
#    https://{fnid}.fnos.net/app/fn-meeting/api/me
#    -> {"uid":"1000","name":"douxiaohao","admin":true,"headers":["X-Trim-Userid",...]}

# 4. 外网 HTTPS
#    https://{fnid}.fnos.net/app/fn-meeting/
```

App 侧状态：`fnos-cli app list` 中 `fn-meeting` 应为 `running`；
日志在 `/vol2/@appdata/fn-meeting/data/logs/server.log` 与 `info.log`。

## 功能清单（1.7.0）

- 实时转写：浏览器直连腾讯云实时识别 WebSocket，说话间 1~3 秒上屏（延迟 < 3s）
- 兜底：实时连接失败/中途断开，录音照常继续，只是不再实时上屏，结束后用整段音频识别
- 转写：腾讯云录音文件识别 V3 `bigmodel` + 说话人分离（最终稿以整段识别为准）
- 声纹认人：说话人命名一次后注册声纹，**同一个登录账号**后续会议自动标名字并给出相似度
  （1.5.0 起按账号存一份，换项目不用重新注册，也不会出现同名两条记录）
- 纪要：DeepSeek 生成五段式结构化纪要（用真实姓名替换 Speaker N）
- 分类：项目分类、级别标记（重要/一般/参考）；历史按项目/级别筛选
- 编辑：标题、项目、级别随时改
- 回放：内嵌播放器，支持拖动进度（Range）；录音、纪要、逐字稿都能下载
- 权限：按 NAS 用户隔离，管理员可看全部
- 管理后台：独立页面 `/admin`（仅管理员），含概览统计、全量历史查询、参数在线调整、声纹库管理
- AI 用量：每次识别/声纹/纪要调用都留流水，可看调用量、估算费用、失败率与明细（1.4.0）
- 腾讯会议：把已结束会议的**元宝纪要**同步进来统一管理，可手动立即同步，也可每天定时拉取（1.6.0）
- 语音导入：选一个 m4a/mp3/wav/aac/ogg/flac/mp4 文件，走**和录音完全相同**的流程
  （腾讯云识别 → 说话人分离 → 声纹认人 → AI 纪要），时长按文件真实长度自动读取（1.7.0）
- 文本导入：把别处的逐字稿、聊天记录、速记贴进来，跳过识别直接由 AI 整理成五段式纪要（1.7.0）
- 来源标识：每条记录都标「本系统 / 腾讯会议 / 语音导入 / 文本导入」，列表和详情有彩色徽标，
  首页历史与后台列表都能按来源筛选；导入时可填来源备注（如「飞书妙记」），详情里显示具体出处

## 实时转写与声纹的前置条件

两者用的凭证不一样：

| 用途 | 凭证 | 签名方式 |
|---|---|---|
| 录音文件识别 V3 | SDKAppID + SecretKey | UserSig |
| 实时识别 v3（WebSocket） | SDKAppID + SecretKey（**同一套**） | UserSig，identifier = voice_id |
| 声纹 Enroll / 1:N 比对 | 账号级 SecretId + SecretKey | TC3-HMAC-SHA256 |

也就是说**实时转写不需要额外配置**；只有声纹认人才需要到
腾讯云控制台 → 访问管理 → API 密钥管理 建一对账号密钥（建议单独建子账号，只授予「语音识别」权限），
在管理员后台的「参数配置 → 声纹认人」里填入即可，立即生效。
没配置时 `/api/caps` 返回 `voiceprint=false`，说话人仍需手动命名，其它功能不受影响。

> 老版 v2 接口（`asr.cloud.tencent.com/asr/v2/{appid}`，URL 带 secretid+signature）在本账号下实测返回
> `4002 鉴权失败`，故改走 2026 年 9 月起推荐的新版 v3 协议。

## 实时转写的实现要点

- 后端只签票据：`GET /api/asr/ticket` 生成 `wss://asr.cloud-rtc.com/asr/v3?voice_id=<uuid>`，
  并用 UserSig（identifier 必须等于 voice_id）拼好首帧 `{"type":"start","auth":{...},"params":{...}}` 一并下发；
  SecretKey 不出后端
- 前端 `WebSocket` 连上后**先发这一帧文本**（3 秒内不发首帧会被判 4008），再开始推二进制音频
- 前端用同一份 `getUserMedia` 流：`MediaRecorder` 照常录 15 秒分片留着当原始录音（这处分片不识别），
  同时 `ScriptProcessor` 抽 16k/16bit 单声道 PCM，每 200ms（6400 字节）发一帧
- 未做重采样库依赖：48000/44100 → 16000 用按比例分段平均（等效低通），足够 ASR 用
- 引擎默认 `bigmodel`（语音识别 2.0），会把「百分之十二」直接输出成「12%」，断句更自然
- 实测发送节奏 200ms/帧、1:1 实时率稳定，服务端未报 4000（发送过多）
- 实时在跑时，分片上传带 `noasr=1`，只存音频不再调识别接口，省额度
- 实时结果只做上屏展示，**不写库**；会议纪要仍来自整段识别（说话人编号更稳、准确率更高）
- v3 支持 `speaker_diarization`，但实测同一路流里三个人说话也只给同一个 speaker_id，
  实时说话人不可用，故不在界面上展示

## 识别来源：腾讯云 / 本地模型（1.11.0）

「参数配置 → 识别来源」里，**实时识别**和**整段识别**可以分别选，默认都是腾讯云。

| 来源 | 实时识别（边录边上屏） | 整段识别（录音结束后） |
|---|---|---|
| 腾讯云 | 浏览器直连 `wss://asr.cloud-rtc.com/asr/v3` | 录音文件识别 V3，含说话人分离 |
| 本地模型 | 前端每 1 秒把 PCM 片 `POST` 回本应用 → 后端转给 asr-lab | 后端 ffmpeg 解码后按 60 秒切片推给 asr-lab |

选本地之后：

- **不产生腾讯云费用**（`ai_calls` 里照常留痕，`provider=local`、`cost=0`）
- **不用额外端口、不用装证书**：推流走 `/api/asr/live`，和页面同源、同一个网关链接
- 页面上「实时」标签变成「本地」
- 整段识别**没有说话人分离**，全篇记 `spk:0`（界面显示「说话人1」），并且跳过自动声纹认人
  —— 本地模型没法分人，硬比对等于拿全场混音找人，只会认错

本地识别服务由独立容器提供（默认 `http://127.0.0.1:8099`，可在参数里改）：

```
POST /api/live?sid=<会话>&model=<模型>   body=裸 PCM(s16le/16k/单声道)
  -> {"lines":[[start,end,"文本"],…], "text":"当前这句的实时结果"}
POST /api/live/end?sid=<会话>            -> 补 0.7 秒静音把尾字顶出来，然后释放会话
```

「参数配置」里的**检测本地识别服务**按钮会直接回显地址是否连通、有哪些模型可用。
实测 N150（2 线程）：`zh-14m` RTF 0.03、`paraformer` RTF 0.19，首字约 0.65 秒。

## 声纹认人的实现要点

- **分组（1.5.0 变更）**：声纹按**登录账号**存一份，`GroupId = group_id_for_user(owner_uid)`
  （`u_` + uid 哈希）。1.4.x 及更早是「一个项目一个组」，导致同一个人换项目再命名一次
  就在云端多注册一份，声纹库里出现两条同名记录——这套已经废弃
- 注册：用户给说话人命名并保存时，后台按该 spk 的发言区间（≥3s，取最长两段）用 ffmpeg 切出
  16k 单声道 wav，调 `VoicePrintEnroll`（`SpeakerNick` 即人名），返回的 `VoicePrintId`
  存进 `voiceprints.voiceprint_id`；**同账号下已有此人的声纹就直接复用**，不再重复注册
- 识别：会议整段识别完成后，对每个 spk 切片调 `VoicePrintGroupVerify`（1:N，TopN=3），
  最高分 ≥ 阈值（默认 70，`VP_THRESHOLD` 可调）就自动写入 `speaker_map`，并把
  `{"0":{"name":"张三","score":82.1}}` 落到 `spk_auto` 供前端展示「声纹自动匹配」
- 检索范围：只查会议归属人自己的组（`vp_groups_for_owner`），不再遍历账号下所有组。
  好处是不同账号的声纹互相不可见，且一场会议的比对调用从「最多 5 组」降到 1 组；
  迁移没跑完时，旧项目组里的声纹会作为兜底组一起查（`voiceprints.group_id` 记录声纹所在组）
- 迁移：1.5.0 启动时后台自动把旧 `speakers` 表的记录按「会议归属人」重新注册到各账号的组，
  然后用原录音重注册、再删掉旧项目组里的那一份（`VoicePrintDelete`），结果写进 `kv` 表只跑一次；
  管理后台 → 声纹库 → 「重建声纹库」可手动重跑（幂等），对应 `POST /api/admin/vp-migrate`
- 诊断：每次识别的组数、每个说话人的最高分与错误原因落到 `meetings.vp_debug`，
  会议详情会显示「最接近某某·62 分，低于阈值」或「声纹比对接口未开通」这类具体原因
- 补跑：`POST /api/meetings/{id}/vp-retry`，会议详情里的「重新识别声纹」按钮调它。
  服务开通后不用重新注册，点一遍就把历史会议的名字补上
- **顺序（重要）**：`process_meeting` 里是「整段识别 → 声纹认人 → 填 speaker_map →
  用名字替换逐字稿 → 生成纪要」，所以认出来的名字会直接进纪要正文与待办负责人
- 改名重写：手动改名或声纹自动认出后，如果 speaker_map 真的变了，后台自动重跑一次
  `regenerate_report`（返回里带 `rewriting: true`，前端开始轮询），不再出现
  「名字改了、纪要还是说话人1」；未命中的发言人统一写成「说话人N」
- **编号归一化**：云端返回的 `spk:N` 不保证从 0 开始也不保证连续（实测出现过 1、2、3，
  界面会显示成「说话人2/3/4」）。`renumber_speakers()` 按首次出现顺序压成 0..n-1，
  转写时每段先各自压缩再整体平移，所以长录音分段之间也不会撞号
- **合并说话人**：`POST /api/meetings/{id}/merge-speakers`
  `{"sources":["1","3"],"target":"1"}` 把被拆开的同一个人并成一行——改写逐字稿里的
  发言人、合并 speaker_map/spk_auto/vp_debug 的分数、再整体重排编号并重写纪要；
  `sources` 传空数组则只做编号整理。前端在说话人区块给出勾选框 + 「合并选中」+「整理编号」
- 计费（容易踩坑）：`VoicePrintGroupVerify` 属于**增值服务**，官方明确「增值类产品暂不发放免费调用额度」
  - 后付费：`0~299 千次/日 → 4.2 元/千次`，约 **0.0042 元/次**；预付费包 100 千次 375 元起
  - **后付费默认不开启**，得在语音识别控制台手动开通；也可以直接买资源包
  - 调用次数 = 说话人数 × 检索组数（命中即停，见下），一场 3 人会议约 3~6 次 → 2~3 分钱
  - 存储侧另有 1000 个声纹的额度，超出 0.05 元/个/月
- **成本相关**：检索组数上限 5 组（`groups[:5]`），`vp_debug.calls` 记录本次真实调用次数；
  分组里没有有效声纹（`NotExistentVoicePrintGroup`）视为正常跳过，不写入错误；
  切片没人声（`NoHumanVoice`）会自动换下一段更长的区间重试，最多 3 段

> **重要：注册和比对是两个能力。** `VoicePrintEnroll`、`VoicePrintCount`、`VoicePrintGroupList`
> 开箱即用，但 `VoicePrintGroupVerify`（1:N）和 `VoicePrintVerify`（1:1）要过服务校验：
> - `FailedOperation.UserNotRegistered: User is unopened` → 账号没开通声纹识别（说话人识别）服务
> - `FailedOperation.UserHasNoFreeAmount: User no free amount` → 服务开了，但**资源包/后付费额度为 0**，
>   去语音识别控制台购买资源包或开通后付费即可（比开通服务容易，通常即时生效）
>
> 未开通/无额度时注册照样成功、库里也能看到声纹，但自动认人永远不生效。服务端在启动时后台探一次
> `vp_health()`（缓存 10 分钟），`/api/caps` 返回 `voiceprint_ready` 与 `voiceprint_error`，
> 会议详情据此直接说明原因，不必等用户点按钮。管理后台 → 声纹库 → 「检测声纹服务」可强制复查。

## 管理后台

入口：应用首页右上角「管理后台」，或直接访问 `{网关前缀}/admin`（如 `https://xxx.fnos.net/app/fn-meeting/admin`）。
后端会校验网关注入的 `X-Trim-Isadmin`，非管理员一律 403；页面与静态资源都做同样校验，
猜路径也拿不到。没有身份头时（本地 TCP 调试）按 Host 判断，`127.0.0.1/localhost` 视为本地管理员。

四个页签：

| 页签 | 内容 |
|---|---|
| 历史记录 | 概览（会议数、总时长、存储、声纹数、状态/用户分布、近 30 天趋势）+ 全量会议检索 |
| AI 调用 | 各 AI 能力的调用量、估算费用、识别时长、失败率与逐条流水（详见下节） |
| 参数配置 | 录音识别 SDKAppID/SecretKey、识别引擎、语言、声纹密钥与阈值、LLM 地址/模型/Key、费用估算单价 |
| 声纹库 | 按登录账号列出已登记说话人、注册状态（含 VoicePrintId 尾号）、被引用次数、最后使用的项目，可移除；「检测声纹服务」自检注册/比对是否可用；「重建声纹库」把旧项目声纹迁到账号名下 |

历史记录支持按关键字（标题/项目/用户/逐字稿/纪要）、用户、项目、级别、状态、日期区间筛选，
分页 20/50/100 条，可查看详情（内嵌播放、纪要、逐段逐字稿）、下载录音、删除整条、按当前逐字稿重新生成纪要。

参数配置的规则：**输入框留空表示不修改**，页面永远不回显明文密钥，只显示「已配置（尾号 xxxx）」。
保存后写 `data/config.override.json`（0600），并立即更新内存配置，不需要重启。
阈值限制在 50~99，LLM 地址必须是 http(s)，SDKAppID 必须是纯数字，服务端会校验。

接口一览（全部要求管理员）：

```
GET    /api/admin/overview          概览统计
GET    /api/admin/meetings          分页检索（q/owner_uid/project/level/status/from/to/page/size）
GET    /api/admin/speakers          声纹登记列表（?owner= 按用户筛选）
GET    /api/admin/ai-stats          按能力/动作/每日聚合的 AI 调用统计（?days=1..365）
GET    /api/admin/ai-calls          AI 调用明细（kind/ok/days/q/meeting_id/page/size）
POST   /api/admin/speakers/delete   {"project":"...","name":"..."}
POST   /api/admin/vp-probe          自检：组数/声纹数/1:N 比对是否可用（返回腾讯云原始报错）
POST   /api/admin/vp-migrate        重跑「旧项目声纹 → 按账号声纹」迁移（幂等）
GET    /api/config                  完整配置（只读密钥尾号；非管理员仅返回开关状态）
POST   /api/config                  修改配置
```

## AI 调用记录与统计（1.4.0）

每次真正打到外部的 AI 调用都会在 `ai_calls` 表留一条流水，记账逻辑包在
`log_ai_call()` 里、失败只打日志不上抛，所以**记账永远不会影响主流程**。

| 能力 | 触发点 | 用量口径 | 费用口径 |
|---|---|---|---|
| 录音文件识别 | `transcribe_file()`（整段/分片识别，每次会议一笔） | 音频秒数（ffmpeg 读时长） | 秒数 ÷ 3600 × 单价(元/小时) |
| ~~分片识别~~ | 1.11.3 起取消：`_add_chunk()` 只落盘、不再调识别，此栏不再产生流水 | — | 0 |
| 实时识别建连 | `gen_rt_ticket()`（边录边转写的票据） | 会话数，不计费 | 0 |
| 实时识别 | `_finish_meeting()`（按会议时长补一笔，和整段识别是两笔开销） | 会议时长 | 同上 |
| 声纹注册 / 比对 | `tc_api()` 统一拦截（`VoicePrintEnroll`/`VoicePrintGroupVerify`） | 调用次数 | 次数 × 单价(元/千次) ÷ 1000 |
| 声纹查询类 | `VoicePrintGroupList`/`Count`/`Delete`/`List` | 调用次数 | 0（管理接口不计费） |
| 纪要生成 / 重写 | `summarize()`（读接口返回的 `usage` 记账；网关不回 usage 时按字数估算并标注） | 输入/输出 token | 输入×元/百万 + 输出×元/百万 |

会议归属通过线程级的 `ai_bind(meeting_id)` 传递，`tc_api()`/`summarize()` 不用改签名就能带上
会议 ID、标题和归属用户；会议删除后流水仍保留冗余的标题快照，不会变成一堆裸 UUID。

页面上能看到：四个统计卡（调用次数、估算费用、识别时长、失败次数与成功率）、
按能力/按动作分布、每日趋势（悬停显示当天次数与费用）、费用最高的会议（可点开详情）、
最近 5 条失败（附腾讯云/大模型原始报错），以及可筛选分页的调用明细。

> **费用只是折算参考值**，不是账单口径：单价在「参数配置 → 费用估算单价」里可改
> （默认录音识别 1.5 元/小时、声纹 4.2 元/千次、纪要输入 2 元/百万 token、输出 8 元/百万 token）。
> 改价只影响之后的调用，已记录的流水不会重算。各云厂商调价、不同引擎不同档位的情况，
> 请以控制台账单为准。

> 注：声纹删除只清本地登记，云端声纹仍在腾讯云侧；要彻底删除需到控制台或用
> `VoicePrintDelete`（1.3.1 起 `speakers.voiceprint_id` 已保存，可直接拿它调删除接口）。

## 腾讯会议元宝纪要同步（1.6.0）

### 为什么是这套方式

个人免费版拿不到腾讯会议开放接口（REST 只对商业版/企业版/教育版开放），也没有云录制，
所以「按企业应用 AppId 拉录制」这条路走不通。但**元宝纪要对免费版开放**、且是「参会者人人可取」，
只要是你参加的会就能取自己那份。

实现上不依赖电脑中转：包内内置腾讯会议官方 CLI 的 **Linux 版二进制**（`app/bin/tmeet`，
Go 静态编译，约 10MB），由应用进程直接调用。`auth login --no-browser` 会打印授权链接后
自行等待回调，不需要浏览器或桌面环境，所以 NAS 能独立完成登录。

### 授权

管理后台「腾讯会议」→「连接腾讯会议」，页面显示链接（可复制到任意设备打开），
点确认后登录态写入数据目录：

```
data/tmeet/home/.local/share/tmeet/master.key          加密主密钥（0600）
data/tmeet/home/.local/share/tmeet/cli_*.enc           登录态（AES-GCM）
```

access token 6 小时、refresh token 30 天，**每次调用自动续期**，只要 30 天内用过就不会过期；
剩余天数不足 5 天时，管理页顶部会提示重新授权。`TMEET_CLI_CONFIG_DIR`/`HOME`/`XDG_*`
全部指向 `data/tmeet`，不污染系统环境。

### 同步规则

| 项 | 说明 |
|---|---|
| 拉取来源 | `meeting list-ended`（已结束的会议）→ 逐场 `minutes get` |
| 去重键 | `会议号 + 纪要 ID`，写在 `tmeet_sync` 表，重复同步只跳过不覆盖 |
| 归属人 | 该腾讯会议账号**绑定的飞牛用户**（授权登录时登记，或从已有记录里认出）；手动与自动同步口径一致（1.7.1） |
| 定时 | 默认每天 21:00、拉近 7 天；服务当晚启动错过时间会补跑一次 |
| 修改 | 管理页可改自动开关、同步时间（0~23）、范围（1~90 天），保存即生效 |
| 失败 | 单场失败不影响其它场次，错误写进 `tmeet_sync.error`，在「同步记录」里能看到 |

同步进来的记录 `source='tmeet'`、`source_ref=会议号`，报告是元宝纪要的三段拼装：
`overview` → 「会议概览」、`summary_points` → 「主要内容」、`todos` → 「待办事项（含负责人）」；
待办另外以 JSON 存在 `meetings.todos`，参会人以 `来自 overview 的「发言人」` 存进 `meetings.parties`。

归属人（1.7.1 起）由 `tmeet_owner()` 统一解析，顺序是：已登记的绑定 →
库里已有 tmeet 记录的归属人 → 当前操作人（首次同步即登记为绑定），解析结果回写
`kv.tmeet_owner_uid/name`。1.6.x 的自动同步没有请求身份，会把归属人写成空，导致用户列显示「—」、
按用户筛不出来、声纹分组落到公共组；升级后启动时 `tmeet_backfill_owner()` 只补空值（幂等），
历史记录一次性修正。重新授权换号时绑定跟着换人。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/tmeet/status` | 是否安装、是否登录、用户名、令牌剩余天数、同步计划与上次同步 |
| POST | `/api/tmeet/login` | 启动授权，返回状态；配合 `/login-status` 轮询拿链接 |
| GET | `/api/tmeet/login-status` | 授权状态机：`starting`/`waiting`（带 url）/`done`/`failed` |
| POST | `/api/tmeet/logout` | 断开（不影响已同步的记录） |
| POST | `/api/tmeet/sync` | 立即同步，`{"days":7}`；返回扫描/新增/更新/跳过/失败计数 |
| GET | `/api/tmeet/items` | 同步记录分页（会议号、主题、纪要 ID、状态、错误） |

### 使用注意

- **只有纪要，没有逐字稿和音频**：元宝纪要是 AI 加工后的结构化文本，`transcript` 为空，
  因此这类记录不能用「重新生成纪要」再加工，页面也会隐藏该按钮。
- 只取**已结束**的会议；进行中的会议取不到纪要，会返回空。
- 会议量大的账号首次同步会把范围内所有场次都拉一遍（每场一次 `minutes get`），
  建议范围先设 7 天，需要历史再临时放宽。

## 导入其他来源（1.7.0）

录音之外，还有两个入口把别处的会议数据纳进来，统一分类、统一检索。

### 语音导入

`POST /api/import/audio`（multipart：`file` + `title` / `project` / `level` / `origin`）

- 处理和手机录音是**同一套代码**：`process_meeting()` → 腾讯云整段识别（含说话人分离）
  → 声纹认人 → DeepSeek 纪要。所以导入的音频也能自动认人、改名、合并说话人、重新生成纪要。
- 前端拿不到浏览器计时，时长由 `audio_seconds()`（ffmpeg 解析 `Duration:`）自动补上。
- 识别失败（如密钥错、额度用尽）不必重传文件：详情页按钮会变成「重新处理音频」，
  `POST /api/meetings/{id}/finish` 会直接复用已保存的音频重跑一遍。

### 文本导入

`POST /api/import/text`（JSON：`text` 必填，20~200000 字；`title` / `project` / `level` / `origin` 可选）

- 不走识别，`transcript` 直接存原文，`status` 起手就是 `summarizing`，后台线程调 LLM 生成纪要。
- 提示词用单独一份 `TEXT_PROMPT`：明确告诉模型这是「别处来的原文」而不是带时间轴的逐字稿，
  「张三：」这类人名前缀直接当发言人，已是一份纪要时按五段结构重组、不逐句复述。
- 随时可「重新生成纪要」，`_resummarize` 会按 `source` 选回这份提示词。
- 旧库兼容（1.7.2）：1.0.x 建的 `meetings` 表里 `audio_file` / `transcript` / `report` / `error`
  是 `NOT NULL` 却没有 `DEFAULT`，当初这条插入只写了后三列，于是报
  `NOT NULL constraint failed: meetings.audio_file`。现在四个基础列全部显式赋值（空音频写空串），
  不管库是哪一版建的都能写入。
- 全程无声的录音不产生识别费（1.7.6 收口）：`audio_levels` 用一条 ffmpeg 命令
  （`silencedetect=noise=-35dB:d=0.2,volumedetect`，只解码一遍）同时拿到峰值、均值与有声时长，
  `is_silent` 三条判据命中任一即算静音：峰值 ≤ -45dB、有声时长 < 0.6 秒、均值 ≤ -55dB。
  这道闸在两个地方拦：`process_meeting` 的整段识别之前，以及 `_add_chunk` 的**每个 15 秒分片**之前
  （只累加时长、响应里带 `silent: true`，前端提示「这一段没检测到人声」）。
  1.7.5 及以前只有整段识别那道闸，录音过程中的分片识别照样按时长计费，所以一次全程无声的测试
  仍然被扣了一次「分片识别」。探测失败（无 ffmpeg / 文件损坏）一律按「有声音」处理，不误伤真实录音。
  1.11.3 起分片不再调识别，这道闸纯粹用于给用户提示（麦克风静音、录错设备当场就能看到）。
- 分片识别整体取消（1.11.3）：录音中每 15 秒那一片以前会送去识别、结果写进 `live_text` 给界面看，
  但结束时一定会用合并后的整段音频再识别一次（`transcribe_file`），两轮结果互不复用 —— 等于同一段
  音频被识别了两遍，而那遍唯一产出是「过程上屏」。既然上屏已经由实时转写负责（1.11.0 起可走本地模型），
  这轮调用就删掉了。分片**上传、落盘、人声检测全部保留**：落盘是录音音频的唯一来源（`merge_parts()` 靠它
  拼整段），人声检测是纯 ffmpeg 算法、不花钱。
  连带修掉一处记账缺陷：「实时识别」那笔费用以前拿 `live_text` 非空当触发条件，而实时识别的文字只在前端
  内存里、从不落库，`live_text` 只可能由分片识别写入 —— 等于说那笔费用能否记上，取决于第一个分片有没有
  被识别。现在改看票据记录（`had_rt_session()`）：签过票据 = 开过实时会话，才按会议时长计费。
  代价：没开实时识别的场合，录音过程中不再有任何文字，结束才知道识别结果；中途页面崩溃时也不再有
  `live_text` 当半成品（音频分片仍在 `data/uploads/` 里）。
- 录音音量指示：首页录音区在「开始录音」后出现 20 段电平条（绿→黄→红），
  由独立的 `AnalyserNode` 驱动，只做可视化、不参与录音，也不依赖实时识别开没开；
  低于 -50dB 视为底噪直接算 0（手机麦克风静音时读数也在 -54 左右，否则最前几格会常亮），
  静音超过 0.6 秒电平条清零；连续 1.5 秒无声提示「没有收到声音 · 检查麦克风是否被静音」。
  `AudioContext` 任何一步失败都静默降级，不影响录音。电平条的类名用 `m-warn`/`m-hot`，
  避开页面全局 `.warn`（带 border/padding，会把格子撑宽）。
- 纪要排版：详情页与后台的纪要改为结构化渲染（`mdRender`），不再是 `pre-wrap` 原样输出。
  `#`/`**` 不再裸露；「讨论要点」每条渲染成一张卡片（编号 01/02 + 要点名 + 正文），
  要点正文超过 60 字时按句读拆成一句一行，行首「说话人N」加淡色标记（未命名/已命名都会分句）。
  先整体转义再做标签替换，模型输出无法注入 HTML。原文/逐字稿仍是纯文本，不走这条渲染。
- 声纹多模版（1.8.0）：`voiceprints` 从 `PRIMARY KEY(owner_uid,name)` 改为自增 `id` 主键，
  新增 `meeting_id`（来源会议）与 `seconds`（样本时长），旧库启动时自动整表搬迁（`voiceprints_v1` → 新表 → drop），
  数据一条不动。腾讯云的 SpeakerNick 允许重名，一个 group 可容纳 20 个说话人 ID，所以同名的多份模版
  会一起参与 `VoicePrintGroupVerify`（TopN 调到 5），取最高分。
  注册入口还是「保存说话人」，但语义变了：不再按名字复用唯一一份，而是**追加一份模版**。
  三条护栏都在 `enroll_meeting_speakers`：同 `(owner_uid,name,meeting_id)` 只入一次；
  腾讯云每人最多 `VP_MAX_TEMPLATES`（默认 3）、组内已达 `VP_GROUP_CAP=20` 直接跳过并回传 `full: true`；本地库不设人数与份数上限。
  保存接口改为同步执行注册，把结果放进响应的 `vp_enroll`（ok/skip/full/last），前端据此提示
  「入库了几份 / 撞到上限了 / 已经入过库」。
- 会议详情说话人交互（1.8.0）：未匹配到声纹（且还没命名）的说话人显示两个互斥控件——
  左边新名字输入框（建新分组）、右边 `/api/speaker-groups` 下拉（选已有的人，带模版数）；
  动一个就清空另一个。已命名或已自动识别的说话人仍是一个输入框。
- 后台声纹库（1.8.0）：`/api/admin/speakers` 返回 `{items:[组], owners:[...]}`，按 `(owner_uid,name)` 分组，
  组上带 `templates / uses / project / updated_at / legacy` 与 `items[]` 模版明细。
  「引用次数」由 `speaker_use_counts()` 扫会议 `speaker_map` 统计（不是 SQL LIKE，避免「李」算进「李四」）。
  页面隐藏用户列，点姓名展开模版行；删除支持 `{id}` 删单份、`{owner_uid,name}` 删整组，
  都会先调 `VoicePrintDelete` 删云端（失败不阻断本地删除，但会在提示里说明）。
- 整年回溯同步（1.10.2）：腾讯会议读纪要的额度是 **20 篇 / 天 / 人，按自然日重置**，
  一次把整年拉完必然撞 `500246 使用次数已达上限`。所以回溯做成游标式：
  `POST /api/tmeet/backfill {start:'2026-01-01'}` 起一个后台线程，从今天往回按 **30 天一段**
  调 `tmeet_sync(start_day, end_day)`，每段成功就把 `tmeet_backfill_cursor` 往前挪；
  撞到额度就把状态记成 `quota` + 当天日期，**第二天调度器自动从断点接着走**，直到够到起点置 `done`。
  `tmeet_sync()` 多了 `start_day` / `end_day` 两个参数，`days` 上限从 90 提到 400；
  列表查询 `_tmeet_list()` 按窗口切片并跟随 `next_page_token` 翻页，长区间不会因为
  「跨度限制 / 单页条数」漏会议，边界重复的同一场按会议号去重。
  后台「立即同步」下拉新增「今年全部」，点了之后每 3 秒回显进度（回溯中 / 等明天 / 已完成），
  统计卡片也多一张「历史回溯」。`/api/tmeet/status` 的 `backfill` 字段带
  `state / to / cursor / attempt / scanned / created`。
- 纪要排版还原（1.10.1）：腾讯会议同步过来的「主要内容」是元宝纪要的原样文本，
  `一、` 分节、`1.` 分条、`标签：说明` 成句全挤在一行里，没有任何换行，渲染出来就是一大坨。
  `report-md.js` 的 `repIsBlob()` 认出这种长文（>80 字、含中文序号或「数字.」且带句读），
  `repOutlineHtml()` 再按 `[一二三四五六七八九十]、` 切节、按 `\d.` 切条、
  条内按 `。；` 切句并把「标签：说明」转成要点，渲染成 分节标题 + 分条标题 + 要点列表 三层；
  `一、` / `1.` 只在句读、空白之后才切，`150万`、`3.5亿` 这类数字里的点不会被当成分隔符。
  会议概览里「主题 ｜ 发言人 ｜ 摘要」那种一行三段的，`repMetaHtml()` 拆成三行小表。
  自己写的 Markdown（`#` 标题、`-` 列表）不碰，AI 生成的 pt 卡片样式不变。
  渲染器从 `app.js` / `admin.js` 各自的副本抽成 `app/web/report-md.js` 一份，
  两个页面共用；`admin.html` 改为先加载 `report-md.js` 再加载 `admin.js`。
- 纪要 / 逐字稿人工校对（1.10.0）：`POST /api/meetings/<id>/update` 现在也接受
  `report`（整篇替换）与 `transcript_edits: [{i, text} | {i, del: true}]`；`i` 是
  `parse_transcript_lines()` 的口径（去掉空行后的行号），`apply_transcript_edits()` 只替换
  方括号前缀之后的正文，时间戳一律保留——声纹切样本、录音定位都靠它。也兼容直接传
  `transcript` 全文。新增两列 `report_edited_at` / `transcript_edited_at`（界面上标「已人工修改」），
  AI 重新生成纪要时会把 `report_edited_at` 归零，避免把机器版说成人工改过。
  状态守卫：`pending/transcribing/summarizing` 拒绝改纪要或逐字稿（后台线程会覆盖），
  `recording` 只拒绝改逐字稿（分片还在往末尾追加，按行号改会错位）。
  前端 `renderDetail` 只在 `done/failed` 时给编辑入口；编辑态用 `st.editing` 挡住 4 秒轮询的重绘。
- 声纹入库只认人工动作（1.9.0）：`process_meeting` 识别完只 `record_vp_matches()`，不再调
  `enroll_meeting_speakers`；`_retry_voiceprint` 同样只补名字和流水。保存说话人时前端多传一个
  `speaker_enroll: {spk: {name, mode}}`（`new` = 名字框里新起的名，`pick` = 从声纹库下拉选的），
  后端只给这些说话人入库。`mode=new` 时若库里已有同名（含只登记姓名的占位行），按已有的人追加模版，
  不产生第二个同名组；`mode=pick` 时若那个名字已被删掉则跳过并说明。
- 声纹匹配流水（1.9.0）：新表 `vp_matches(owner_uid, meeting_id, spk, name, voiceprint_id, score, ts)`，
  `voiceprint_identify()` 改为返回 `(name, score, voiceprint_id)`（`VerifyTops[].VoicePrintId`），
  自动命中后写一条；重识别前先 `DELETE ... WHERE meeting_id=?` 再写，避免重复。后台的「最后会议」、
  「模版相似度」、「会议追溯」全部基于它；1.9.0 之前的会议没有流水，模版行会显示「—」。
- 后台声纹库（1.9.0）：表头 7 列（姓名/模版数/引用次数/最后项目/最后会议/更新时间/操作）。
  组行「最后会议」= `speaker_usage()` 里最后使用那场会（点标题走 `openDetail`），操作列只剩「会议追溯」；
  子行「最后会议」= 该 `voiceprint_id` 最近一次命中，后面挂相似度徽标，操作列「会议追溯 + 删除模版」。
  删掉最后一份模版时 `_admin_delete_speaker` 顺手清掉同名的占位行并回 `groups_removed`，组随之消失
  （云端 group 不删，里面可能还有本机没登记的声纹）。
- 会议追溯接口（1.9.0）：`GET /api/admin/speakers/trace?owner_uid=&name=` 扫该账号会议 `speaker_map`；
  `?vp_id=` 直接查 `vp_matches`（GROUP BY meeting_id 取 MAX(score)）。都按会议 `created_at` 倒序，
  返回可供「查看 / 录音」的字段，前端在独立弹窗里渲染。按人追溯时若该场没有 1.9.0 的流水，
  相似度退回 `meetings.spk_auto` 里当次自动匹配的分数（老会议也有分数）。
  注意路由要挂在 `do_GET`（放 `do_POST` 会先被别的分支吃掉，返回 404）。
- 声纹自动追加模版（1.8.3）：`process_meeting` 在纪要落地（`status='done'`）之后，对
  `auto_identify_speakers` 认出的人再调一次 `enroll_meeting_speakers`，用这场会的声音追加一份模版；
  「重新识别声纹」也一样补模版。开关是配置项 `VP_AUTO_ENROLL`（默认 1，后台「参数配置」可切）——
  关掉后只有「保存说话人 / 从声纹库选择」才会追加。**这一条修的是语义反了的问题**：
  1.8.0 的注册入口只有保存说话人，而自动命中（相似度达标）的人不需要保存，于是模版只在
  「认不出来 → 手补名字」的场景里增长，认得出的人永远停在 1 份，多模版的价值等于没用上。
  护栏不变：同 `(owner_uid,name,meeting_id)` 只入一次；腾讯云每人 ≤ `VP_MAX_TEMPLATES`、组内 ≤ 20 个 ID，本地库不设上限。
- 声纹库模版行口径（1.8.3）：展开后的子行是「一份模版」，不是「一个人」，所以
  「引用次数」显示 `—`、「最后项目」跟分组行走（灰色 + 悬停说明这份模版注册时的项目），
  「更新时间」列改为这份模版的注册时间。旧写法直接拿 `voiceprints.project` 填子行，
  1.8.0 之前注册的老模版没记项目，就会显示「未分类」，看起来像认错了人。
- 声纹「最后项目」口径修正（1.8.2）：`speaker_usage()` 扫 `meetings.speaker_map`（按 `created_at` 倒序）
  得到每个 `(owner_uid,name)` 的 `meetings / last_at / last_project`；后台分组的
  `project` = 最近一次使用那场会的项目（没有则退回注册时记的项目），
  `updated_at` = max(最后使用, 模版最后注册)，并额外回传 `enrolled_project / enrolled_at / last_used_at` 供悬停说明。
  旧口径只看 `voiceprints.project/updated_at`（= 最后注册模版时），自动命中或没有音频无法注册时永远停在旧值。
- 声纹入库结果可见性（1.8.2）：`enroll_meeting_speakers` 的每条 `continue` 都补了 `out["last"]`
  （无音频/无逐字稿、逐字稿里没这个人的片段、切不出声音、这场已入过库、腾讯云每人 3 份 / 组内 20 个），
  保存说话人后底部浮层 `toast()` 再提示一次——详情页很长，写在顶部的提示会被滚走。
- 调用明细时间段筛选（1.8.1）：`/api/admin/ai-calls` 支持 `ts_from` / `ts_to`（Unix 秒，闭合区间，
  顺序传反会自动对调，非数字或空值忽略）。前端给的是两个 `input[type=datetime-local][step=60]`
  （精确到分钟，结束时间 `+59` 秒，选中 20:15 即含 20:15:00~20:15:59），快捷区间
  （今天/昨天/近 24 小时/近 7 天/近 30 天/本月）只是把这两个框填好，用户仍可手改。
  **换算在浏览器里做**（`new Date(本地字符串)` → 时间戳），所以 NAS 与手机/电脑时区不同也不会差几小时。
  筛选条件与 kind/ok/meeting_id/q 是 AND 关系；列表条数、合计费用、分页都按筛选结果重算。
- 调用明细标题筛选（1.7.7）：`/api/admin/ai-calls/titles` 返回系统内所有会议（当前标题 + 创建时间 + 调用条数），
  前端渲染成「全部会议」下拉，按 `created_at DESC` 排序，同名会议在后面补 `MM-DD` 区分；
  选中走已有的 `meeting_id` 精确过滤，能与能力/状态/关键字叠加。标题取会议表当前值，改名后下拉里立刻是新名字。
- 实时识别开关（1.7.5）：首页录音区勾选框 + 后台「配置」下拉，同一个 `RT_ENABLED` 配置项。
  关闭后 `/api/caps` 的 `realtime` 为 false、`/api/asr/ticket` 直接 503，录音只剩下结束时
  整段识别一笔费用，代价是录制过程中看不到文字。
- 调用明细标题（1.7.5）：`ai_calls.title` 只是调用当时的快照，列表改为
  `COALESCE(NULLIF(m.title,''), a.title)` 联表取会议当前标题，改名后立即一致，搜索也按新名匹配。
- 说话人编号口径（1.7.4）：纪要、逐字稿、说话人编辑统一从「说话人1」起算。
  此前 `apply_speaker_names` 在 `speaker_map` 为空时直接返回原文，模型拿到 `spk:0` 就写成「说话人0」，
  与界面（spk+1）差 1；现在无论有没有命名，都把 `spk:N` 替换成「说话人N+1」再交给模型。
- 首页列表的来源标识移到**标题右侧**（原来在时间行），腾讯会议徽标加了官方蓝色小图标；
  后台历史表的来源列同样带图标。纯前端改动。
- 声纹自检（1.7.3）：探针会真实调用一次 `VoicePrintGroupVerify`（约 ¥0.004），结果落
  `kv.vp_probe`，成功复用 7 天、失败只记 10 分钟；「检测声纹服务」按钮仍强制重探。
  在此之前结果只在进程内存里，每次重启（装应用/升级/改配置）都要重花一次。
- 后台详情的「导入原文」按整篇渲染（1.7.2）：之前走逐字稿的分段渲染，会把 244 行每行都标成
  「说话人1 0:00」，现在 `source='text'` 直接用原文块，spk 为空的行也不再冠说话人和时间。

### 来源标识

| source | 显示 | 说明 |
| --- | --- | --- |
| `record` | 本系统 | 手机/浏览器录音（1.6.x 及更早的空 source 在启动时自动补齐） |
| `tmeet` | 腾讯会议 | 元宝纪要同步，`source_ref` 存会议号 |
| `audio` | 语音导入 | `source_ref` 存来源备注（可选） |
| `text` | 文本导入 | `source_ref` 存来源备注（可选） |

`/api/meetings` 与 `/api/admin/meetings` 都支持 `source=` 过滤，返回里带 `source_label`；
管理后台概览另有 `by_source` 分布。前端为了链接可分享，支持 `#/detail/{id}` 与 `#/import-text` 直达。

## 已知限制

- **升级必须先卸载**：应用中心对已安装应用直接装新包会报 `10236`。
  现在包里没有 `wizard/uninstall`，可以命令行卸载（数据保留）后再装。
  纯代码改动可以热替换（上传 `bin/server.py`、`web/*` → `file chown --uid 959` → `app restart`）。
- 实时转写不含说话人：腾讯云实时接口不返回 `speaker_id`，说话人分离只在整段识别里有。
  所以录音时看到的是纯文字流，结束后才按人分段。
- 声纹比对要单独开通：本账号实测 `VoicePrintEnroll` 可用、`VoicePrintGroupVerify` 返回
  `FailedOperation.UserNotRegistered`，需在腾讯云开通「声纹识别/说话人识别」后才能自动认人。
- 浏览器/手机 WebView 切到后台会挂起 WebSocket，回到前台可能断流并降级分段模式。
- 声纹对短发言不敏感：某人在会上只说一两句、切不出 3 秒干净音频时，不会自动认出来。
- 跨分片识别时说话人编号可能在同一段里重排；最终整段识别会覆盖，以最终结果为准。
- 语音导入没有断点续传：大文件上传期间关页面就得重传（`MAX_BODY_BYTES` 默认 256MB）。
- 文本导入消耗 LLM token 但不产生录音，`duration` 为 0，概览的「录音总时长」只统计有音频的记录。
- 打包体积 29MB，主要是内置静态 ffmpeg（76MB 未压缩）。
