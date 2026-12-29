# 多开（多实例）与手动/定时分离配置

## 多开

从功能分支起，主程序支持 `--instance` 参数，每个实例拥有独立数据目录：

```bat
python main.py --instance a
python main.py --instance b
```

打包后的程序同样：

```bat
MahjongCopilot.exe --instance a
MahjongCopilot.exe --instance b
```

也可以不传参数，保持旧的单实例布局（程序根目录下 `settings.json` / `browser_data/` / `log/` 等）。

### 目录隔离规则

命名实例的数据位于 `instances/<name>/`（exe 同级的 `instances` 目录，或源码运行的当前目录）：

- 每实例独立：`settings.json`、`browser_data/`、`log/`、`mitm_config/`、`temp/`
- 全实例共享只读：`models/`、`resources/`、`liqi_proto/`、`proxinject/`、`chrome_ext/`、`libriichi3p/` 等

因此每个实例可登录不同雀魂账号（浏览器 Cookie/配置独立）；`mitm_port` 会在首次启动时自动分配空闲端口并写回各自的 `settings.json`。Web UI 端口继续自动选择空闲端口；原生窗口标题、系统托盘标题、日志文件名与界面顶栏会带上实例名。

实例名只允许字母、数字、下划线、连字符，长度 1–32。同一实例目录有 `.instance.lock` 互斥锁，重复启动会被拒绝。

实例模式下应用内自动更新已禁用（更新会覆盖共享程序目录并结束同名进程），请在主安装中手动更新。

## 手动执行设置 vs 定时任务设置

- 「常规与外观 / AI 模型 / 自动与拟人」中的设置是**手动执行**默认值，保存在 `settings.json`。
- 每个定时计划可单独覆盖以下项（留空为「跟随手动」）：
  - 无头模式 `headless_mode`
  - 硬件无头 `hardware_headless`
  - 4P 本地模型 `model_file`（可在计划下拉框选择「模型强弱」）
  - AI 变笨档位 `ai_randomize_level`（0=关闭，1–5=启用并设档）
  - 自动 MAKA 评分 `auto_maka_rating`
- 定时会话开始时，这些覆盖只作为运行时 overlay 生效（不写入 `settings.json`、不改变界面里的手动设置）；会话结束后自动清除并恢复手动默认值。
- 定时会话不会套用手动「快速停止」限制；手动启动浏览器仍按原逻辑启用快速停止。
- 计划字段示例：

```json
{
  "id": "p_demo",
  "time": "08:00",
  "mode": "games",
  "games": 3,
  "days": [0, 1, 2, 3, 4, 5, 6],
  "enabled": true,
  "finish_game": true,
  "headless_mode": true,
  "model_file": "zc211_M00_3seed_king.pth",
  "ai_randomize_level": 2
}
```
