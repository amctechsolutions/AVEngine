# AVEngine Core Reduction Plan (`docs/CORE_REDUCTION.md`)

**Date:** 2026-12-06  
**Status:** Proposal (Doc only — no files moved or features built until owner approval)  
**Policy:** Freeze new feature building until **5 Shorts** are published on `@ContinuumUnseen` (currently 2 uploaded: `perseus_black_hole_sound`, `blood_falls_antarctica`).

---

## 1. Goal
Shrink the active Shorts production surface from **21 Python modules** down to a **6-piece core** so daily solo operations are predictable, fast, and easy to reason about — and so a future clean-machine setup (for sharing/delegation) only packages what is actually used.

---

## 2. The 6-Piece Core (Keep Active)

| # | Core Piece | Files (in `AVEngine/` or `local-agent/`) | Role |
|---|---|---|---|
| 1 | **Script & Spec** | `specs/*.json`, `trend_radar.py`, `script_gen.py` | Topic discovery & fact-checked Short specs (`sources`, `hedge_notes`, per-scene `source`) |
| 2 | **Renderer & Assets** | `viral_custom.py`, `finishing.py`, `stock_footage.py`, `ai_video.py`, `ai_video_models.json`, `motion_graphics.py`, `brand.json`, `captions_export.py` | Hybrid render (`--ai-video`, pinned NASA/NSF/Wikimedia images, Pixabay stock, `-14 LUFS`, captions `.ass`/`.srt`, intermediate cleanup) |
| 3 | **QA Gate** | `qa_check.py`, `standards.json` | 21-point pre-publish verification (format, loudness, bitrate, Shorts safe zone, hero hook rule, licenses, sources) |
| 4 | **Publish Gate** | `youtube_publish.py` | Private-only YouTube Data API v3 upload with `containsSyntheticMedia` + `upload.json` provenance |
| 5 | **Studio Desk** | `~/local-agent/handoff_hub/studio_desk_page.py`, `studio_jobs.py` | Local web UI (`:8770/studio`): Hero Picker, QA viewer, owner sign-off, `Posted` gated on `upload.json privacy == "public"` |
| 6 | **Cost Ledger** | `hero_ledger.jsonl` + `ai_video_cache/*.json` (rendered in `/studio`) | Append-only estimated spend tracking + hard per-job & monthly caps |

> Note: `viral_recreation_caesar.py` is imported by `viral_custom.py` (`vr.BASE_DIR`, `vr.create_scene_clip`, `vr.chunk_kinetic_words`). During core reduction, either keep it as a thin helper or inline those 3 helpers into `finishing.py` and archive `viral_recreation_caesar.py`.

---

## 3. Archive Candidates (Move to `archive/` After Owner Sign-Off)

These modules are **not** used in the current `@ContinuumUnseen` hybrid Shorts workflow. Moving them into `AVEngine/archive/` keeps git history and code intact without cluttering the root directory:

| File | Why Archive |
|---|---|
| `ad_script.py` | Separate ad-copy generator; unused in Shorts pipeline |
| `ai_video_engine.py` | Legacy video engine superseded by `viral_custom.py` + `ai_video.py` |
| `auto_pipeline.py` | Unattended auto-pipeline; current workflow is human-in-the-loop per stage |
| `faceless_studio.py` | Legacy studio runner superseded by `/studio` (`:8770`) |
| `footage_match.py` | Legacy footage matcher; replaced by direct `stock_footage.py` + pinned real archive images |
| `runpod_flux_server.py` | RunPod GPU server; superseded by fal.ai FLUX 1.1 Pro (`ai_video.py`) |
| `runpod_images.py` | RunPod client (keep lazy import guarded in `viral_custom.py` or archive once unused) |
| `runpod_thumbnails.py` | RunPod thumbnail generator; unused |
| `studio_desk.py` | Legacy standalone `:8795` server; replaced by `handoff-portal` `:8770/studio` |
| `topic_check.py` | Legacy topic checker; superseded by `trend_radar.py` + `qa_check.py` originality check |

**Explicitly excluded from any public commit / push:** `course/`, `drafts/`, `local_only/`, and all secret/key files (`~/.ai_video_keys.json`, `~/.config/avengine/`).

---

## 4. Daily Operations Checklist (1 Owner per Step)

| Step | Action | Owner | Spend |
|---|---|---|---|
| 1 | Pick 1 topic + verify 2–3 primary sources (`specs/<slug>.json`) | Owner | \$0 |
| 2 | Storyboard all 7–8 scenes (check real NASA/NSF/Wikimedia images + existing cache) | Agent / Owner | \$0 |
| 3 | Generate 3 FLUX 1.1 Pro hero stills → Owner picks #1/#2/#3 → Animate 1 Kling v3 Pro take (`4 s`) | Owner approves | ~\$0.57 |
| 4 | Render at `1080×1920 @ 30 fps`, `-14 LUFS`, `48 kHz`, `calm` pace + SFX, export `captions.srt` | Agent (`--no-spend`) | \$0 |
| 5 | Run `qa_check.py` (must be `0 fail`), review video & contact sheet, sign off fact-check & AI disclosure in `/studio` | Owner | \$0 |
| 6 | Run `youtube_publish.py upload <slug>` (PRIVATE) → verify AI label & upload `captions.srt` in YouTube Studio → flip Public → update `upload.json` `privacy: "public"` → mark `Posted` | Owner | \$0 |

---

## 5. Held Feature Candidates (Frozen Until 5 Videos Shipped / Owner Approval)

Per the feature-freeze agreement, **none** of the following are implemented in this pass. Each requires an explicit owner yes:

1. **Horizontal stock cover-crop (`stock_footage.py`)** — eliminate blurred letterbox bars on horizontal Pixabay clips *(highest visual ROI for Video #3+)*.
2. **Auto-run `captions_export.py` inside `viral_custom.py`** — avoid forgetting `captions.srt`.
3. **Default Kling hero animation to 1 take (`\$0.45`)** in `/studio` instead of 2 takes (`\$0.90`).
4. **`/studio` "Final Render (\$0 cached voice)" button** — remove CLI step for cached-voice renders.
5. **Portability / sharing package (later):** single config file + `.env` template, 15-minute clean-machine setup test, `OPERATOR_GUIDE.md`.

---

## 6. Revision 2026-12-06 (owner-reviewed)

Changes approved by the owner, applied on top of sections 1–5 above:

1. **Archive split into two groups.** Only modules with no live callers move now. Grep evidence (2026-12-06):
   - **Safe now:** `ad_script.py`, `runpod_thumbnails.py`, `faceless_studio.py` + `studio_desk.py` (move together; they reference each other only).
   - **Blocked until callers change:** `auto_pipeline.py` (called by `local-agent/handoff_hub/studio_jobs.py`, tested by `tests/test_studio_auto.py`); `footage_match.py` (used by `stock_footage.py`); `ai_video_engine.py` (used by `ai_video.py`, `stock_footage.py`); `runpod_images.py` + `runpod_flux_server.py` (imported by `viral_custom.py`); `topic_check.py` (referenced from `local-agent/handoff_hub`, call type unconfirmed); `viral_recreation_caesar.py` (imported by `viral_custom.py`).
   - Each move needs a saved grep log.
2. **Daily checklist Step 7 (new):** post the same Short by hand to Instagram Reels and the Facebook Page, using the per-platform caption and the AI label. Each platform's upload record must show `public` before that platform is ticked.
3. **Count rule:** the 5-Short freeze counts distinct Shorts, not copies on other platforms. Current count: 2 (`perseus_black_hole_sound`, `blood_falls_antarctica`).
4. **Naming:** the "6-piece core" is 6 groups; the table lists more files than six.
5. **Venue scope:** YouTube Shorts, Instagram Reels, Facebook Reels (Page `ContinuumUnseen`). Accounts are intentionally not linked (see owner decision 2026-12-06).
