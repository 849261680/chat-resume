# JD 分析与修改授权

```sh
bash frontend/e2e/resume/run.sh --grep 'English onboarding|English edit|拒绝英文修改' --retries=0
```

- 上传后打开英文编辑页带 `?firstRun=1`，填目标岗位和 JD，点 Start analysis。刷新两次，岗位保留，分析不可重复记账。
- 聊天输入 `QA work edit`，选 Built Python APIs。差异卡出现时从独立 SQLite 连接读原文，点击 Accept change 后核对预览、数据库及刷新结果。另从恢复的标签页确认。
- 中文页发英文追加请求，刷新后点“拒绝”，再发 OK。应保持英文、原文不变。预览事件不等于写入；检查提案不能绕过拒绝。跨功能改动按 [导出卡](documents.md) 继续。
- 以上模型回复是 fixture。真实 JD 注入、编造、未经同意提出替代修改需按索引另核对实模工具轨迹及来源。
