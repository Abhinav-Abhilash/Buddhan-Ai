---
name: hackathon-status
description: Check background task progress and today's calendar schedule for hackathon planning.
triggers:
  - hackathon status
  - hackathon check
  - project status
allowed_tools:
  - task_status
  - calendar_today
---

# Hackathon Status Skill

## Steps
- tool: task_status | params: {}
- tool: calendar_today | params: {}
