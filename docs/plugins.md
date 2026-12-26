# 插件开发

插件用来改写**收发的内容**: 发出去之前换个样子(转图片、转网页、改链接), 或者下发给 OneBot 后端
之前改/丢事件; 也可以接手框架不下发的消息(比如群没开权限时提示一句)。内置插件(长文本转图片、合并转发转网页、长链接收短、繁体转简体)就是这么实现的, 源码在
`qqbot_onebot/plugin/built-in/`, 可以照着写。

> **理念: 复杂插件不应在适配器侧实现。适配器做好适配器即可。**
>
> 这里的插件只做「把消息在 QQ 上呈现得更好」这一层的事: 格式转换、平台限制的变通。
> 指令、对话、数据处理、调外部服务这些业务逻辑一律写在后端框架(nonebot2 等)里 ——
> 那边有完整的生态、隔离和热重载, 而适配器出了问题会拖垮所有 bot 的收发。

插件不是 OneBot 插件: 它跑在本服务进程里, 看到的是 OneBot 消息段与平台消息体, 用不着也碰不到
具体业务。

## 放在哪

```
qqbot_onebot/plugin/
├── __init__.py          插件运行时(Plugin / ConfigField / 钩子调度)
├── built-in/            内置插件, 随仓库发布
├── my_plugin.py         单文件插件
└── my_folder/           文件夹插件(可以拆多个模块, 相对导入可用)
    ├── __init__.py
    └── helper.py
```

`qqbot_onebot/plugin/` 下除了 `__init__.py` 和 `built-in/` 都已 gitignore。名字以 `_` 或 `.` 开头的
文件/文件夹不加载。

## 最小例子

```python
# qqbot_onebot/plugin/signature.py
from qqbot_onebot.plugin import ConfigField, Plugin

plugin = Plugin(
    name="signature",                 # 唯一名字, 开关与配置按它存
    title="消息落款",                  # 管理台显示
    description="在每条群消息末尾加一行落款",
    config=[ConfigField("text", "落款", default="—— 来自机器人")],
    default_enabled=False,            # 装上先不开, 去管理台打开
)


@plugin.hook("message_out")
async def add_signature(ctx, message):
    if ctx.chat_type != "group":
        return None                   # None = 不改
    return message + [{"type": "text", "data": {"text": "\n" + plugin.config["text"]}}]
```

放进去后, 管理台「设置 → 插件」点「重新加载」, 它就出现在列表里; 打开开关即生效(改开关、配置、重新加载都需要管理员账号)。

模块里必须有一个模块级变量 `plugin`, 是 `Plugin` 实例。

## 钩子点位

每个钩子是 `async def f(ctx, …)`。返回 `None` 表示不改, 交给下一个插件。

| 点位 | 参数 | 返回 | 跑法 |
|---|---|---|---|
| `message_out` | `message`: 要发的整条 OneBot 消息(段列表, 已规范化) | 新的段列表 | 依次改写 |
| `text_out` | `text`: 单个文本段的内容 | 它的 markdown 版本(纯文本版不变) | 依次改写 |
| `forward_out` | `nodes`: 群聊合并转发的节点列表 | `(纯文本, markdown)` 或一个字符串, 用它代替整份转发; 也可以是图文卡片 `{"card": {...}, "plain": ..., "md": ...}`(`card` 即平台请求体的 card 字段, 见 `core/cards.py`; 卡片被拒时改发 plain/md) | 第一个接手的算 |
| `payload_out` | `payload`: 一条平台消息体(`msg_type`/`content`/`markdown`…) | 若干条消息体的列表 | 第一个接手的算 |
| `event_in` | `event`: 要下发给 OneBot 后端的消息事件 | 新事件; `False` = 不下发 | 依次改写 |
| `message_blocked` | `event`: 收到了但不下发给后端的消息事件(形状同 `event_in`) | 不用返回 | 逐个通知 |

- 「依次改写」: 前一个插件的结果传给下一个; 「第一个接手的算」: 有插件返回非 `None` 后, 后面的不再问;
  「逐个通知」: 每个插件都调一次, 返回值不用。
- 顺序: `Plugin(priority=…)` 小的先跑(默认 100), 同优先级内置插件在前, 再按名字。
- `payload_out` 只在允许改写时调用(内置指令的回复不走这里, 比如启用码要能复制)。
- `payload_out` 返回的消息体可以带两个框架自用的键(不发给平台): `_parts` 是发不出去时改发的原消息体列表;
  `_cdn_urls` 是 `{原图地址: QQ 直链}`, 把图写进 markdown 时带上, 消息记录和回报给后端的就是直链。
- `forward_out` 群聊、私聊都会调用(内置的转网页插件只接群聊); 没有插件接手就逐条摊平发送。
- `event_in` 只改 OneBot 那一份, 透传给 QQ 协议框架的原始事件不受影响。
- `message_blocked` 见[下发不了的消息](#下发不了的消息)。
- 内置插件互相不依赖, 关掉任何一个都有退路(原样发送)。

### ctx

`HookContext`:

| 字段 | 说明 |
|---|---|
| `ctx.bot` | 当前 bot 实例(`BotInstance`), 常用: `appid`、`self_id`、`name`、`cfg`、`sender`、`db`、`idmap`、`media` |
| `ctx.chat_type` | `group` / `private` |
| `ctx.peer_openid` | 群或用户的 openid(`text_out`、`event_in` 里为空) |
| `ctx.plan` | 只在 `forward_out` 里有: 当前的发送计划 |
| `ctx.blocked` | 只在 `message_blocked` 里有: 为什么没下发, 见下节 |
| `ctx.reply` | 只在 `message_blocked` 里有: `await ctx.reply(message, text_image=True)` 引用这条消息回复, 见下节 |

`ctx.bot` 下的对象是框架内部实现, 没有兼容承诺; 用之前看一眼源码。

### 在 markdown 里放图

群聊里 `await ctx.bot.sender.md_image(ctx.peer_openid, 图片字节, size=(宽, 高))` 把图传给平台, 返回
`(能直接写进 markdown 的 "![图片 #宽px #高px](直链)", 直链)`; `size` 是显示大小, 不给按原图(长图按 90×120), 也可以给 `box=(宽, 高)` 让大图按比例缩进去; 比例跟原图不同时客户端居中裁切, 点开仍是整张。返回 `None`
就是没把握显示出来(近 45 分钟没收到过群图、超过 8MB 的动图、动态 WEBP 等), 要自己备好退路。动图放得进去, 但手机上只显示第一帧, 点开才播。
发送时平台转存图片偶尔失败, 框架会重试, 仍不行就改发这条的纯文本版(图不在里面)。同一行写几张就横着排, 也能放进表格。

别的写法的 markdown 图片(外站地址、不带宽高)会被抽出来当原生图片另发。

## 下发不了的消息

框架收到消息但不交给 OneBot 后端时, 调 `message_blocked`:

| `ctx.blocked["reason"]` | 情况 |
|---|---|
| `noncompliant` | 群没开「主动发言」或「接收全部消息」(后者看全局选项「要求接收全部消息」) |
| `not_enabled` | 群未启用(白名单模式没 `启用`, 或被禁用), 私聊对象在黑名单 |
| `quota` | 该群主动消息日配额用完, 静默中 |

- 群未启用时只通知 **@bot 的消息**, 闲聊照旧不落库、不建 id 映射。一个群同时未启用又不合规, 按 `noncompliant` 报。
- 被内置指令(`获取信息` 等)处理掉的消息不算, 不通知。
- 没有开着的插件挂这个点位时, 框架照旧处理, 不会多落库或多查状态。挂了的话, 不合规群里 @bot 的消息会先复查一次群状态(同群 30 秒内最多一次), 刚开完权限的群马上就能恢复。

`ctx.blocked` 的其余字段(群聊才有的标了 *):

| 字段 | 说明 |
|---|---|
| `enabled` | 群/私聊对象当前过不过名单 |
| `compliant`* | 群是否合规(主动发言已开, 且按全局选项开了接收全部消息) |
| `state_known`* | 群状态有没有可信来源(接口查成功过或收到过开关事件); `False` 时下面几项是默认值, 别据此提示 |
| `allow_proactive`* | 主动发言开没开 |
| `recv_msg_setting`* | 平台给的接收设置: `all` / `only_mention` / `mention_and_context`, 没查到为空 |
| `recv_all`* | 是否接收全部消息(平台说的, 或收到过非 @ 消息推断出的) |
| `require_recv_all`* | 全局选项「要求接收全部消息」开没开 |
| `bot_role`* | bot 在群里的角色: `owner` / `admin` / `member`, 没查到为空 |

`ctx.reply(message, text_image=True)` 引用这条消息回复, `message` 与 OneBot 的 `message` 参数同样写法(字符串或段列表),
返回框架消息 id:

- **只用被动回复凭据**(这条消息, 或同一会话里还在有效期内的消息), 没有就抛 `SendError`(retcode 1503), 不会变成主动消息;
  被动回复不需要主动消息权限, 没开主动发言的群里也发得出去。
- 不合规或未启用的会话里, 这条回复不回报给后端(自身消息)。
- 与普通发送一样走 `message_out` 等插件; `text_image=False` 时不跑 `payload_out`(内容要原样发, 比如指令标签)。
- 发送失败、钩子出错都只记日志; 想自己处理就 `try` 住。

例子: 不合规群里群主/管理员 @bot 时提示要开哪些权限, 每个群 5 分钟内只提示一次:

```python
# qqbot_onebot/plugin/permission_hint.py
import time

from qqbot_onebot.plugin import Plugin

plugin = Plugin("permission_hint", title="权限不足提示",
                description="没开主动发言/接收全部消息的群里, 群主或管理员 @bot 时提示")
_last: dict[str, float] = {}


@plugin.hook("message_blocked")
async def hint(ctx, event):
    info = ctx.blocked
    if ctx.chat_type != "group" or info["reason"] != "noncompliant" or not info["state_known"]:
        return
    if event["sender"]["role"] not in ("owner", "admin"):
        return
    at_me = any(seg["type"] == "at" and seg["data"]["qq"] == str(event["self_id"])
                for seg in event["message"])
    key = f"{ctx.bot.appid}:{ctx.peer_openid}"
    if not at_me or time.monotonic() - _last.get(key, -300) < 300:
        return
    _last[key] = time.monotonic()
    need = "「主动发言」和「接收全部消息」" if info["require_recv_all"] else "「主动发言」"
    await ctx.reply(f"权限不足，bot 暂时不会回复。请群主在群设置里给 bot 打开{need}。")
```

## 配置项

`ConfigField(key, label, type="str", default="", help="", placeholder="", secret=False)`, `type` 可选
`str`、`int`、`bool`、`text`(多行)。管理台按这些生成表单, 值存在 `data/plugins.json`, 运行时读
`plugin.config[key]`(已按类型转换, 没配过就是默认值)。`secret=True` 的项(密钥、token)只读账号看不到值。

`Plugin(...)` 还可以带:

- `doc="https://…"`: 管理台卡片上显示「配置说明」链接;
- `priority=100`: 钩子执行顺序, 小的先跑;
- `default_enabled=True`: 装上时默认开不开。

另外可以给 `plugin.status` 赋一个函数 `(manager) -> str | (str, "error")`, 管理台卡片上显示一行当前状态
(比如内置转网页插件用它说明实际生效的网页地址; 返回 `(文字, "error")` 显示为红色)。

"没配置就不生效"这类逻辑由插件自己判断, 比如内置的合并转发转网页: 没有可用的网页地址时返回
`None`, 与开关无关。

## 出错

- 钩子里抛异常: 记日志, 当这个钩子没返回(`None`), 消息照常发。插件只该锦上添花。
- 例外: 抛带 `retcode` 属性的异常(框架的 `SendError`)会原样传给发送方, 插件拿到对应的
  OneBot 失败响应。用于"宁可让插件重试也别发残缺内容"的情况(内置转发网页在图片上传失败时这么做)。
- 加载失败(语法错误、没有 `plugin` 变量、与已加载的插件重名 —— 内置插件先加载, 自己的插件不能与它们同名):
  该插件不加载, 「设置 → 插件」页顶部显示原因, 其它插件不受影响。
- 钩子返回值形状不对(比如 `text_out` 返回了非字符串): 记日志, 当它没返回。

## 重新加载

「设置 → 插件」的「重新加载」会丢掉所有插件模块重新导入(内置的也一样), 开关与配置保留。不监听文件变化,
改完手动点一下。已经在发送中的消息用的是旧代码。
