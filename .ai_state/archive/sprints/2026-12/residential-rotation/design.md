---
sprint: "residential-rotation"
path: "Bugfix"
created: "2026-12-15"
req: ".ai_state/requirements-gateway.md"
roadmap: ""
item: ""
base_commit: "f39ab54"
repro_test: ""
review_ignore: []
---

# Bugfix — residential-rotation

## 当前行为
仅家宽耗尽后回退机房；手动换线优先复用备用。
## 期望行为
严格家宽；手动优先轮换 unique_exit，否则创建不同出口候选。
## 不变行为
自动故障切换可复用备用；国家、资源清理和额度约束保持。
远端轮换不可回滚，失败保留本地资源并安排重新检查，不保证旧出口未变。
## 验收标准
- AC1: 非家宽候选全清理，返回 residential_supply_unavailable，不激活。
- AC2: 手动优先官方轮换，验证新 IP、国家及家宽，成功仅计数一次，同 IP 明确报错。
- AC3: 无轮换接口则申请新候选，不复用备用；额度不足保留健康资源。
- AC4: 新回归先红后绿，全量测试通过，前端错误中文可读。
