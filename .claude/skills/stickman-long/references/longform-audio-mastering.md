# Long-form audio mastering notes

Use the shared audio implementation rather than project-specific FFmpeg filtergraphs. The active interface is `python3 -m studio master <project-dir>`; check `python3 -m studio master --help` and `studio/mastering.py` for the current presets and defaults.

The long-form preset may loop background music for timelines longer than the source track. The loop helper is `tools/audio_looper.py`; its implementation owns the overlap and crossfade behavior. Do not hard-code a crossfade duration, gain, filter chain, loudness target, or speaker setting from this reference.

A typical invocation is:

```bash
python3 -m studio master projects/<profile>/<project-slug> --preset long
```

Review the generated report and listen to the master. If voice, Foley, music, or ending sounds wrong, correct the manifest or approved audio inputs and rerun the shared command. Do not repair a project by copying an old mastering script or command from an example.
