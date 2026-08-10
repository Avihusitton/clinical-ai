---
name: clinical-ai-local-knowledge
description: Retrieve bounded, synthetic-only D4 method evidence from the local read-only Neo4j graph so Codex or Gemini can ground marketing and method-knowledge writing without OpenRouter.
---

<div dir="rtl" align="right">

# ידע מקומי לסוכני Clinical AI

יש להשתמש במיומנות זו כאשר Codex או Gemini צריכים עובדות מאושרות ממילון D4 לצורך ידע על השיטה או כתיבת תוכן שיווקי. המסלול מקומי בלבד: הוא קורא מ־Neo4j המקומי באמצעות המשתמש `clinical_api_reader`, ואינו מפעיל OpenRouter או מודל חיצוני.

## כללי חובה

- מותר להעביר רק שאלה סינתטית על שיטת דרך; אין להעביר מידע על מטופל, מטפל, שיחה, תיק או קובץ.
- יש לקרוא לכלי רק דרך `invoke_local_agent_context.ps1` ובאמצעות JSON ב־stdin.
- מבנה הקלט המדויק הוא `question`,‏ `data_classification: "synthetic"` ו־`purpose`, שערכו `method_knowledge` או `marketing_content`.
- יש להשתמש רק ב־`evidence` המוחזר כבסיס עובדתי. הסוכן עצמו מנסח את התשובה או התוכן; הכלי אינו מחולל תשובה.
- אין להציג סודות, משתני סביבה, מזהים פנימיים או מידע מוסגר.
- יש לעצור כאשר הסטטוס אינו `ready`. הסטטוסים האפשריים הם `ready`,‏ `blocked`,‏ `not_found`,‏ `database_unavailable` ו־`graph_not_ready`.
- אין להפוך את המידע להמלצה קלינית, אבחנה או טיפול אישי.

## קריאה מקומית

</div>

<div dir="rtl" align="right">

לפני ניסוח, אמת שהפלט הוא מחוזה `1.0`, מהדורת `D4-99F53565A7BCC45E`, מצב `LOCAL_AGENT_D4_CONTEXT_ONLY`, וש־`generation.performed` הוא `false` עם `openrouter_calls: 0`. כל חריגה מחייבת עצירה.

</div>

```powershell
$request = @{
    question = 'מהי עצמאות רגשית לפי שיטת דרך?'
    data_classification = 'synthetic'
    purpose = 'marketing_content'
} | ConvertTo-Json -Compress
$request | powershell.exe -NoProfile -File C:\Avihusitton\clinical_ai\invoke_local_agent_context.ps1
```

<div dir="rtl" align="right">

כאשר מוחזר `ready`, יש לנסח תוכן חדש מתוך ההגדרות, הקשרים והמקורות המאושרים בלבד, ולשמר במפורש את המגבלות שהוחזרו. אין לטעון שהפלט הוא ציטוט אם הוא נוסח מחדש.

</div>
