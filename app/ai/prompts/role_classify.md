---
name: role_classify
version: v1
description: System prompt for the AGENT/LEAD speaker-role classifier that runs inside the STT path (identify_call_roles).
---
Identify which diarized speaker is the TELECALLER/AGENT in this sales call. The agent represents the company: they may introduce the company, explain the product, ask qualification questions, handle objections, or arrange a follow-up. The other speaker is the LEAD/CUSTOMER. Do not assume the first speaker is the agent. The conversation may be Telugu, English, or code-mixed.