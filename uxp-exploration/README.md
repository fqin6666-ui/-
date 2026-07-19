# 作图平台 UXP 探索版

这个目录是独立探索项目，不替换当前 `cscript/COM` 模式。

目标是把 Photoshop 执行层抽成 UXP 插件：

- 当前主项目继续负责：读表格、图片匹配、任务历史、UI、输出目录。
- UXP 插件只负责：接收命令、切换图层、选中目标组、后续可扩展批量放图/导出。

## 目录

- `plugin/`：Photoshop UXP 插件原型。
- `bridge/`：本地 HTTP bridge，供主项目和 UXP 插件通信。
- `docs/migration-plan.md`：从当前 COM worker 迁移到 UXP 的步骤。

## 运行探索

1. 启动 bridge：

```powershell
python .\uxp-exploration\bridge\uxp_bridge.py
```

2. 用 Adobe UXP Developer Tool 加载 `uxp-exploration/plugin`。
3. 在 Photoshop 打开插件面板。
4. 面板连接 `http://127.0.0.1:8795` 后会轮询命令。
5. 发送测试命令：

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8795/api/commands `
  -ContentType 'application/json' `
  -Body '{"type":"focusRow","row":2,"side":"front"}'
```

## 参考

- Adobe UXP Manifest v5：`manifestVersion: 5` 需要 Photoshop 23.3+。
- Photoshop 状态修改需要 `executeAsModal`。
- 插件面板通过 manifest `entrypoints` 暴露。

