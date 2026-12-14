---
layout: default
title: 配置
nav_order: 5
lang: zh
ref: v2-CONFIGURATION
---

{% include lang_switcher.html %}

# 配置

## 三种配置归属

| 宿主 | 配置来源 |
| --- | --- |
| 嵌入式 SAgents | `SageManifest`：YAML 字符串、校验后的 Python 字典或 `sage.yaml`。 |
| Desktop | 应用持久化设置和 catalog，在界面配置模型与 Agent。 |
| Server | `SAGE_SERVER_*` 环境变量，加上各用户的模型、Agent、Skill 与 MCP catalog。 |

## 加载 manifest

```python
from sagents.v2.package.manifest import SageManifest, SageManifestLoader

manifest = SageManifestLoader().loads(yaml_text)
# 也可以：manifest = SageManifest.model_validate(config_dict)
# 然后：application = await builder.build(runtime=manifest.runtime, models=model_config)
```

`loads()` 校验 YAML 并拒绝重复键。`load("path/to/sage.yaml")` 还会解析包目录内的指令文件。直接给 `build()` 传普通字符串会走文件加载。内存配置使用内联指令。

`credentials` 声明密钥解析来源；`models` 引用凭据，不携带密钥明文。`agents` 选择指令和模型路由，`entrypoint` 指定入口 Agent。

## OrcaRouter 模型

`orcarouter` 是可选的 provider 预设，复用现有 OpenAI-compatible Chat Completions
实现。在 Server 模型表单中选择 `orcarouter`，填写模型 ID 和 API Key。
默认地址为 `https://api.orcarouter.ai/v1`，手动设置的自定义 Base URL 会保留。

嵌入式 manifest 可添加以下模型路由，并在完整 manifest 中配置引用的凭据：

```yaml
models:
  primary:
    provider: orcarouter
    model: your-model
    credential: orcarouter_key
```

省略 `base_url` 时，路由使用同一 OrcaRouter 地址。该预设支持现有聊天协议，
不新增图像或视频生成 API。

## 模型流空闲超时

在 `openai-chat-completions`、`openai-responses`、`anthropic-messages` 或
`gemini-generate-content` 路由中，将
`models.<binding>.request.extra.stream_idle_timeout_seconds` 设为正数（秒）。
省略或设为 `null` 时关闭空闲检查。Python 调用方也可以直接在对应适配器的
配置对象上设置同名字段。

响应流建立后，Sage 只累计等待上游事件的时间，处理和转发事件的时间不计入。
新增正文、推理和工具调用分片会重置预算，心跳、空增量和仅含用量的帧不会。
空闲超时使用 `model.stream_idle_timeout`，
并进入现有重试预算。诊断字段 `stream_idle_phase` 在首次有效分片前为
`first_chunk`，已有进展后为 `mid_stream`。连接和 Run 时限仍然生效。

## Gemini GenerateContent 请求体大小

原生 `gemini-generate-content` 路由默认将序列化请求体限制为 20,000,000 字节。
可通过 `models.<binding>.request.extra.max_request_bytes` 按端点调整。
适配器先应用 `max_inline_videos` 限制，再按从早到晚的顺序把内联视频和音频替换成
文字引用，直到请求体低于或等于上限。`analyze_audio`/`analyze_video` 单个文件最大
12 MiB，保证默认上限下单个附件能完整发送。处理后仍超限时，Sage 会在发送前返回
`model.request_too_large`。文字、工具和所有媒体都计入请求体预算。

## Responses 子会话状态

`openai-responses` 默认将 `managed_sessions` 作为一条 `developer` 消息放在
请求末尾。子任务状态变化时，前面的团队定义、Skill 和历史消息仍可复用缓存。
该调整仅作用于发出的请求，不会往会话历史或摘要里追加状态。网关不支持末尾
`developer` 消息时，可设置 `models.<binding>.request.extra.managed_sessions_at_tail`
为 `false`，保留原来的系统消息布局。该选项由 Sage 本地处理。

## 音频与视频输入

`analyze_audio` 和 `analyze_video` 只对能接收对应输入的模型可见。可在
`models.<binding>.capabilities` 中用 `audio_input`、`video_input` 显式声明：

- `gemini-generate-content`：省略时跟随 `multimodal`。
- `openai-chat-completions`：省略时为 `false`。后端模型支持时（如 Qwen-Omni、
  部分 OpenRouter 模型）设为 `true`，音频以 `input_audio`、视频以 `video_url` 发送。
- `openai-responses`：音频、视频分别启用。未声明且没有已验证的探测结果时默认关闭。
- `anthropic-messages`：不支持音视频，声明会被忽略。

模型能力探测分别测试图片输入、WAV 音频和内联 MP4 视频。保存探测结果后，未手动声明的
`audio_input` 和 `video_input` 采用明确的支持或不支持结果。显式声明优先。连接错误
会保留未校验状态。对象存储托管的视频上传需要归属 Run，设置中的探测会跳过该路径。

Sage 会按模型能力、请求限额和 32 MB 的附件 Base64 总预算优先选择近期附件，再加载
选中的内容。不支持或超出限额的附件会替换为一行省略说明，会话仍保留原始附件快照。

### Responses 音视频输入

仅对支持相应协议的模型和端点启用。以下为模型目录片段：

```yaml
models:
  primary:
    provider: openai-responses
    model: gpt-6.3-astra
    capabilities:
      multimodal: true
      audio_input: true
      video_input: true
    request:
      extra:
        video_execution: client
        max_request_bytes: 32000000
        max_video_rounds: 8
        max_video_frames: 450
        max_video_frame_bytes: 16777216
```

四种内置协议都从路由的 `request.extra.max_request_bytes` 读取单次请求体预算。省略时使用协议默认值。
Responses 对每次发送的 JSON 整体计数，包括指令、工具、历史和编码后的媒体。
示例中的 32,000,000 字节是兼容网关的默认预算。这些预算只供 Sage 使用，上游不会收到同名参数。

Responses 只发送上次助手回复之后的用户音视频附件，包括 `analyze_audio` 和 `analyze_video`
产生的后续用户消息。后续轮次需要重新分析时再调用工具。不接受远程媒体 URL。
独立音频使用 `input_audio.audio_url` 的 Base64 data URL。音频探测使用内置 WAV。
设置探测跳过托管视频，需显式启用 `video_input`。

客户端模式下，`analyze_video` 可绑定本地沙箱内的文件。每次读取都会核验 Run 归属、权限和文件身份。
此路径不受内联附件的 12 MiB 限制，仍受沙箱文件策略约束。文件变更后需重新调用工具。
独立音频、服务端视频及不支持文件绑定的沙箱仍走原有附件路径，单个内联附件上限为 12 MiB。
客户端读取需要 PATH 中的 ffmpeg 和 ffprobe，本地绑定还要求这两个程序支持 `fd:` 协议。
原视频留在本地，按需发送元数据、带时间戳的 JPEG 和单声道音轨。多次读取可能披露全部内容。

- 画面读取按帧数与体积限制。默认每次最多 450 帧、16 MiB 编码帧数据，单帧最多 8,294,400 像素，每次合计最多 150,000,000 像素。
  例如 30 分钟按 0.1 fps 读取 180 帧。插件会尝试降低 JPEG 质量，仍超限时提示模型缩小画面、降低帧率或缩短区间。
- 音轨每次最多 1200 秒。30 秒以内使用 WAV，更长的区间使用 AAC 编码的 M4A。长片可先稀疏看画面，再分段听音轨。
- 每轮设置 `store=false`，保留元数据、加密推理和模型已写下的观察。新片段读取时移除之前的画面和音轨数据，
  保留读取范围和数量。模型没记录的细节可能需要重读。插件在请求指令中告知模型预算和记录要求，并累计各轮用量。
- 默认最多 8 轮模型请求，含首轮和最终回答，可设置 1 至 32 轮。合计最多 32 个视频调用。
  客户端读取时关闭并行工具调用，普通函数仍由 Agent 调度。同一响应混合普通函数和视频请求时会报错。

客户端读取的恢复与核验

- 发送片段后遇到可重试的临时故障时，Sage 使用现有的重试次数和截止时间。
  第一次重试将每次读取的帧数和编码帧字节预算减半，音轨上限降为 60 秒。
  第二次及后续重试使用原画面预算的四分之一，音轨上限为 30 秒。新一次模型调用恢复正常预算。
- 恢复期间请模型每次只请求一段画面或音轨。超限会提示重新选择区间，不会静默截短到预算上限。
  仅在路由支持独立音频输入时，才把请求的音轨作为单独的 `input_audio` 发送，否则沿用视频读取结果。
  分段仍受 `max_video_rounds` 约束。例如十分钟的音轨按 60 秒分段需要十次读取，
  如果还要单独读取元数据并给出最终回答，至少需要 12 轮。默认 8 轮不保证完整覆盖。
- 历史和完成度核验可使用已发送的采样范围、帧数和限长的公开观察。发送记录无法证明模型理解了全部内容。
  先前 Run 即使以工具返回结束，也不会把工作区视频授权带到新 Run。需要再看原文件时请重新调用 `analyze_video`。
- 普通 `server_error` 与明确的过载错误分开记录。每个 HTTP 请求独立追踪 `response_id` 和可获得的
  `request_id`。如果当前响应没有提供 ID，不会沿用上一轮的响应 ID。

未指定 `video_execution` 或设为 `server` 时使用[服务端读取](https://developers.openai.com/api/docs/guides/tools-video-understanding)。
插件通过同一客户端的 Files API 上传视频，用途为 `user_data`，请求中附带
`input_video_reference` 和 `video_read`，两者均使用 `execution=server`。网关需支持
multipart 文件上传、过期参数、文件删除和 Responses 流式视频事件。禁止使用工具的请求会省略视频。
同一请求内相同视频只上传一次。请求结束、失败或取消时尝试删除文件，同时设置一小时自动过期。
重新执行时从会话附件生成新的上传，诊断预览只显示占位符。

### Chat Completions 视频 URL

Server 使用通过 `image_url.url` 读取 MP4 的兼容网关（例如 85）时，选择服务端授权的存储配置：

```yaml
capabilities:
  video_input: true
request:
  extra:
    video_url_format: image_url
    video_storage_profile: gateway-video
```

服务端运维通过 `SAGE_SERVER_VIDEO_STORAGE_PROFILES` 注册配置。每项包含
`owner_ids`（授权的 Server 用户 ID）和 `storage`（S3 存储配置）。

```json
{"gateway-video":{"owner_ids":["user-id"],"storage":{"bucket":"private-video-bucket","region":"ap-southeast-1","prefix":"sage/model-video"}}}
```

SDK 宿主可通过 `create_registered_model_provider` 的 `video_storage` 参数注入可信配置。
模型路由参数只接受 Server 授权的配置别名。已有可直读的 HTTPS 视频 URL 时，只需设置
`video_url_format`。标准 Server 镜像已包含 S3 依赖，独立 SDK 安装可使用
`sage[s3-video]`。工作区视频上传需配置 AWS SDK 凭据链。所选前缀需要 `s3:PutObject`、
`s3:GetObject`、`s3:DeleteObject` 和 `s3:DeleteObjectVersion`，其桶需要限定此前缀的
`s3:ListBucket` 和 `s3:ListBucketVersions` 权限。S3 兼容存储可设置 HTTPS
`endpoint_url`。Sage 先对存储目标做只读检查，再持久化归属并上传。副本存放在 Run 独立前缀下。
删除会话或清理租户时，会删除副本及其对象版本。清理失败时会话保留归属记录，可恢复对原桶
的访问后重试。PUT 超时后，会话保留记录，直到存储端确认对应对象。列表为空时继续保留记录。
采用逐对象跟踪前生成的预览记录需要存储端对账。桶生命周期仍可作为兜底。
工作区工具的单文件上限为 12 MiB。

Chat Completions 同样先按 `max_inline_videos`（默认 10）把较早的视频替换为文字引用，
再在请求体超过 `max_request_bytes` 时，按从早到晚的顺序把内联音频和视频替换为文字
引用。网关转发到 Gemini 时，建议把 `max_request_bytes` 设为 `20000000`。
`input_audio` 接受 base64 数据，Chat Completions 的 `analyze_audio` 接到远程 URL 时会提示使用工作区文件。

### Gemini 视频存储

`gemini-generate-content` 路由使用相同的 Server 存储配置别名，无需填写
`video_url_format`。Sage 以 `fileData.fileUri` 发送托管视频的签名 URL。
用户提供的远程媒体 URL 只在当前推理轮次发送。后续请求用文字保留历史附件提示，
会话仍保留原始附件。诊断记录和错误信息会隐去 Sage 生成的 URL 签名。

两种协议都只在当前轮（最近一次模型回复之后）的视频上传失败时返回
`model.video_storage_failed`。更早的视频上传失败时替换为一行省略说明，请求照常发送，
并记录诊断事件 `video_storage_omitted`。

## 通过 OpenAI 兼容接口调用 Gemini 工具

Gemini 模型使用 `openai-chat-completions` 时，Sage 会将文档定义的
`extra_content.google.thought_signature` 保留在对应的工具调用上，覆盖流式响应、
会话历史以及 Session 保存和恢复，无需额外配置。签名按不透明字符串原样保留，
不保存其他扩展字段。格式不合法的签名状态会被拒绝，并沿用现有 provider-state
的 8 MiB 上限。此处理针对工具调用签名；原生 `gemini-generate-content` 路由
使用自身的续接状态处理。
历史记忆清理会保留带有 provider 续接状态的完整工具调用组及其结果，避免删除调用后
留下失配的签名。不带 provider 状态的普通记忆调用仍按原逻辑清理。

## 选择运行组件

通过 `runtime.capabilities` 绑定实现。例如，为延迟加载 Skill 的组件设置 token 预算：

```yaml
runtime:
  capabilities:
    skill.loading:
      plugin: sage.skill.loading.lazy
      config:
        max_active_tokens: 6000
```

以上片段需加入完整 manifest。插件配置经过 schema 校验；能力取决于实际注册的实现，只有元数据声明不代表组件可运行。

[插件扩展](architecture/PLUGINS.md) · [环境变量](ENV_VARS.md) · [完整集成手册](https://github.com/ZHangZHengEric/Sage/blob/main/sagents/v2/使用手册.md)

## Desktop 交互式 UI 默认值

桌面设置通过布尔字段 `default_interactive_ui` 持久化，初始为 `false`，可在“设置 → 通用”修改。它用于初始化新建普通聊天，不覆盖已有聊天的偏好。聊天保存 `prefer_interactive_ui`；请求传入 `ui_preference: "interactive"` 或 `"auto"`。开启时宿主在上下文中预加载内置 OpenUI Skill 正文。此设置属于 Desktop，不改变嵌入式 SAgents 或 Server 的行为。

参见 [Desktop 使用说明](applications/DESKTOP.md)。
