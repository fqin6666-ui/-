# 作图平台 - 高精度匹配版

本项目用于读取订单表格、匹配本地图片素材，并调用 Photoshop 批量生成和检查作图结果。

## 启动

Windows 下双击：

```text
card_maker_ui\start_card_maker_ui.bat
```

默认访问地址：

```text
http://127.0.0.1:8766/
```

也可以在 `card_maker_ui` 目录运行：

```powershell
python server.py
```

## 环境

- Windows
- Python 3.10+
- Pillow、openpyxl 等项目依赖
- Adobe Photoshop，且允许 Windows 脚本控制

## 测试

在项目根目录运行：

```powershell
python -m unittest discover -s tests -v
```

## 本机数据

仓库不会提交任务历史、生成结果、缓存、日志、构建产物或本机环境变量。表格、图片库、PSD 模板等路径均由界面或环境变量配置。

更多使用说明见 `card_maker_ui/README.md`。
