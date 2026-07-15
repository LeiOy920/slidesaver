# 开发说明

## 模块概览

- `src/app.py`：主界面、悬浮条、截图整理器、任务流程、快捷键。
- `src/detector.py`：翻页检测、稳定等待、重复判断等核心逻辑。
- `src/capture_backend.py`：窗口捕获接口封装。
- `src/windows_capture.pyd`：Windows Graphics Capture 原生模块，用于捕获可移动/可遮挡窗口。

## 主要模式

### 屏幕固定区域

读取屏幕上实际可见的框选区域。适合课程/会议画面始终在前台的情况。

### 应用窗口

通过 Windows Graphics Capture 读取目标窗口画面。目标窗口可以被遮挡或移动，但通常不能最小化。

## 测试

```powershell
python -m pytest tests
```

当前测试覆盖检测逻辑、截图编号、续接、去重和任务状态等核心行为。

## 打包注意事项

打包时需要：

- 指定 `src/assets/slidesaver-logo.ico` 作为 exe 图标；
- 使用 `--add-data` 把该图标放进运行时 `assets` 目录；
- 保留 `windows_capture.pyd`，否则应用窗口捕获不可用。

