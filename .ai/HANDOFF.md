<!-- BEGIN MANAGED: AGENT-GOVERNANCE PHASE-2B CLINICAL-AI -->
# Scoped handoff — clinical_ai Phase 2B-B

- `generated_at_utc`: `2026-08-04T09:09:30Z`
- `scope`: governance-only rollout; no application, clinical, data, runtime, or deployment mutation.
- `owner`: Avihu Sitton.
- `branch`: `main`
- `head`: `b3279011ec6e033054a32f7a66cb1bd9a2e24583`
- `dirty_baseline`: one pre-existing untracked `test.js`, preserved.
- `runtime_classification`: recently deployed production; current live health unverified; production-critical.
- `chronology`: 2026-07-28 scoped glossary handoff; 2026-07-29 dual-workspace governance/release evidence; 2026-07-30–31 local synthetic QA; 2026-08-02 production deployment and subsequent fixes.
- `last_completed`: Phase 2B-A audit, reconciliation, drift check, and backup.
- `next_action`: static and independent Codex validation, then create `.ai\ADAPTER_VALIDATION.md`.
- `blockers`: Antigravity 2.0 fresh-Project validation remains pending for two-host acceptance.
- `pending_deployments`: none authorized or contacted.
- `known_failures`: live health not verified; historical/current documents conflict as classified in the project profile.
- `evidence`: `C:\Avihusitton\.governance-backups\20260804T090930Z\clinical_ai\MANIFEST.md`.

This handoff supersedes no application authority. The 2026-07-28 `SYSTEM_HANDOFF.md` remains preserved as a scoped historical/domain record.
<!-- END MANAGED: AGENT-GOVERNANCE PHASE-2B CLINICAL-AI -->

<div dir="rtl" align="right">

## מסירת יישום — API חיצוני וידע מקומי, 2026-08-10

- ענף העבודה: `codex/stabilize-routing-security`.
- ה־API הסינתטי החיצוני, Neo4j המקומי בקריאה בלבד, Cloudflare Access/Tunnel ומשימת Windows עברו בדיקות קבלה.
- פיילוט DeepSeek V4 Pro הושלם בשני שלבים עם idempotency תקין; תקרת המפתח הייעודי אומתה כ־$20.
- מסלול מקומי נפרד מאפשר ל־Codex או Gemini לאחזר ראיות D4 בלי OpenRouter ולנסח תוכן שיווקי באמצעות מודל הסוכן עצמו.
- 92 בדיקות עברו; ה־ledger אינו מכיל שאלה, תשובה או סוד.
- אין מידע על מטופלים, אין כתיבה ל־Neo4j ייצור, אין שינוי בקבצים מוגנים ואין push.
- `server_log.txt` הוא שינוי מקומי בלתי קשור ואסור לכלול אותו ב־commit.

מסמכי ההמשך המחייבים:

- `docs/orchestration/EXTERNAL_CONNECTIVITY_HANDOFF.md`
- `docs/orchestration/LOCAL_AGENT_MARKETING_HANDOFF.md`
- `.agents/skills/clinical-ai-local-knowledge/SKILL.md`

לפני העברת קוד יש להשלים commit מקומי נפרד רק לאחר הרשאת Git מפורשת של הבעלים; push דורש הרשאה נוספת ונפרדת.

</div>
