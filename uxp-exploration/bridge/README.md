# UXP Bridge

轻量 HTTP bridge，用来隔离当前主项目和 Photoshop UXP 插件。

## API

- `GET /api/status`
- `POST /api/commands`
- `GET /api/commands/next?clientId=...`
- `POST /api/commands/result`

命令示例：

```json
{
  "type": "focusRow",
  "row": 12,
  "side": "front",
  "psdTemplate": ""
}
```

这个 bridge 先用轮询，避免引入 WebSocket 依赖。后续如果需要更低延迟，再换 WebSocket。

