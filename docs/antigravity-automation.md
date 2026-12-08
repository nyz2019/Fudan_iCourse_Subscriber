# Antigravity 云端自动总结方案说明（Gemini / Hydrogen + 30 小时兜底）

本项目已升级为**双版本课程总结架构**：保留原有的 DeepSeek 总结（`summary`），新增独立列存储 Gemini 总结（`gemini_summary`），网页端支持随时切换对比且默认优先显示 Gemini 版本。

---

## 一、运行架构与调度时机

1. **云端 Antigravity 自动任务（主路径，建议每天北京时间 19:20 执行，模型选择 Hydrogen）**
   - 触发 GitHub Actions 工作流 `iCourse Check`（`check.yml`）并传入 `skip_summarize=true`，在 GitHub Runner 上完成复旦 WebVPN 登录、课程拉取、ASR 语音转写、PPT 截图去重与 OCR 识别，同时将时间轴分桶后的输入暂存到 `lectures.prompt_cache`，不调用 DeepSeek 也不发邮件。
   - 使用 `scripts/gemini_sync.py pull` 拉取并解密 `origin/data` 分片数据库，导出所有尚未生成 Gemini 总结的课次输入。
   - 按 [`src/ai/prompts.py`](../src/ai/prompts.py) 中的 `SYSTEM_PROMPT` 要求，由 Hydrogen 模型生成高质量 Markdown 笔记，经 `validate-summaries` 校验后写回 `gemini_summary`。
   - 调用 `scripts/gemini_sync.py push` 与最新 `origin/data` 增量合并、刷新 `meta('gemini_task_last_run')` 心跳并加密回推 `data` 分支（**仅当 `check.yml` 成功完成时**才刷新心跳；即使当天没有新课次也会更新心跳。若 `check.yml` 失败或被 GitHub 拦截，则**不得刷新心跳**，以确保 30 小时 DeepSeek 兜底机制保持生效）。
   - 若本次有已处理且未发送邮件的新课次（`unsent_count > 0`），自动触发 `.github/workflows/send_email.yml` 使用仓库 QQ SMTP Secrets 发送总结邮件。

2. **GitHub Actions 定时兜底（[.github/workflows/check.yml](../.github/workflows/check.yml)，每天北京时间 19:36）**
   - Workflow 第一步先运行 [`scripts/check_gemini_gate.py`](../scripts/check_gemini_gate.py) 检查 `origin/data` 中 `meta('gemini_task_last_run')` 距当前是否小于 **30 小时**：
     - **< 30 小时**：说明云端 Antigravity 自动任务处于活跃状态，定时任务直接结束（`should_run=false`），跳过环境安装、视频下载与 DeepSeek 总结。
     - **≥ 30 小时或心跳缺失/异常**：自动沿用老办法执行完整流程，调用 DeepSeek 完成转录、总结（若已有 `prompt_cache` 会直接复用）并发送邮件。
   - **手动触发保护**：
     - 通过 GitHub Actions 界面手动触发 `iCourse Check`（`workflow_dispatch`）时会绕过 30 小时门控，除非显式勾选 `skip_summarize`。
     - 通过页面或 Actions 手动触发 `Single Run`（`single_run.yml`）默认立即完成转录与总结并发送邮件，不受 30 小时门控影响。

---

## 二、在 Antigravity 配置云端定时任务

在 Antigravity 平台创建一个每日定时任务：
- **目标仓库**：`nyz2019/Fudan_iCourse_Subscriber`（项目已绑定 `$STUID`、`$UISPSW` 环境变量与 GitHub 集成）
- **模型**：`Hydrogen`
- **执行频率**：每天一次，建议 **北京时间 19:20**（UTC `20 11 * * *`；略早于 `check.yml` 的 19:36，确保正常运行时 `check.yml` 在 19:36 检查到心跳后直接退出，不重复跑任务）
- **任务提示词（可直接复制使用）**：

```text
请使用 icourse-gemini-summarize 技能完成今日复旦 iCourse 课程更新检查与 Gemini 课程总结同步。
具体要求：
1. 确保位于 nyz2019/Fudan_iCourse_Subscriber 仓库（分支 main），触发 iCourse Check workflow（skip_summarize=true）并等待其运行完成（若已有正在运行的 iCourse Check，等待其完成后再继续）。记录其最终 conclusion 是否为 success。
2. 使用 python3 scripts/gemini_sync.py pull --work-dir /tmp/gemini_work 拉取并解密最新数据库，导出所有待总结课次（transcript 非空且 gemini_summary 为空）。
3. 严格遵循 src/ai/prompts.py 中的 SYSTEM_PROMPT，为每节待总结课次生成详尽、格式规范的 Markdown 笔记（仅用 ###/####/#####，LaTeX 公式内严禁中文；若旧课次 PPT OCR 缺失或稀疏，参考提示中的 DeepSeek 总结核对术语与公式），写入 /tmp/gemini_work/summaries/<sub_id>.md。
4. 运行 validate-summaries 校验全部输出，修复任何校验不通过的条目后，通过 import-dir（--model gemini/hydrogen）写回数据库。
5. 心跳与推送规则：
   - 仅当第 1 步中的 iCourse Check 以 success 结束时，运行 python3 scripts/gemini_sync.py push --db /tmp/gemini_work/icourse.db 刷新 gemini_task_last_run 心跳并合并推送到 origin/data（此时即使今日无新课次也必须 push 刷新心跳）。
   - 若 iCourse Check 失败或处于 action_required 等非 success 状态，严禁刷新心跳：若有已导入的新总结可加 --no-heartbeat 推送；若无待总结课次（pending_gemini == 0）则跳过 push，并在结果中醒目报告失败原因，以便 30 小时 DeepSeek 兜底机制保持生效。
6. 若 push 输出显示 unsent_count > 0，触发 send_email.yml workflow 并等待其完成，确保新课次摘要邮件正常发出；旧历史课次不重复发信。
```

---

## 三、常用本地 / CLI 命令速查

```bash
# 1. 拉取并解密远端 data 分支数据库到 /tmp/gemini_work/icourse.db
python3 scripts/gemini_sync.py pull --work-dir /tmp/gemini_work

# 2. 查看所有待生成 Gemini 总结的课次
python3 scripts/gemini_sync.py list-pending --db /tmp/gemini_work/icourse.db

# 3. 导出全部待总结课次的输入文件与 manifest.json
python3 scripts/gemini_sync.py export-prompt --db /tmp/gemini_work/icourse.db --all-pending-dir /tmp/gemini_work/prompts

# 4. 校验生成的 Markdown 总结
python3 scripts/gemini_sync.py validate-summaries --db /tmp/gemini_work/icourse.db --dir /tmp/gemini_work/summaries

# 5. 批量导入数据库并检查是否需要发送邮件（可先 --dry-run 预演）
python3 scripts/gemini_sync.py import-dir --db /tmp/gemini_work/icourse.db --dir /tmp/gemini_work/summaries --model gemini/hydrogen
python3 scripts/gemini_sync.py push --db /tmp/gemini_work/icourse.db
```
