# 确认后续写、停止与恢复

```sh
bash frontend/e2e/resume/run.sh --grep '首轮确认' --retries=0
```

- 英文首次分析 JD 填 `Built Python APIs. QA continuation interrupt`，点 Start analysis → Accept change。等新内容进入预览且出现 Your edit was saved 后，再确认 First role optimization complete 不存在。SQLite 只有一条新增亮点。
- 正常回复结束前不得提前报完成。用 `stop early` 替换 `interrupt` 并点 Stop agent，输入恢复，既无完成也无失败提示，已确认内容保留。
- 丢失终帧时刷新后继续，核对没有第二张确认卡、重复写入或版本递增。用例通过本地 fixture 注入中断，无法证明生产代理转发 SSE。改代理时需经授权另查实际分帧、终帧及恢复。
