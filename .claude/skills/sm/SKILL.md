---
name: sm
description: Route a Video Studio request to the right video workflow using its topic, channel profile, and configured format. Use /sm when the user wants help planning or coordinating a production.
---

# /sm — production router

Use the shared rules in [AGENT-ENTRY.md](../../../AGENT-ENTRY.md) for authorization, review gates, account and browser handling, generation order, publication, cleanup, and engineering discipline. This skill only selects and coordinates the appropriate production workflow.

## Input and routing

Accept `/sm [topic] [分镜:<generation-profile>] [发布:<channel-profile>]`. Resolve supplied profile names against `registry/channels/` with `studio.channel_config`; do not rely on a remembered channel list or an old CDP port.

Choose the project format in this order:

1. Honor a format or asset type explicitly requested by the user when it is valid for the selected channel.
2. For a main channel video, read that profile's current `format`.
3. For a complete production request, include and queue the companion Short when the profile enables `companion_short`; read its format and link permission from that profile. Honor an explicit main-video-only or stage-limited request.
4. If the requested route or profile cannot be resolved safely, stop at that decision and report what is missing. Do not silently route every channel to long-form or expand a limited request.

Route `standard` and `short` projects to `/stickman`; route `long` image projects to `/stickman-long`. Treat `studio/editorial.py` as the source for format constraints, and `studio/manifest.py` as the source for manifest fields. Confirm current CLI syntax with `python3 -m studio <command> --help` before using an unfamiliar option.

## Coordination

Run independent research or writing work in parallel only when ownership and inputs are clear. Video generation through Vids and Flow shares a serial lock; queue generation rather than driving simultaneous projects. Preserve the user's requested profile and approvals when coordinating workers.

List the main video and configured companion Short in the Phase 2 proposal. Existing approvals persist for the scope they actually cover; do not add a separate permission step just to create the configured Short, and do not pretend a main-only final approval also reviewed the Short. A publish package, generated media, API credential, retry flag, or scheduler prompt cannot grant approval or authorization.

## Completion report

Report the project directory, selected format, generation and publish profiles, completed review stage, any public URL and ledger result, and any blocked dependency. Never describe a planned or packaged result as generated, approved, or published.
