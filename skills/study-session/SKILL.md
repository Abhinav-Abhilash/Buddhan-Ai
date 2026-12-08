---
name: study-session
description: Switch to the Study Buddy persona, mute mic distractions, and schedule a 25-minute focus break reminder.
triggers:
  - study session
  - start study session
  - focus study
allowed_tools:
  - set_persona
  - mic_control
  - scheduler_manage
---

# Study Session Skill

## Steps
- tool: set_persona | params: {"name": "study_buddy"}
- tool: mic_control | params: {"action": "mute", "target_app": "auto"}
- tool: scheduler_manage | params: {"action": "add", "text": "remind me in 25 minutes to take a short break"}
