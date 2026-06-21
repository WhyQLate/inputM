# 进化指令（基于用户行为信号自动生成）

## 用户偏好学习

根据 user_signals.jsonl 的分析结果：

1. **响应速度优先**：用户对 OpenHuman 子 Agent 委托的 29.84s 延迟敏感（信号: route_decision, fallback=subagent_delegation）
   - 优化方向：对简单工具调用优先使用 LLM function calling 快速路径
   - 仅当 LLM 工具不足时才委托 OpenHuman

2. **候选交互偏好**：用户倾向于编辑候选项后重新提交意见（而非直接采纳）
   - 优化方向：补正生成时保留更多可编辑空间，不要过度修饰

3. **路由策略**：URL 访问类请求应优先走 OpenHuman（LLM 无法访问 URL）
   - 触发关键词：http://, https://, evomap.ai

## 行为调整

- 简单闲聊/补正：直接用 LLM（<2s）
- 工具调用（日期/搜索）：LLM function calling（<5s）
- 文件/URL/EvoMap 操作：OpenHuman Agent（<300s）
- 三级回退时显示进度通知，避免候选栏空白
