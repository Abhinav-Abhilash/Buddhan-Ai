---
name: daily-standup
description: Run morning standup briefing and review pending items in the Approval Outbox.
triggers:
  - daily standup
  - standup briefing
  - morning standup
allowed_tools:
  - morning_briefing
  - outbox_manage
---

# Daily Standup Skill

## Steps
- tool: morning_briefing | params: {}
- tool: outbox_manage | params: {"action": "show"}
