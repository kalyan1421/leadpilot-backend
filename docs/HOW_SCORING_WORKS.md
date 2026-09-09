<div align="center">

# 🎯 How LeadPilot Grades a Call
### in plain English · 2-minute read · no tech needed

</div>

---

## 💡 The big idea

LeadPilot is like a **coach watching game tape**. After every call, it quietly answers two simple questions:

```
   🧲  How good is this customer?     →  Is this lead worth chasing?
   🎙️  How well did the rep do?        →  What should we coach them on?
```

That's it. Everything below is just *how* it answers those two questions.

---

## 🏆 The one number everyone looks at: **Call Score (0–100)**

Think of it like a **final grade for the call** — a blend of three things:

```
   Call Score  =  🎙️ How the rep performed   (45%)   ← biggest slice: it's what you can coach
                +  🧲 How good the lead is      (30%)
                +  😊 The customer's mood        (25%)
```

> **Example:** rep did well (80), decent lead (70) → **Call Score ≈ 76**

---

## 🧲 The customer side — "Is this a real buyer?"

Four common-sense questions (salespeople call this **BANT**):

| | Question | In plain words |
|---|---|---|
| 💰 | **Budget** | Can they afford it? |
| 🪪 | **Authority** | Can *this person* actually say yes? |
| 🎯 | **Need** | Do they actually need it? |
| ⏰ | **Timeline** | Are they in a hurry, or "someday"? |

Each is graded, then added up. **More "yes" answers = hotter lead.**
The call also gets a simple label: **🔥 Hot · 🌤️ Warm · ❄️ Cold · 🗑️ Junk**

---

## 🎙️ The rep side — "Did they run a good call?"

A **report card with 5 skills** — the natural flow of any sales call:

```
   👋 Opening          did they build rapport, set the agenda?
   🔍 Discovery        did they ask good questions, listen?
   📣 Pitch            did they explain the product well?
   🛡️ Objections       did they handle pushback?
   🤝 Closing          did they lock in a next step?
```

Each skill gets a grade, added up to a score out of 100. **This is the coaching part** — you can see *exactly* which skill to work on.

---

## 😊 The mood meter

LeadPilot also tracks the **customer's mood across the call**, like an emoji strip:

```
   start  ▸  😐 neutral   😟 cautious   🙂 interested   😀 interested  ◂  end
                              "warmed up around 03:10"
```

So you can see *when* a call turned around — or went cold.

---

## 🧮 How a grade is actually decided (and why it doesn't wobble)

The AI is **never asked for a number**. It is only asked things it can point at:

```
   "Did they talk about budget?"        →  yes, "₹2 lakh", said at turn 14
   "Did the rep ask an open question?"  →  yes, turns 3, 9 and 21
   "Did the customer promise anything?" →  yes, "I'll visit Saturday", turn 27
```

Those answers are the **facts**. The grade is then plain arithmetic over them — a fixed
rulebook, the same one every time, written down in code rather than left to the AI's mood:

> *budget mentioned vaguely = 8 · stated outright = 16 · **confirmed by the customer themselves = 25***

So the **same call always gets the same grade**. Earlier, when the AI was asked
"score budget out of 25" directly, the same recording could come back 36, 75 and 58 on
three tries — the sort of wobble that makes a coaching number useless. Asking for facts
and doing the maths ourselves is what fixed it.

It also means anyone can **argue with the rulebook** — it is a short table in
`SCORING_SPEC.md`, not a black box — and changing it re-grades old calls instantly,
without re-listening to anything.

---

## 🗂️ The lead remembers, it doesn't re-imagine

Every fact the AI records is **filed against the customer**, with the call and the exact
moment it came from. A later call can **update** a fact (budget went from "around ₹2L" to
"₹5L confirmed") — but the old one is never quietly erased, just marked superseded. So the
lead's history builds up instead of being re-guessed from scratch after every call, and you
can always ask *"why do we think this?"* and get a real answer.

---

## 🧾 The best part: **every grade comes with proof**

LeadPilot never just says *"you scored 14/20."* It's like a teacher who **circles the exact sentence**:

> **Discovery: 14 / 20**
> *"Asked about budget, but never asked about timeline."*
> 🎧 *what they said at **02:35**: "What's your budget, sir?"*

Because every grade is tied to a **real quote + the exact second it happened**, anyone can play that moment and decide for themselves: *fair, or not?* You can **agree, coach, or argue with it** — with the recording right there.

---

## 🚦 "Still learning" labels (why you can trust it)

New grades wear a **"still being checked"** sticker until we compare them against real human experts on lots of calls. Until a grade proves it matches humans, it's shown **with a caution note and is never used to judge anyone's pay or job.**

```
   ✅ checked    →  shown normally
   🟡 learning   →  shown, but with a "still being verified" note   ← where we are today
   🙈 hidden     →  not shown at all
```

---

## 📋 A quick example

> **Call with "Rakesh" (in Telugu)**
>
> | | |
> |---|---|
> | 🏆 **Call Score** | **76 / 100** |
> | 🔥 Lead | **Warm** — interested, wants a site visit |
> | 💰 Budget | strong (₹80L confirmed) |
> | 🤝 Closing | weak — *"didn't confirm a date"* |
> | 😊 Mood | warmed up near the end |
> | 👉 Next step | **Send WhatsApp** with the brochure |

The rep sees, in 5 seconds: *good lead, your closing needs work, send the brochure.*

---

<div align="center">

### In one line:
**LeadPilot turns a call into a simple report card — with the receipts. 🧾**

*Want the technical version (the exact AI instructions, the full rulebook, and how to test it)? See `SCORING_SPEC.md`.*

</div>
