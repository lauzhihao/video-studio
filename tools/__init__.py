"""Shared standalone tools (subtitle presets, BGM looper, topic miner, ...).

This file exists so ``studio`` can ``from tools.subtitle_styles import ...``
and ``from tools.audio_looper import ...`` as a regular package from the repo
root, instead of every project script inserting the repo root into sys.path.
Third-party checkouts under ``tools/`` (slop-guard, realesrgan) are not modules.
"""
