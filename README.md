# Language Practice Robot (NAS service)

一个运行在轻量 NAS 上的口语练习后端。音箱端接入尚未确定；当前可以通过 HTTP 接口或 `/docs` 调试完整的对话、语音识别和语音播报流程。

## 设计

```text
音箱或其他录音端 → POST 音频 → 多语言语音识别 → 分级对话教练
音箱或其他播放端 ← MP3 URL ← 语音合成 ← 教练回复
                                      ↘ SQLite 会话记录与中文纠错
```

默认使用 OpenAI API 的 `gpt-transcribe` 转写、DeepSeek `deepseek-flash` 生成简短回复和一次纠错；Azure Speech 按语言选择音色并生成 MP3。对话模型可切换到 OpenAI `gpt-5.4-mini`，转写可切换到 DeepSeek ASR。语音合成使用 Azure Speech REST API。轻量 NAS 只运行 Web 服务和 SQLite，不在本地推理语音模型。需要 NAS 能访问所选 API。

DeepSeek ASR 支持英、德、法、西，但上传格式仅支持 16-bit PCM WAV 或 Ogg Opus；其 TTS 当前不支持德、法、西。因此朗读仍由 Azure Speech 完成。

### 切换供应商

在 `.env` 中设置 `CHAT_PROVIDER=deepseek` 或 `CHAT_PROVIDER=openai`；不填写 `CHAT_MODEL` 时分别使用 `deepseek-flash` 或 `gpt-5.4-mini`。设置 `STT_PROVIDER=openai` 或 `STT_PROVIDER=deepseek` 来选择语音识别。可以独立组合，例如 DeepSeek 对话 + OpenAI 转写，或全用 OpenAI 处理这两段。修改后执行 `docker compose up -d --force-recreate` 重建容器。

切到 DeepSeek 转写时，录音必须是 PCM16 WAV 或 Ogg Opus，最大 8 MiB、时长最多 120 秒；当前服务不自动转码。保持 OpenAI 转写时还可使用 webm、mp3、m4a 等格式。朗读始终需要 Azure Speech Key。

这套分段式语音方案适合轮流说话的练习。它不提供实时打断或音素级发音评分；中文反馈只根据转写文本判断表达，不会把转写错误当成确定的发音问题。

## Docker 部署

1. `cp .env.example .env`，填写所选供应商的 API Key、Azure Speech Key 与区域，再填写 `APP_API_KEY` 和 `PUBLIC_BASE_URL`。后者填音箱能够访问的 NAS 地址，例如 `http://192.168.1.10:8090`。不要把 `.env` 提交到版本库。
2. `docker compose up -d --build`
3. 打开 `http://NAS地址:8090/docs` 查看接口，或调用 `GET /health`。

NAS 与音箱在同一局域网通常最容易配置播放；真正的要求是音箱能访问 `PUBLIC_BASE_URL` 返回的 MP3。请仅在受信任的局域网内暴露 8090 端口。控制接口需要 `X-API-Key`，MP3 地址使用随机 ID，便于音箱直接拉取。`data/` 保存 SQLite 数据库与生成的 MP3，应定期备份和清理。

## 接口调用示例

以下命令中的 `YOUR_KEY` 是 `.env` 的 `APP_API_KEY`：

```bash
curl -X POST http://NAS地址:8090/sessions \
  -H 'X-API-Key: YOUR_KEY' -H 'Content-Type: application/json' \
  -d '{"language":"en","level":"beginner","topic":"ordering coffee"}'
```

得到 `session_id` 后让教练先提问：

```bash
curl -X POST http://NAS地址:8090/sessions/SESSION_ID/start -H 'X-API-Key: YOUR_KEY'
```

音频回复包含 `audio_url`。接着可以用文字调试：

```bash
curl -X POST http://NAS地址:8090/sessions/SESSION_ID/text \
  -H 'X-API-Key: YOUR_KEY' -H 'Content-Type: application/json' \
  -d '{"text":"I want a coffee, please."}'
```

或者上传一次录音（OpenAI 转写支持 webm、wav、mp3、m4a、mp4、ogg，服务限制最大 10 MB）：

```bash
curl -X POST http://NAS地址:8090/sessions/SESSION_ID/audio \
  -H 'X-API-Key: YOUR_KEY' -F 'file=@answer.wav'
```

`language` 可选 `en`、`de`、`fr`、`es`；`level` 可选 `beginner`、`elementary`、`intermediate`。建议英语从 `beginner` 或 `elementary` 开始，德语从 `beginner` 开始，法语和西班牙语先从 `beginner` 开始。主题可填日常场景，如 `introducing myself`、`at a cafe`、`asking for directions`。

## LX06 对接边界

NAS 端已经提供两项设备适配能力：上传一段录音并返回转写/回复，以及返回可播放的 MP3 URL。LX06 端还需要实现“获取录音并上传”和“播放返回的 URL”。如果将来采用仅轮询小爱对话记录的免刷机路线，可调用 `/text`，但外语识别准确率取决于小爱；如果采用设备端音频方案，可调用 `/audio`。当前代码不假定已经取得音箱的原始录音。

## 当前限制

- 未在真实 LX06、NAS 或实际模型 API 上做联调。
- 语音服务按请求收费，具体价格和可用地区以服务商实时信息为准。
- 未实现实时流式对话、发音评分、自动清理历史 MP3、多用户账户。
