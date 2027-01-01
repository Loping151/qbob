# 接口文档

本服务对外有三类接口:

1. **OneBot v11**: 反向 WebSocket(主)与 HTTP API, 给 nonebot2 等 OneBot 框架;
2. **透传(QQ 官方协议)**: 给直接对接 QQ 官方 API 的框架;
3. **[管理 REST API](#管理-rest-api)**: 管理台能做的全部操作, 脚本用 API Key 调用。

动作、消息段、事件的逐项支持情况见[支持矩阵](#支持矩阵)。

## ID

| 对象 | OneBot 里的 id | 说明 |
|---|---|---|
| bot 自己 | 15 位数字(`self_id`) | 由 AppID 映射 |
| 用户 | 15 位数字(`user_id`) | 由该 bot 看到的 openid 映射 |
| 群 | 15 位数字(`group_id`) | 由该 bot 看到的 group_openid 映射 |
| 消息 | int32(`message_id`) | 本地自增, 对应平台消息 id |

- 取值范围 `[10^14, 10^15)`, 恰好 15 位, 与真实 QQ 号不重叠。
- 平台给每个 bot 的 openid 不同, 所以**同一个人/群在不同 bot 下 id 不同**; 不同 bot 之间、用户与群之间
  的 id 保证不冲突, 反查一个 id 就能知道它属于哪个 bot。
- 同一 bot 下同一用户/群的 id 永远不变(映射存在数据库里)。
- 真实 openid 可用 `get_additional_user_detail` / `get_additional_group_detail` 取。

## OneBot 反向 WebSocket

每个 bot 可配多个端点(管理台 bot 编辑里的「OneBot v11 反向 WS 端点」), 本服务作为客户端连过去,
断线 5 秒重连。

握手头:

| 头 | 值 |
|---|---|
| `X-Self-ID` | bot 的 15 位 id |
| `X-Client-Role` | `Universal` |
| `User-Agent` | `qqbot-onebot/<版本>` |
| `Authorization` | `Bearer <access_token>`(端点配了 access_token 时) |

- 连上后立即发一个 `meta_event.lifecycle.connect`, 之后每 30 秒一个心跳 `meta_event.heartbeat`。
- 动作帧 `{"action", "params", "echo"}`, 响应原样带回 `echo`; 动作并发处理。
- 动作名的 `_async` / `_rate_limited` 后缀会被忽略(按同步执行)。
- 失败响应 `{"status": "failed", "retcode": N, "message": "..."}`, 常见 retcode:

| retcode | 含义 |
|---|---|
| 1400 | 参数/消息不合法, 或不支持的动作 |
| 1403 | 目标群/用户未启用, 主动消息被拦; 或 bot 没有该操作的权限(如移出群成员的开关没开) |
| 1404 | 目标不存在、bot 已不在该群(随即自动禁用该群)、平台无此能力(「无法实现」), 或平台返回的其它 4xx 错误 |
| 1429 | 同一条消息短时间内在同一个会话里发得太多, 被重复消息闸拦下(默认 120 秒内最多 10 次, 选项 `repeat_guard` / `repeat_limit` / `repeat_window`); 多半是后端插件在循环, 不要重试 |
| 1500 | 平台或本服务内部错误, 可重试 |
| 1502 | 频控或平台暂时故障, 稍后重试(暂时故障默认已在框架内重试过 2 次, 选项 `retry_transient`) |
| 1503 | 该群未开主动消息/全量消息、被禁言、被动回复窗口已过、私聊对方非好友或拒收等 |

内容违规(平台审核不过)也是 1400, 与参数错误靠 `message` 区分: 里面一定带平台错误码与「内容违规」, 后端可据此换图、
换说法或提示用户, 不要原样重发:

| `message` | 场景 |
|---|---|
| `消息不合法: 40034006 消息内容违规` | 发送时被拒 |
| `media upload failed: ... code=40093004 上传内容违规 ...` | 图片、视频、语音、文件上传时被拒 |

消息拆成几条发时, 前面几条可能已经发出。图文卡片被判违规会先改发不带封面的文字, 发出去了就算成功。

### 事件

标准 OneBot v11 事件, 另有:

- 群消息事件总是带一个 `at` bot 的段在前(nonebot 据此判断 `to_me`); 引用消息时 `reply` 段在最前。
- 群消息的 `sender.nickname` 是 QQ 昵称, `sender.card` 是群名片(没设名片时与昵称相同);
  `get_group_member_info` / `get_group_member_list` 的 `card` 取该成员最近一条消息里的群名片, 没有时为昵称。
  私聊消息的 `sender.nickname` 同样是 QQ 昵称。
- 群名、昵称、群名片里的 QQ 小表情(原文是 `<$…>` 标记)换成对应的 emoji, 没有对应的写成 `[名字]`,
  认不出的写成 `[表情]`; 事件、`get_group_info`、`get_stranger_info` 等返回的名字都一样。
- bot 自己发的消息也会作为普通 `message` 事件下发一份(`user_id` = `self_id`), 每 bot 可关。
  发送时给的 `base64://`、本地文件在这份事件里(以及 `get_msg`)换成 QQ CDN 直链、平台签名链接或
  `media://` 引用(可原样再发), 合并转发节点里的也一样, 不回传原始 base64。
- 收到的 markdown 消息(别的 bot 发的)里的图 `![说明 #宽px #高px](地址)` 切成 `image` 段, 其余文字照旧;
  引用这类消息时 `get_msg` 里也是 `image` 段。
- 开了「繁体转简体」插件时, 转过的消息事件在最外层多一个 `t2s_original`: `{"简体文字": "繁体原文"}`, 键值都去掉首尾空白。
  `message`、`raw_message` 仍是简体, 指令照常触发; 要原文的后端拿收到的文字去查, 查不到就用收到的:

  ```python
  original = getattr(event, "t2s_original", None) or {}   # nonebot2; 没转过的消息没有这个字段
  text = original.get(text, text)
  ```
- 按钮点击: `notice_type = "qqbot_interaction"`, 字段 `interaction_id`、`data`(平台原样)、
  `chat_type`、`scene`、`group_id`、`user_id`。本服务已替你回执平台。
  用户在 bot 资料页开关私聊主动消息也走这个通知(`data.resolved.authorize_data`, 开着带 `switch: true`),
  本服务据此更新该用户能不能收主动消息。

## OneBot HTTP API

监听 `http_api_host:http_api_port`(默认 `127.0.0.1:17820`)。

```
POST /{action}            body 为 params, 或 {"params": {...}}
POST /{bot}/{action}      bot = AppID 或 15 位 self_id
GET  同上                 params 走查询串
```

- 鉴权: `Authorization: Bearer <http_api_token>`, 或 `X-Token` 头, 或 `?access_token=`。
  `http_api_token` 在 `data/config.json`, 首次启动自动生成。
- 不指定 bot 时: 只有一个 bot 就用它, 否则用默认 bot(选项 `default_bot`), 都没有则 404。
- 返回体与 OneBot 响应一致。

```bash
curl -s -H "Authorization: Bearer $TOKEN" -d '{"group_id": 100000000000002, "message": "hi"}' \
  http://127.0.0.1:17820/send_group_msg
```

## 扩展动作

### `get_additional_user_detail`

参数 `user_id`、`size`(0 原图 / ≤100 小图 / 其它 640, 默认 640)。

```json
{
  "user_id": 100000000000003,
  "platform": "qqbot",
  "nickname": "",
  "avatar": {"type": "url", "data": "https://q.qlogo.cn/qqapp/<appid>/<openid>/640", "size": 640},
  "openid": "<真实 openid>",
  "union_openid": "",
  "appid": "<AppID>",
  "kind": "user"
}
```

`kind` 为 `user` 或 `bot`(查 bot 自己时)。`union_openid` 只在 bot 绑定了第三方应用时有值。

`avatar.data`: 优先用平台给的头像链接(`thirdqq.qlogo.cn`, 带签名、会换): 私聊过的用户按官方用户资料接口取最新的
(缓存 10 分钟, `no_cache` 强制刷新), 其他人用随消息下发的; 适配器验过能打开才返回, 没有或已失效时为上面的
`q.qlogo.cn/qqapp/...`。两者是同一张图。

任意一条连接都能查任意虚拟号, `appid` 是该号所属 bot 的 AppID, 不一定是发起查询的这条连接。

### `get_additional_group_detail`

参数 `group_id`, 返回 `group_id`、`platform`、`group_name`、`member_count`、`openid`、`appid`。

## 自动建议

QQ 私聊消息下方可以带几条可点的建议(类似「你可能想问」), 用户点一下就以自己的身份把这句话发给 bot,
bot 收到的是一条普通私聊消息, 与用户手打的没有区别。用扩展段 `suggest` 发, 一条建议一个段, 和正文放在同一条消息里:

```json
[
  {"type": "text", "data": {"text": "答错啦，正确答案是 A"}},
  {"type": "suggest", "data": {"text": "再来一道高考题"}},
  {"type": "suggest", "data": {"text": "换一道难点的压轴题"}},
  {"type": "suggest", "data": {"text": "不刷啦"}}
]
```

CQ 码写法 `[CQ:suggest,text=再来一道高考题]`。

- 只在私聊生效。平台文档只在私聊与流式消息接口里列了这个字段; 群聊实测接口接受但不显示, 所以群消息里的 `suggest` 段直接丢掉, 正文照发(只有 `suggest` 段的消息为空, 回 1400);
- 每条消息最多 3 条, 多的丢掉; 每条最多 20 字, 超出截断; 空文本忽略;
- 建议挂在这条消息发出去的最后一个文字气泡上。正文与图片本来合成一个气泡时, 文字拆出来接在图片后面单发;
  消息里没有文字(只有图片等)时挂不上, 丢掉;
- 带建议的长文本不转图片(建议只能挂在文字消息上);
- 与 `is_wakeup` 可同时用。

## 图文卡片

QQ 的图文卡片: 标题 + 简介 + 一张封面, 点卡片打开链接。用标准的 `share` 段发, `image` 扩展成可以传多种形式:

```json
{"type": "share", "data": {
  "url": "https://example.com/post",
  "title": "标题",
  "content": "简介",
  "image": "https://example.com/cover.jpg"
}}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `url` | ✅ | 点卡片打开的地址, 必须 https |
| `title` | | 超过 50 字截断; 留空写「链接」(`music` 写「音乐」) |
| `content` | | 简介, 超过 200 字截断; 换行在卡片上显示不出来, 会换成空格; 留空写 `url` 的域名 |
| `image` | ✅ | 封面。`http(s)://` 外链原样交给平台; `base64://`、`file://`、本机绝对路径由本服务处理(动图取首帧, 长图只取顶部, 高宽比夹在 1:2 ~ 4:3)后: 群聊上传给 QQ 用 CDN 直链(需要近 45 分钟内收到过群图); 否则经公网地址给平台下载, 要配好网页地址(插件「合并转发转网页」的网页地址, 或 `forward_base_url` / `public_base_url`) |

也会发成卡片的:

- `music`(`type: custom`): `url` 跳转、`title`、`content`(歌手)、`image` 封面, 规则同上; `audio` 用不上。
  只给 id 的平台音乐(`type` 为 `163` / `qq`)没有封面, 发链接。
- `json` 卡片: 小程序取 `meta.detail_1`(标题 `desc`、简介是小程序名 `title`、跳转 `qqdocurl`、封面 `preview`),
  新闻 / 音乐取 `meta.news` / `meta.music` 的 `title`、`desc`、`jumpUrl`、`preview`。
- 群聊合并转发: 标题「聊天记录」, 简介是条数与图片数, 封面取第一张图, 没有图就把前几条文字渲染成图;
  点开经腾讯文档的外链跳转页(docs.qq.com/scenario/link.html?url=…)到本服务的网页(插件「合并转发转网页」的「使用腾讯文档跳转」, 默认开)。

发不成卡片(跳转不是 https、没有封面、本地图既传不了 QQ 又没配公网地址)时发「标题 + 链接」;
平台拒收(封面拉不到等)时自动改发同样的文字, 落库与引用回查都按实际发出的算。

平台限制(实测):

- 卡片单独成一条消息, 同一条 OneBot 消息里的其它文字、图片拆到前后各自发。
- 卡片不能带引用: 带了客户端只显示「请使用新版手机QQ进行查看」。`reply` 照常挂在第一条消息上, 第一条是卡片时丢掉引用。
- 封面由平台在发送时下载一次, 超时很短: 对方拦爬虫(如回 429)、或经内网穿透太慢, 就发不成卡片, 退回文字。
- 点卡片打开的地址后面会被 QQ 加上 `?qq_aio_chat_type=N`。卡片跳到一般网站时, QQ 内置浏览器可能只显示
  「如需浏览，请使用浏览器访问」, 要复制到浏览器; 同一网址发成链接则提示「无法确认该网页的安全性」, 点继续可打开。
  聊天记录卡片默认经腾讯文档的外链跳转页 `https://docs.qq.com/scenario/link.html?url=<编码后的网址>` 打开, 可在 QQ 内直接浏览。

## 支持矩阵

平台能力有限, 能做的直接做, 做不到但能用消息顶上的**降级**实现, 做不到的标**无法实现**:
调用时静默(不发任何消息), 返回 `retcode=1404`。纯装饰性的动作(表情回应等)即使降级失败也返回成功,
免得插件因为一个回执中断。

### 动作

| 动作 | 支持 | 说明 |
|---|---|---|
| `send_msg` / `send_group_msg` / `send_private_msg` | ✅ | 见下方消息段; 被动回复/主动消息自动选择: 群里 60 分钟内的消息都能当被动回复的凭据(每条 5 次), 私聊 60 分钟(每条 4 次), 私聊没有自己的凭据时借对方 60 分钟内在群里发的消息(次数与群内回复共用), 都没有才发主动消息。私聊可加 `is_wakeup: true` 按官方的互动召回消息发: 用户主动找过 bot 之后的 30 天内, 当天 / 1-3 天 / 3-7 天 / 7-30 天四个周期各能发一条; 不用被动回复名额, 发不发得出由平台判。群聊带它、或消息要拆成多条时回 1400(一个周期只收一条), 不发 |
| `send_group_forward_msg` / `send_private_forward_msg` / `send_forward_msg` | 降级 | 群聊转为一页网页, 群里发一张「聊天记录」卡片, 经腾讯文档跳转打开(插件「合并转发转网页」; 关掉跳转则默认发链接)。私聊、插件关闭、没有可用网页地址、或不含媒体的兑换码类内容时逐条发送 |
| `delete_msg` | ✅ | 撤回; 一条消息被拆成多条时整批撤。bot 非群管时仅 2 分钟内; 撤别人的消息要 bot 是群管、群主给机器人开着「撤回他人消息」, 且对方不是群主/管理员。消息已被群里别人撤回、或之前撤过, 也按成功算 |
| `get_msg` / `get_forward_msg` | ✅ | 读本地记录(默认保留 7 天) |
| `get_group_msg_history` / `get_friend_msg_history` | ✅ | 同上 |
| `get_login_info` / `get_status` / `get_version_info` | ✅ | |
| `get_stranger_info` | ✅ | 只有昵称, 其余字段为空。私聊过的用户按官方用户资料接口取最新昵称(缓存 10 分钟, `no_cache` 强制刷新) |
| `get_friend_list` | 降级 | 消息保留期内私聊过的用户 |
| `get_group_info` | ✅ | 官方接口: 群名、人数, 另带 `owner_id`(群主, 查不到为 0) |
| `_get_group_notice` / `get_group_notice` | ✅ | 群公告与入群须知(新的在前, 入群须知排最前), 最多 200 条。格式同 go-cqhttp: `sender_id` / `publish_time` / `message.text` / `message.images[]`(`id` 图片 ID, 可拼 `https://gdynamic.qpic.cn/gdynamic/{id}/628`; `height` / `width` 平台不给, 填 `"0"`); 另带 `message.images[].url`(直链) / `sender_name` / `pinned` / `read_count` / `type`(`announcement` 公告, `instruction` 入群须知)。bot 没有该接口权限时返回空列表 |
| `get_group_at_all_remain` | ✅ | 今天还能否 @全体: bot 是群管、群主没关掉机器人的「@全体成员」权限且当天没用过为 1, 否则 0 |
| `get_group_list` | 降级 | 见过且已启用的群 |
| `get_group_member_info` | 降级 | bot 自己的角色走官方接口(缓存 5 分钟, `no_cache` 强制刷新, 同群 30 秒内只查一次); 其他成员来自发言缓存, 群主在查过 `get_group_info` 后没发过言也标得出 |
| `get_group_member_list` | 降级 | 近 90 天发言过的成员, 最近发言的在前 |
| `set_group_ban` | ✅ | 禁言单个成员(bot 须为群管) |
| `set_group_kick` / `set_group_kick_members` | ✅ | 移出群成员, `user_id` 可传数组, 每批 20 人。需机器人管理端开「移除群成员」且群主给机器人开这个权限, 没开回 1403。`reject_add_request` 不生效(群黑名单接口只对白名单 bot 开放) |
| `set_group_add_request` | ✅ | 入群申请审批 |
| `set_friend_add_request` | 降级 | 平台无好友申请, 直接返回成功 |
| `upload_group_file` / `upload_private_file` | ✅ | 以文件消息发出 |
| `get_file` / `get_image` / `get_record` / `get_group_file_url` / `download_file` | ✅ | 本地文件不对外提供下载地址: `get_file` 给本地路径(可要 base64), `get_group_file_url` 返回 1404 |
| `can_send_image` / `can_send_record` | ✅ | 恒为可发(媒体走分片直传) |
| `.handle_quick_operation` | ✅ | 回复/撤回/移出/禁言/审批 |
| `group_poke` / `friend_poke` / `send_poke` | 降级 | 发一条「@对方 戳了戳你」 |
| `set_msg_emoji_like` | 降级 | 引用那条消息回一个 emoji |
| `mark_msg_as_read` 等已读类 / `set_restart` / `clean_cache` | 降级 | 直接返回成功 |
| `get_group_honor_info` / `get_essence_msg_list` / `get_group_essence` / `get_group_system_msg` / 群文件列表类 / `get_online_clients` | 降级 | 返回空数据 |
| `get_additional_user_detail` / `get_additional_group_detail` | ✅ | 扩展: 头像地址与真实 openid, 见[扩展动作](#扩展动作) |
| `set_group_whole_ban` / `set_group_admin` / `set_group_card` / `set_group_name` / `set_group_leave` / `set_group_special_title` / `set_group_portrait` / 匿名类 | 无法实现 | |
| 群公告写 / 精华消息写 / 群文件管理 | 无法实现 | |
| `send_like` / `delete_friend` / `ocr_image` / `get_mini_app_ark` / `get_cookies` / `get_csrf_token` / `get_credentials` / 资料与状态设置 / AI 声聊 | 无法实现 | |
| 其它未列出的动作 | 不支持 | 返回 `retcode=1400 unsupported action` |

### 消息段(发送)

| 段 | 支持 | 说明 |
|---|---|---|
| `text` | ✅ | 超长时按插件转图片(默认正文超过 300 字, 或代码块超过 15 行; 代码块不看字数, 但 bot 关了 markdown 时整条按字数算); 长链接按插件收短(代码块与行内代码里的不动); 带 LaTeX 公式(`$..$`、`$$..$$`、`\(..\)`、`\[..\]`, 代码里的不算)时走 markdown 原样发, QQ 会排版(纯文本消息里不会), 长了也不转图; bot 关了 markdown 时原样发纯文本 |
| `image` / `mface` | ✅ | 群里(需开 Markdown)文字、@ 与图片混排时按段的先后合成一条, 图写进 markdown(平台会转存; 超过 2.5MB 的静态图先压成 JPEG, WEBP 等格式先转成 JPEG 或 PNG), 一条最多 8 张; 长图(高超过宽 3 倍)裁切显示成 90×120, 点开是整张; 动图不写进 markdown(在手机上只显示第一帧, 点开才播), 近 45 分钟没收到过群图(拿不到直链密钥)等时也写不进去。私聊、只有图、动图或写不进去时一条消息带一张图, 文字与最近的图同一气泡, QQ 总把字显示在图下面 |
| `suggest` | ✅ 扩展 | 私聊消息下方的自动建议, 见[自动建议](#自动建议); 群聊丢弃 |
| `record` | ✅ | 非 silk 自动转码 |
| `video` / `file` | ✅ | |
| `reply` | ✅ | 真引用 |
| `at` | 降级 | 群聊用 markdown 真 @(需开 Markdown); 私聊或关闭时为「@昵称」文本。可与图片同一条, 见 `image` |
| `at`(全体) | 降级 | bot 是群管、群主没关掉机器人的「@全体成员」权限且开 Markdown 时真 @全体, 平台限每群每天 1 次(北京时间); 用过、非群管、权限没开或被拒时为「@全体成员」文本 |
| `face` | 降级 | 对应 emoji, 没有则 `[表情名]` |
| `poke` | 降级 | 「@对方 戳了戳你」 |
| `share` / `music`(自定义) / `json`(小程序、新闻、音乐卡片) | 降级 | 有 https 跳转和封面时发[图文卡片](#图文卡片), 否则标题 + 链接 |
| `music`(平台 id) / `xml` | 降级 | 标题 + 链接 |
| `node` / `forward` | 降级 | 同转发动作 |
| markdown 图片 `![](url)` | 降级 | 抽出来当原生图片发 |

### 事件(接收)

| 事件 | 支持 | 说明 |
|---|---|---|
| 群消息 / 私聊消息 | ✅ | 含 `at`、`reply`、`image`、`record`、`video`、`file`、`face`、`forward`(聊天记录)、`json`(卡片) |
| bot 自己发的消息 | ✅ | 平台不回显, 由本框架合成(每 bot 可关) |
| `group_increase` / `group_decrease` | ✅ | bot 入群/退群、成员入群/退群。bot 退群(`kick_me`)下发后该群自动禁用, 重新拉进群要再 `启用` |
| `friend_add` | ✅ | 用户添加 bot |
| `request.group.add` | ✅ | 入群申请 |
| `group_admin` | ✅ | 成员被设为/取消管理员(`set` / `unset`); 平台文档只说 bot 自己的角色变了才推 |
| `notify.poke` | ✅ | 戳一戳: `user_id` 戳的人, `target_id` 被戳的人(戳 bot 时等于 `self_id`), 群聊带 `group_id`。不会再收到「某某戳了戳你」这条文字消息。群里回应它时用同群其它消息的被动回复名额, 没有才发主动消息(拿戳一戳本身回复, 平台会自动 @ 戳的人) |
| 按钮点击 | ✅ | 私有 notice `qqbot_interaction` |
| 撤回、禁言、群名片变更等通知 | 无法实现 | 平台不推送 |

## 透传(QQ 官方协议)

给直接对接 QQ 官方 API 的框架用, 挂在 HTTP API 同一个端口的 `/qqapi/` 下。框架里 bot 的 AppID /
AppSecret 照填真实值, 只把两个地址指过来:

| 框架配置 | 值 |
|---|---|
| 获取 token 的地址 | `http://<host>:17820/qqapi/app/getAppAccessToken` |
| API 根地址 | `http://<host>:17820/qqapi/` |

nonebot-adapter-qq 对应 `QQ_AUTH_BASE` 与 `QQ_API_BASE`。

### 鉴权

`POST /qqapi/app/getAppAccessToken`, body `{"appId", "clientSecret"}`, 与平台同形。校验通过后返回
平台真实的 `access_token` 与剩余 `expires_in`。之后的请求带 `Authorization: QQBot <token>`,
本服务靠这个 token 认出是哪个 bot。

### API

`/qqapi/` 下除了下面两个网关路径, **任何路径**都原样转发给平台(GET/POST/PUT/PATCH/DELETE; 方法、查询串、body、
Content-Type 不变), 响应原样返回。平台新出的接口不需要本服务更新。

透传侧发的消息不经本服务记账(被动回复的 `msg_seq`、消息落库), 与 OneBot 后端回复同一条消息时
`msg_seq` 可能冲突, 需要框架自己处理。

### 事件: 网关

`GET /qqapi/gateway` / `GET /qqapi/gateway/bot` 返回本服务的 ws 地址(`/gateway/bot` 带
`shards: 1` 与 `session_start_limit`)。连上后是标准流程:

1. 服务端 `{"op": 10, "d": {"heartbeat_interval": 41250}}`
2. 客户端 Identify `{"op": 2, "d": {"token": "QQBot <token>", "intents": N, "shard": [0, 1]}}`
   → 服务端 `READY`(`session_id`、`user`); token 不对回 `{"op": 9, "d": false}`
3. 心跳 `{"op": 1}` → `{"op": 11}`; 超过 120 秒没有心跳断开
4. 断线后 Resume `{"op": 6, "d": {"token", "session_id", "seq"}}` 补发错过的事件(会话保留 10 分钟、
   最多 500 条)并回 `RESUMED`

事件帧与平台一致: `{"op": 0, "s": 序号, "t": 事件类型, "d": 平台原始数据, "id": 事件 id}`。
`intents` 按平台的位过滤群/单聊、群成员、互动三类事件, 传 0 则全要。

### 事件: 回调

bot 编辑里填「透传回调地址」后, 每个事件以平台 webhook 同款格式 POST 过去:

- body: `{"op": 0, "id", "t", "d"}`
- 头: `X-Bot-Appid`、`X-Signature-Timestamp`、`X-Signature-Ed25519`(Ed25519, 种子为 bot secret
  重复拼到 32 字节, 签名内容为 timestamp + body)、`User-Agent: QQBot-Callback`
- 不重试, 失败只记日志。

### 下发范围

与 OneBot 后端同一道闸:

- 消息: 只在它会下发给 OneBot 后端时透传(群已开主动消息/全量消息、已启用、未被内置指令消费);
- bot 入/退群、成员变动、入群申请、好友添加、按钮点击: 同上;
- 其它事件(开关通知、群设置/权限/角色变更、订阅状态、平台新增的未知事件): 该群/用户过名单(需要启用的群已启用、没被禁用)即透传。

## 管理 REST API

管理台的每个操作都是这里的一个接口, 用 API Key 可以全部调用。

- 地址: 管理面 `http://127.0.0.1:17810`(`admin_host:admin_port`), 或公网面加 `/admin` 前缀, 如 `https://bot.example.com/admin/api/status`。
- 请求体与响应都是 JSON(上传、媒体除外)。失败时 HTTP 状态码为 4xx/5xx, 原因在 `{"detail": "..."}`:
  400 参数不对, 401 没带凭据或凭据无效, 403 权限不足, 404 对象不存在, 409 冲突(重名等), 502 上游(QQ、BotShepherd)出错。

### API Key

管理员在管理台「设置 → API Key」新建, 请求带上头 `Authorization: Bearer <key>`:

```bash
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:17810/api/status

curl -s -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"appid": "1020000000", "chat_type": "group", "peer_id": 100000000000002, "message": "hi"}' \
  http://127.0.0.1:17810/api/chat/send
```

- Key 等同创建它的账号登录, 包括管账号和管 Key。账号降级, Key 跟着降级; 账号删除, Key 一并删除; 改密码不影响 Key。
- 明文只在创建时给一次, 库里只存哈希; 丢了就删掉重建。
- 停用、删除立即生效。用 Key 做的写操作在日志里记一行(Key 名、账号、接口)。
- 与 OneBot HTTP API 的 `http_api_token` 是两回事, 不通用。

不用 Key 也可以 `POST /api/login` 拿会话 cookie, 有效期 7 天, 服务重启即失效。

### 接口

「角色」是所需的最低角色(只读 < 高级 < 管理员), 管理员创建的 Key 都够用。带 `limit` / `offset` 的列表接口返回 `{"items", "total"}`。
`appid` 是 bot 的 AppID, 各种 `*_id` 是 [15 位 id](#id)。

**账号与 Key**

| 接口 | 角色 | 说明 |
|---|---|---|
| `POST /api/login` | - | `{"username", "password"}`, 种会话 cookie |
| `POST /api/logout` | - | 注销当前会话 cookie(对 Key 无作用) |
| `GET /api/me` | 只读 | 当前账号与角色 |
| `POST /api/me/password` | 只读 | 改自己的密码: `{"old", "new"}` |
| `GET /api/users` | 管理员 | 账号列表 |
| `POST /api/users` | 管理员 | `{"username", "password", "role"}`, `role` 为 `user` / `advanced` / `admin` |
| `PUT /api/users/{username}` | 管理员 | 改 `password` / `role`, 给哪个改哪个; 该账号的登录会话全部下线 |
| `DELETE /api/users/{username}` | 管理员 | 删账号与它的 Key; 不能删自己 |
| `GET /api/keys` | 管理员 | Key 列表(不含明文) |
| `POST /api/keys` | 管理员 | `{"name"}`; 返回 `{"id", "key"}`, 归当前账号 |
| `PUT /api/keys/{key_id}` | 管理员 | `{"enabled": true/false}` 启停 |
| `DELETE /api/keys/{key_id}` | 管理员 | 删 Key |

**Bot**

| 接口 | 角色 | 说明 |
|---|---|---|
| `GET /api/bots` | 只读 | 配置列表; 可选 `q` 搜索、`grp`、`tag`。不传 `limit` 时直接返回数组。`backend` 是现在用的后端预设名(空 = 不是任何预设; 只读账号没有这一项), `group_stats` 是 `{total, disabled, noncompliant, admin}` 各类群的数量(没运行时为 null), `last_msg_at` 是最后一条消息的时间戳(0 = 没有记录)。非管理员看不到 `secret` |
| `POST /api/bots` | 高级 | 新建, `appid` 与 `secret` 必填, 其余见下 |
| `PUT /api/bots/{appid}` | 高级 | 改配置, 只传要改的字段; 保存后自动重载 |
| `DELETE /api/bots/{appid}` | 管理员 | 删 bot 与它的全部数据; `?drop_backend=1` 时连 BotShepherd 里的连接一起删 |
| `POST /api/bots/{appid}/reload` | 高级 | 重载 |
| `POST /api/bots/{appid}/sync_identity` | 高级 | 重新拉取名字、头像、QQ 号 |
| `GET /api/bots/{appid}/groups` | 只读 | 群状态, `limit` / `offset` |
| `POST /api/bots/{appid}/refresh_group_state` | 高级 | 重新查询一个群的状态: `{"group_id"}` 或 `{"openid"}` |
| `POST /api/qrconnect/start` | 高级 | 发起扫码接入, 返回 `task_id`、`connect_url`、二维码 SVG |
| `GET /api/qrconnect/poll/{task_id}` | 高级 | 轮询扫码结果, `status` 为 `pending` / `expired` / `exists` / `ready`; `exists` 是已有的 bot, 已换上新 secret 并启用, 带 `name`、`online`、`message`; `ready` 时带 `appid` 与 `secret`, 再调 `POST /api/bots` 建 |
| `GET /api/groups` | 只读 | bot 分组 |
| `POST /api/groups` | 高级 | 新建: `{"name"}` |
| `PUT /api/groups` | 管理员 | 改名 `{"old", "new"}`; 设为默认 `{"name", "default": true}` |
| `DELETE /api/groups/{name}` | 管理员 | 删分组, 里面的 bot 挪进默认分组 |

bot 的可写字段:

| 字段 | 值 |
|---|---|
| `name`, `notes`, `grp`, `secret` | 字符串; 改 bot 时 `secret` 留空即不改 |
| `enabled`, `markdown_enabled`, `report_self_message` | 布尔 |
| `event_mode` | `websocket` / `webhook` |
| `group_list_mode` | `white`(启用的群才响应) / `black`(默认响应) |
| `onebot_endpoints` | `[{"url": "ws://...", "access_token": "..."}]` |
| `superusers` | 15 位 id 的数组 |
| `tags`, `passthrough_webhooks` | 字符串数组 |

**名单、ID 与消息**

| 接口 | 角色 | 说明 |
|---|---|---|
| `GET /api/access` | 只读 | 黑白名单; 可选 `bot_appid`、`q`、`limit`、`offset` |
| `POST /api/access` | 高级 | 加一条: `bot_appid`(必填, 没这个 bot 回 404), `chat_type`(`group` / `private`), `list_type`(`white` / `black`), `virtual_id` 或 `openid`, 可选 `note` |
| `POST /api/access/toggle` | 高级 | 启停一个会话: `{"bot_appid", "chat_type", "openid", "enable"}` |
| `DELETE /api/access/{entry_id}` | 高级 | 删一条 |
| `GET /api/idmap` | 只读 | 15 位 id 与 openid 对照; 可选 `q`、`kind`(`user` / `group` / `bot`)、`limit`、`offset` |
| `GET /api/messages` | 高级 | 消息记录(摘要); 可选 `appid`、`chat_type`、`q`、`limit`、`offset` |
| `GET /api/messages/{mid}` | 高级 | 单条详情; `mid` 即 OneBot 的 `message_id` |
| `GET /api/stats` | 只读 | 统计; 可选 `days`(1~90, 默认 7)、`appid` |

**聊天**

| 接口 | 角色 | 说明 |
|---|---|---|
| `GET /api/chat/peers` | 高级 | 会话列表: `appid`, 可选 `q`、`limit`、`offset` |
| `GET /api/chat/messages` | 高级 | 会话里的消息: `appid`, `chat_type`, `peer_id`; `before` / `after` 传 `mid` 翻页或取增量 |
| `GET /api/chat/forward` | 高级 | 展开收到的聊天记录: `appid`, `id` |
| `POST /api/chat/send` | 高级 | 发消息: `{"appid", "chat_type", "peer_id", "message"}`, `message` 同 OneBot(字符串或消息段数组); 返回 `message_id` |
| `POST /api/chat/upload` | 高级 | multipart 上传, 字段 `file`, 最大 200MB; 返回的 `url` 填进消息段的 `file`, 按媒体保留时长过期 |
| `POST /api/chat/recall` | 高级 | 撤回: `{"appid", "mid"}` |
| `POST /api/chat/mute` | 高级 | 禁言: `{"appid", "peer_id", "user_id", "duration"}`, 秒, 0 为解除 |
| `POST /api/chat/kick` | 高级 | 移出群成员: `{"appid", "peer_id", "user_id"}` |
| `POST /api/chat/refresh_peer` | 高级 | 重新拉取群名与人数: `{"appid", "chat_type", "peer_id"}` |
| `GET /api/chat/audio` | 高级 | 把语音转成 mp3: `url` |
| `GET /api/media/{token}` | 高级 | 取本地媒体文件 |

**设置与运行**

| 接口 | 角色 | 说明 |
|---|---|---|
| `GET /api/status` | 只读 | 运行状态与版本; 可选 `appids`(逗号分隔)、`with_groups=1` |
| `GET /api/options` | 只读 | 全局选项 |
| `PUT /api/options` | 管理员 | 改选项, 只传要改的字段, 即时生效 |
| `GET /api/plugins` | 只读 | 插件列表与配置项 |
| `PUT /api/plugins/{name}` | 管理员 | `{"enabled", "config"}`, 都可选 |
| `POST /api/plugins/reload` | 管理员 | 重新加载插件 |
| `GET /api/provision/config` | 高级 | 后端预设; 可选 `appid`, 多返回 `_current`: 这个 bot 现在的下游 `targets` 与对应预设名 `profile`(不是任何预设时为空) |
| `PUT /api/provision/config` | 管理员 | 整份覆盖: `{"mode", "bs", "profiles"}`, 先取再改 |
| `POST /api/provision/bs_credential` | 管理员 | 填 BotShepherd 的 API Key: `{"api_key"}`, 验证通过才存, 空串为清除 |
| `POST /api/provision/run` | 高级 | 按预设给还没有后端的 bot 配后端: `{"appid"}`, 可选 `profile`、`description`、`grp` |
| `POST /api/provision/retarget` | 高级 | BotShepherd 模式下按预设改下游: `{"appid", "profile"}` |
| `GET /api/storage` | 高级 | 存储占用 |
| `POST /api/storage/cleanup` | 管理员 | `{"target"}`: `expired` / `logs` / `unparsed` / `vacuum` |
| `POST /api/update/check` | 管理员 | 检查更新 |
| `POST /api/update/pull` | 管理员 | 拉取更新, 重启后生效 |
