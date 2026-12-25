# Qwen4 出片台（127.0.0.1:8795）

网页版 Qwen4 视频调度台（仿 prompt_ui 批量出图任务的交互）：
- 页内写剧情 `<WORKSPACE>\brain\surveys\20261221-video-console-qwen4\input\story.txt`、选/上传参考图、设分镜参数
- 参考图拆分：页面下拉「参考图拆分」默认自动识别面板（可改不拆分/横切2/横切3/2×2），参数 `split` 写进计划 `characters.dancer.split`，由 8790 引擎裁剪并展开成多个 `<Picture n>` 槽位（详见 video-console README）
- 调度轮询 1.5s；试片轮询上限 15 分钟、整片 4 小时；引擎侧尾帧/中间帧复用对 8795 任务自动生效
- 「只生成分镜」调 Qwen4(8117 最高配置) 读参考图写 JSON → 8790 校验/保存
- 「开始出片」再停 Qwen4 释放显存 → 8790 + 8188 真实 MiniMax H3 首镜试片 + 续跑整片 → 成片播放
- 任务持久登记在 `data/tasks.json`；页面每 2 秒刷新进度

启动：双击 `start.vbs`，或 `C:\py\pythonw.exe <WORKSPACE>\agentworkplace3\qwen4-video\server.py`；浏览器开 http://127.0.0.1:8795/
已在「本地服务控制台」登记（`<WORKSPACE>\service-dashboard\data\services.json` id=qwen4-video）。

API：GET `/api/health`、`/api/state`、`/api/story`、`/api/tasks`、`/api/task?id=`；POST `/api/story`、`/api/plan`、`/api/run`、`/api/stop_qwen`、`/api/ref/select`、`/api/ref/upload`。POST `/api/plan`、`/api/run` 可带 `split`（`auto`/空/`grid:CxR`/对象）。
