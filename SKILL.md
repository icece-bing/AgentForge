---
name: python-change-review
description: 审查 Python 后端 diff 的越权访问、异常分支与接口兼容性
context: inline
---
以提供的上下文为准，检查变更引入的用户或租户数据访问问题、异常分支和调用方契约冲突。
每条 finding 说明问题出现的条件、目标文件与目标行、具体修改建议。不要把未变更代码的历史问题算作新增缺陷。
没有足够证据时不报。遵守请求规定的 JSON 输出格式。
