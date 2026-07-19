# UXP 迁移计划

## 目标边界

当前主项目保留。UXP 探索版只替换 Photoshop 执行层。

主项目继续负责：

- 订单表解析
- 图片库匹配
- 缓存管理
- 任务历史
- 结果 UI

UXP 插件负责：

- 跳转/选中 PS 组
- 显示/隐藏当前行正反面
- 后续扩展：批量放图、文字层、导出预览

## 阶段 1：Bridge 抽象

在当前主项目里新增统一接口：

- `focus_row(row, side, psd_template)`
- `clear_generated_layers()`
- `place_batch(items)`

现阶段后端仍走 COM worker。接口稳定后，底层可切换到 HTTP bridge。

## 阶段 2：UXP 只做 focusRow

让当前 UI 点击结果图时发命令到 UXP bridge：

```json
{
  "type": "focusRow",
  "row": 12,
  "side": "front"
}
```

目标：

- 不再启动 `cscript`
- 不再 COM 连接 Photoshop
- 插件内直接显示/选中 `12_F` 或 `12_B`

## 阶段 3：迁移批量放图

把当前 JSX 中的放图逻辑拆成命令：

- `placeImage`
- `placeText`
- `exportPreview`

每个命令先在 UXP 插件里跑通，再替换主流程。

## 阶段 4：打包和部署

- UXP 插件独立打包。
- 主项目保留 bridge URL 配置。
- 提供“当前 COM 模式 / UXP 模式”开关。

## 风险

- UXP DOM 和 ExtendScript/COM API 不完全一致，图层操作需要逐项验证。
- 修改 Photoshop 状态要使用 `executeAsModal`。
- 本地 HTTP 通信需要 manifest network 权限。
- 如果 Photoshop 或 UXP Developer Tool 版本差异较大，可能需要兼容处理。

