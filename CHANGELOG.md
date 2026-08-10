# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]
- [2026-08-10] - Completed the secure external API and local-agent delivery: locked the isolated `clinical-api-staging` Neo4j database read-only with a dedicated reader, validated Cloudflare Access/Tunnel and unaffected public domains, added a tested Windows logon task, corrected the OpenRouter DeepSeek request contract to `max_tokens` while preserving ZDR/data-collection restrictions, added bounded safe provider failure codes, passed a two-stage DeepSeek V4 Pro synthetic pilot with verified idempotency and a content-free ledger, raised the dedicated key limit from $5 to $20 after acceptance, completed the no-OpenRouter Codex/Gemini D4 evidence route and marketing handoff, and passed 92 tests - Codex GPT-5.6 Sol/Terra
- [2026-08-09 16:30] - Added a fail-closed local-agent evidence adapter and registered skill for Codex/Gemini: exact synthetic-only JSON input, pre-database privacy rejection, explicit loopback and dedicated read-only Neo4j gates, bounded D4 evidence-only output, a secret-safe Windows launcher, offline contract tests, and a marketing-agent handoff with no OpenRouter dependency - Codex GPT-5.6 Terra
- [2026-08-09 14:36] - Added a fail-closed, loopback-only external synthetic-query API with Bearer authentication, UUIDv4 idempotency, HMAC question allowlisting, PII rejection, bounded single-worker execution, privacy-preserving persistence, a Neo4j configuration gate pending operational proof of read-only permissions, and two-stage Pro/Flash AI quality checks; added offline contract/security tests and a secret-free Windows launcher; installed and connected the signed `cloudflared` service; created exact human/API Access applications, JWT-enforced Tunnel routes, DNS records, and a hostname-scoped `X-Robots-Tag` rule; left the local origins, scheduled API task, secrets, read-only database proof, and synthetic pilot disabled pending their remaining gates - Codex GPT-5.6 Sol/Terra
- [2026-08-09 12:02] - Stabilized the approved DeepSeek Pro/Flash routing contract, added explicit Pro-to-Flash fallback and privacy-preserving OpenRouter provider constraints, aligned 100k text limits, separated workspace storage from the canonical graph, added access control/rate limits/upload validation, failed closed when no ingestion worker is attached, and removed the tracked `venv_test` environment from Git while preserving it locally - Codex GPT-5.6 Sol
- [2026-08-07 11:17] - Refined OpenRouter model selection scoring to properly value top-tier deepseek variants alongside GPT, and fixed UI race condition that caused conversations to reset after first question - Antigravity
- [2026-08-06 15:26] - Implemented dynamic OpenRouter model routing to optimize for Fast/Pro capabilities, automatically selecting cost-effective models while maintaining quality - Gemini 3.5 Pro
- [2026-08-06 22:21] - Expanded model whitelist to include kimi and grok, fixed UI model dropdown population bug, and corrected RTL text alignment for chat messages - Antigravity
- [2026-08-06 22:26] - Refined model routing logic to strictly prioritize price over context length. The absolute cheapest models are now selected for both Fast and Pro tiers (assuming they meet the capability threshold) - Antigravity
- [2026-08-06 23:47] - Removed the 1500 character limitation on the main chat text area (expanded to 100k) to allow pasting large case studies and long prompts - Antigravity

## [2026-08-06] Initialized knowledge base protocols.
[2026-07-30 20:59] - Migrated data model and UI to a patient-centric WhatsApp-style sidebar with hierarchical conversations. Replaced user select dropdowns with patient sidebars and updated API routes accordingly - Gemini 3.1 Pro
[2026-07-31 09:07] - Refactored clinical_workspace_ui_fixed.py to use the patient-centric WhatsApp-style sidebar, fully integrated with new API routes - Antigravity
[2026-07-31 14:50] - Restored therapist workspace selector and integrated the 3-level UI hierarchy (Therapist -> Patient -> Conversation) - Antigravity
[2026-07-31 15:03] - Added edit/rename functionality for therapists and patients in UI and Backend APIs - Antigravity
[2026-07-31 16:43] - Implemented new intake pipeline to support order categorization (Primary, Secondary, Tertiary) and asynchronous ingestion of clinical material via inbox monitoring - Antigravity
[2026-07-31 17:17] - Added file upload (drag & drop PDF/Word/TXT), inbox folder scanning, and bulk file processing to the intake system - Antigravity
[2026-08-01 22:31] - Complete Legacy Code Cleanup - Gemini Pro
[2026-08-02 00:48] - Added automatic cleanup of empty directories in docs_inbox after ingestion - Gemini
[2026-08-02 01:25] - Executed Phase 2 of legacy code cleanup plan: removed LegacyRetrievalAdapter and legacy retrieval integration points - Antigravity
[2026-08-02 11:15] - Prepare for Git and Production (Docker) - Gemini Pro: Updated .gitignore, created Dockerfile, docker-compose.yml, and README.md.
[2026-08-02 12:38] - Successfully deployed application to production on Render Cloud mapped to Neo4j AuraDB. - Antigravity
[2026-08-02 12:35] - Fix UI crash on Render when local conversation DB is wiped (auto-recover lost sessions) - Gemini 3.1 Pro
[2026-08-02 15:17] - Fixed Neo4j Aura 403 error in production by implementing BoltQueryExecutor for retrieval instead of the blocked HTTP API - Gemini 2.5 Pro
[2026-08-04 15:25] - Fixed Neo4j Aura Bolt query execution and cleaned up LegacyRetrievalAdapter - Gemini 3.1 Pro
[2026-08-06 13:53] - Fixed persistent conversation loading bug in clinical_workspace_ui.py to fetch full messages, and added visual feedback (optimistic message & typing indicator) during slow API calls. - Gemini 3.1 Pro
[2026-08-06 14:04] - Added functionality to delete therapists and conversations, integrated AI for automatic conversation title generation - Gemini 3.1 Pro  
[2026-08-06 15:01] - Migrated conversation storage from local JSON file to Neo4j to support ephemeral cloud environments like Render - Gemini 3.1 Pro
 [2026-08-06 23:55] - Removed backend 1500 character limit on questions and added streaming progress indicators for the frontend to prevent users feeling stuck during long retrievals or generation. - Antigravity (Gemini)
